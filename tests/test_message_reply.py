from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

import models
import schemas
from api import deps
from api.ext.v1.endpoints import messages
from api.v1.endpoints import campaigns
from services.message import reply_processing


UTC = timezone.utc
USER = SimpleNamespace(id=7, is_superuser=False)


class ReplySession:
    def __init__(self, *, reply_text=None, reply_ts=None, missing=False):
        self.row = None if missing else {
            "id": 10, "campaign_id": 1,
            "reply_text": reply_text, "reply_ts": reply_ts,
        }
        self.calls = []
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, statement, params):
        self.calls.append((str(statement), params))
        if str(statement).lstrip().startswith("UPDATE"):
            for values in params:
                self.row.update(
                    reply_text=values["reply_text"], reply_ts=values["reply_ts"]
                )
        return SimpleNamespace(
            mappings=lambda: SimpleNamespace(
                all=lambda: [self.row] if self.row is not None else []
            )
        )

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


@pytest.mark.asyncio
@pytest.mark.parametrize("ts", [
    datetime(2026, 7, 17, 10, 30),
    datetime(2026, 7, 17, 10, 30, tzinfo=UTC),
    datetime(2026, 7, 17, 13, 30, tzinfo=timezone(timedelta(hours=3))),
])
async def test_reply_normalizes_time_and_preserves_text(ts):
    db = ReplySession()
    reply_text = '  Да!\n<script>alert("x")</script> 👍  '
    result = await reply_processing(
        db, USER, id=10, reply_text=reply_text, reply_ts=ts,
    )

    assert result == {
        "id": 10, "campaign_id": 1, "reply_text": reply_text,
        "reply_ts": datetime(2026, 7, 17, 10, 30, tzinfo=UTC),
    }
    assert db.row["reply_ts"] == datetime(2026, 7, 17, 10, 30)
    assert db.commits == 1
    assert "FOR UPDATE OF d" in db.calls[0][0]
    assert "c.user_id = :user_id" in db.calls[0][0]
    assert db.calls[1][1][0]["reply_text"] == reply_text


@pytest.mark.asyncio
async def test_reply_without_timestamp_uses_current_utc():
    db = ReplySession()
    before = datetime.now(UTC)
    result = await reply_processing(db, USER, id=10, reply_text="Reply")
    after = datetime.now(UTC)

    assert before <= result["reply_ts"] <= after
    assert db.row["reply_ts"].tzinfo is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("text", "ts", "changed"), [
    ("Latest", datetime(2026, 7, 17, 11), True),
    ("Older", datetime(2026, 7, 17, 9), False),
    ("Current", datetime(2026, 7, 17, 10), False),
])
async def test_reply_ordering_and_idempotency(text, ts, changed):
    current_ts = datetime(2026, 7, 17, 10)
    db = ReplySession(reply_text="Current", reply_ts=current_ts)
    result = await reply_processing(
        db, USER, id=10, reply_text=text, reply_ts=ts,
    )

    assert result["reply_text"] == (text if changed else "Current")
    assert result["reply_ts"] == (ts if changed else current_ts).replace(tzinfo=UTC)
    assert len(db.calls) == (2 if changed else 1)
    assert db.commits == 1


@pytest.mark.asyncio
async def test_conflicting_reply_timestamp_is_rejected():
    ts = datetime(2026, 7, 17, 10)
    db = ReplySession(reply_text="Current", reply_ts=ts)
    with pytest.raises(HTTPException) as error:
        await reply_processing(
            db, USER, id=10, reply_text="Different", reply_ts=ts,
        )
    assert error.value.status_code == 409
    assert db.row["reply_text"] == "Current"
    assert len(db.calls) == 1
    assert db.commits == 0


@pytest.fixture
def reply_app():
    app = FastAPI()
    app.include_router(messages.router, prefix="/ext/api/v1/messages")
    db = ReplySession()
    app.dependency_overrides[deps.get_db] = lambda: db
    app.dependency_overrides[deps.get_user_by_api_key] = lambda: USER
    return app, db


@pytest.mark.asyncio
@pytest.mark.parametrize("ts", [None, "2026-07-17T13:30:00+03:00"])
async def test_get_reply_query_contract(reply_app, ts):
    app, db = reply_app
    params = {"id": 10, "text": 'Да & нет + "текст"\n👍'}
    if ts:
        params["ts"] = ts
    before = datetime.now(UTC)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.get("/ext/api/v1/messages/reply", params=params)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["id"] == 10
    assert data["campaign_id"] == 1
    assert data["reply_text"] == params["text"]
    if ts:
        assert data["reply_ts"] == "2026-07-17T10:30:00Z"
    else:
        assert before <= datetime.fromisoformat(data["reply_ts"]) <= datetime.now(UTC)
    assert db.commits == 1

    paths = app.openapi()["paths"]
    assert list(paths).index("/ext/api/v1/messages/reply") == list(paths).index("/ext/api/v1/messages/ban") + 1
    operation = paths["/ext/api/v1/messages/reply"]["get"]
    assert "requestBody" not in operation
    query = {p["name"]: p for p in operation["parameters"] if p["in"] == "query"}
    assert set(query) == {"id", "campaign_id", "dst_addr", "text", "ts"}
    assert query["text"]["required"]
    for name in ("id", "campaign_id", "dst_addr", "ts"):
        assert not query[name]["required"]


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [
    {"text": "Reply"},
    {"id": 10},
    {"id": 0, "text": "Reply"},
    {"id": "not-an-id", "text": "Reply"},
    {"id": 10, "text": ""},
    {"id": 10, "text": " \n\t "},
    {"id": 10, "text": "x" * 10001},
    {"id": 10, "text": "Reply", "ts": "invalid"},
    {"campaign_id": 0, "dst_addr": "79001112233", "text": "Reply"},
    {"campaign_id": 1, "dst_addr": "", "text": "Reply"},
    {"campaign_id": 1, "dst_addr": "  ", "text": "Reply"},
])
async def test_get_reply_rejects_invalid_parameters(reply_app, params):
    app, db = reply_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.get("/ext/api/v1/messages/reply", params=params)
    assert response.status_code == 422
    assert db.calls == []
    assert db.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("selectors", "missing"), [
    ({}, ["campaign_id", "dst_addr"]),
    ({"campaign_id": 1}, ["dst_addr"]),
    ({"dst_addr": "79001112233"}, ["campaign_id"]),
])
async def test_reply_requires_both_pair_parameters_without_id(reply_app, selectors, missing):
    app, db = reply_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.get(
            "/ext/api/v1/messages/reply", params={"text": "Reply", **selectors},
        )
    assert response.status_code == 422
    assert response.json()["detail"] == (
        "Missing required parameters when id is not provided: " + ", ".join(missing)
    )
    assert db.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("found", [True, False])
@pytest.mark.parametrize("with_id", [True, False])
async def test_reply_lookup_modes_and_no_fallback(reply_app, found, with_id):
    app, db = reply_app
    if not found:
        db.row = None
    params = {"campaign_id": 999, "dst_addr": "79001112233", "text": "Reply"}
    if with_id:
        params["id"] = 10
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.get("/ext/api/v1/messages/reply", params=params)

    sql, query_params = db.calls[0]
    if with_id:
        assert "WHERE d.id = :id" in sql
        assert query_params == {"id": 10, "user_id": USER.id}
    else:
        assert "d.campaign_id = :campaign_id AND d.dst_addr = :dst_addr" in sql
        assert query_params == {
            "campaign_id": 999, "dst_addr": "79001112233", "user_id": USER.id,
        }
    if found:
        assert response.status_code == 200
        data = response.json()
        if not with_id:
            assert len(data) == 1
            data = data[0]
        assert data["id"] == 10
        assert data["reply_text"] == "Reply"
        assert db.commits == 1
    else:
        assert response.status_code == 404
        assert len(db.calls) == 1
        assert db.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [
    {}, {"campaign_id": 1}, {"dst_addr": "79001112233"},
])
async def test_id_does_not_require_pair(reply_app, extra):
    app, db = reply_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.get(
            "/ext/api/v1/messages/reply",
            params={"id": 10, "text": "Reply", **extra},
        )
    assert response.status_code == 200
    assert db.calls[0][1] == {"id": 10, "user_id": USER.id}


@pytest.mark.asyncio
async def test_pair_response_includes_all_duplicate_messages(reply_app):
    app, db = reply_app
    rows = [
        {"id": id, "campaign_id": 1, "reply_text": None, "reply_ts": None}
        for id in (10, 11)
    ]
    db.execute = AsyncMock(return_value=SimpleNamespace(
        mappings=lambda: SimpleNamespace(all=lambda: rows)
    ))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.get(
            "/ext/api/v1/messages/reply",
            params={"campaign_id": 1, "dst_addr": "79001112233", "text": "Reply"},
        )
    assert response.status_code == 200
    data = response.json()
    assert [item["id"] for item in data] == [10, 11]
    assert all(item["reply_text"] == "Reply" for item in data)
    assert data[0]["reply_ts"] == data[1]["reply_ts"]
    updates = db.execute.call_args.args[1]
    assert [item["id"] for item in updates] == [10, 11]
    assert db.commits == 1


@pytest.mark.asyncio
async def test_get_reply_requires_api_key(reply_app):
    app, db = reply_app
    del app.dependency_overrides[deps.get_user_by_api_key]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.get(
            "/ext/api/v1/messages/reply", params={"id": 10, "text": "Reply"},
        )
    assert response.status_code == 403
    assert db.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "conflict", "database"])
async def test_reply_endpoint_rolls_back_errors(reply_app, failure):
    app, db = reply_app
    ts = datetime(2026, 7, 17, 10)
    if failure == "missing":
        db.row = None
    elif failure == "conflict":
        db.row.update(reply_text="Existing", reply_ts=ts)
    else:
        db.execute = AsyncMock(side_effect=RuntimeError("Database unavailable"))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.get(
            "/ext/api/v1/messages/reply",
            params={"id": 10, "text": "Different", "ts": ts.isoformat()},
        )
    assert response.status_code == {"missing": 404, "conflict": 409, "database": 500}[failure]
    assert response.headers["cache-control"] == "no-store"
    assert db.rollbacks == 1
    assert db.commits == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("user_id", "is_superuser", "allowed"), [
    (7, False, True), (8, False, False), (8, True, True),
])
@pytest.mark.parametrize("has_reply", [False, True])
async def test_campaign_grid_exposes_replies_only_to_owner_or_superuser(
    monkeypatch, user_id, is_superuser, allowed, has_reply,
):
    monkeypatch.setattr(
        campaigns.crud.campaign, "get",
        AsyncMock(return_value=SimpleNamespace(id=1, user_id=7, msg_template="Message")),
    )
    row = models.CampaignDst(
        id=10, ext_id=None, campaign_id=1, dst_addr="79001112233", text="Message",
        reply_text="Reply" if has_reply else None,
        reply_ts=datetime(2026, 7, 17, 10) if has_reply else None,
    )
    get_rows = AsyncMock(return_value=[row])
    monkeypatch.setattr(campaigns.crud.campaign_dst, "get_rows", get_rows)
    monkeypatch.setattr(campaigns.crud.campaign_dst, "get_count", AsyncMock(return_value=1))
    monkeypatch.setattr(campaigns.crud.link, "get_clicked_pairs", AsyncMock(return_value=set()))

    app = FastAPI()
    app.include_router(campaigns.router, prefix="/api/v1/campaigns")
    app.dependency_overrides[deps.get_db] = lambda: SimpleNamespace()
    app.dependency_overrides[deps.get_current_active_user] = lambda: SimpleNamespace(
        id=user_id, is_superuser=is_superuser,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.get("/api/v1/campaigns/1/campaign_dst")

    if allowed:
        assert response.status_code == 200
        rows = schemas.CampaignDstRows.model_validate(response.json())
        assert rows.total == 1
        assert rows.data[0].reply_text == row.reply_text
        assert rows.data[0].reply_ts == row.reply_ts
    else:
        assert response.status_code == 404
        get_rows.assert_not_awaited()


def test_reply_fields_are_not_part_of_generic_write_schemas():
    for schema in (schemas.CampaignDstCreate, schemas.CampaignDstUpdate):
        assert "reply_text" not in schema.model_fields
        assert "reply_ts" not in schema.model_fields
