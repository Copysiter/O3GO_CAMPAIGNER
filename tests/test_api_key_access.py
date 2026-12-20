"""API-key grants and campaign assignments have different scopes.

PostgreSQL cases use GEO_TEST_DATABASE_URL and create/drop their own temporary
schema. Background jobs and device discovery are disabled for these tests.
"""
from contextlib import asynccontextmanager
import os
from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import FastAPI
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import models
from api import deps
from api.v1.endpoints import campaigns, options
from db.base_class import Base
from models.user import UserApiKeys
from services import campaign_creation, campaign_import
from services.android import AndroidService
from services.api_key_access import available_api_keys_statement


OWNER = SimpleNamespace(
    id=7, is_superuser=False, ext_api_key=None,
    permissions=["campaign.manage", "campaign.assign_api_keys"],
)
ADMIN = SimpleNamespace(id=9, is_superuser=True, ext_api_key=None, permissions=[])
OWNED = "owned-by-user"
DEFAULT = "admin-assigned-default"
FOREIGN = "unassigned-foreign"
CAMPAIGN_ONLY = "assigned-to-existing-campaign-only"
POSTGRES_REQUIRED = pytest.mark.skipif(
    not os.getenv("GEO_TEST_DATABASE_URL"), reason="PostgreSQL required",
)


@pytest.fixture
def key_connection():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        models.ApiKey.__table__.create(connection)
        UserApiKeys.__table__.create(connection)
        connection.execute(models.ApiKey.__table__.insert(), [
            {"id": 1, "user_id": 7, "value": OWNED},
            {"id": 2, "user_id": 9, "value": DEFAULT},
            {"id": 3, "user_id": 8, "value": FOREIGN},
        ])
        connection.execute(UserApiKeys.__table__.insert(), [
            {"user_id": 7, "api_key": OWNED},
            {"user_id": 7, "api_key": DEFAULT},
            {"user_id": 8, "api_key": FOREIGN},
        ])
        yield connection
    engine.dispose()


@pytest.mark.parametrize(("actor", "expected"), [
    (OWNER, {OWNED, DEFAULT}),
    (ADMIN, {OWNED, DEFAULT, FOREIGN}),
    (SimpleNamespace(id=10, is_superuser=False), set()),
])
def test_available_key_scope_includes_only_owned_or_granted(key_connection, actor, expected):
    statement = available_api_keys_statement(actor).with_only_columns(models.ApiKey.value)
    values = key_connection.execute(statement).scalars().all()
    assert set(values) == expected
    assert len(values) == len(expected), "An owned key also assigned by default must not duplicate"


def test_revoking_default_key_removes_it_from_available_scope(key_connection):
    key_connection.execute(UserApiKeys.__table__.delete().where(
        UserApiKeys.user_id == OWNER.id, UserApiKeys.api_key == DEFAULT,
    ))
    statement = available_api_keys_statement(OWNER).with_only_columns(models.ApiKey.value)
    assert set(key_connection.execute(statement).scalars()) == {OWNED}


@asynccontextmanager
async def key_database():
    schema = "key_access_test_" + uuid4().hex
    engine = create_async_engine(
        os.environ["GEO_TEST_DATABASE_URL"],
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as session:
            session.add_all([
                models.User(id=user_id, login=f"key-test-{user_id}", hashed_password="unused")
                for user_id in (7, 8, 9)
            ])
            await session.flush()
            session.add_all([
                models.ApiKey(id=1, user_id=7, value=OWNED),
                models.ApiKey(id=2, user_id=9, value=DEFAULT),
                models.ApiKey(id=3, user_id=8, value=FOREIGN),
                models.ApiKey(id=4, user_id=9, value=CAMPAIGN_ONLY),
            ])
            await session.flush()
            session.add(UserApiKeys(user_id=7, api_key=DEFAULT))
            await session.commit()
        yield engine
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


@pytest.fixture
async def key_api(tmp_path, monkeypatch):
    monkeypatch.setattr(campaign_import, "import_root", lambda: tmp_path / "imports")
    monkeypatch.setattr(campaign_creation, "dispatch_import_jobs", lambda *args, **kwargs: None)

    async def no_devices(*args, **kwargs):
        return []

    monkeypatch.setattr(AndroidService, "get_device_options", no_devices)
    async with key_database() as engine:
        app = FastAPI()
        app.include_router(campaigns.router, prefix="/campaigns")
        app.include_router(options.router, prefix="/options")
        context = SimpleNamespace(user=OWNER, engine=engine)

        async def get_db():
            async with AsyncSession(engine, expire_on_commit=False, autoflush=False) as session:
                yield session

        async def get_user():
            return context.user

        app.dependency_overrides[deps.get_db] = get_db
        app.dependency_overrides[deps.get_current_active_user] = get_user
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://key-tests",
        ) as client:
            context.client = client
            yield context


def import_body(actor, **overrides):
    uploaded = campaign_import.create_import("phones.txt", b"79991234567\n", actor.id)
    return {
        "import_id": str(uploaded["import_id"]), "name": "Key access regression",
        "msg_template": "Test message", **overrides,
    }


async def stored_keys(engine, campaign_id):
    async with AsyncSession(engine) as session:
        return set((await session.execute(
            select(models.CampaignApiKeys.api_key)
            .where(models.CampaignApiKeys.campaign_id == campaign_id),
        )).scalars())


@POSTGRES_REQUIRED
@pytest.mark.asyncio
@pytest.mark.parametrize(("actor", "expected"), [
    (OWNER, {OWNED, DEFAULT}),
    (ADMIN, {OWNED, DEFAULT, FOREIGN, CAMPAIGN_ONLY}),
])
async def test_both_option_endpoints_return_the_same_allowed_keys(key_api, actor, expected):
    key_api.user = actor
    by_value = await key_api.client.get("/options/api_key")
    by_id = await key_api.client.get("/options/api_key_id")
    assert by_value.status_code == by_id.status_code == 200
    assert {item["value"] for item in by_value.json()} == expected
    assert {item["text"] for item in by_id.json()} == expected
    assert len(by_value.json()) == len(by_id.json()) == len(expected)


@POSTGRES_REQUIRED
@pytest.mark.asyncio
async def test_import_uses_admin_assigned_defaults_when_key_selection_is_forbidden(key_api):
    key_api.user = SimpleNamespace(
        id=OWNER.id, is_superuser=False, ext_api_key=None, permissions=["campaign.manage"],
    )
    response = await key_api.client.post(
        "/campaigns/from-import",
        json=import_body(key_api.user, api_keys=[OWNED, FOREIGN]),
    )
    assert response.status_code == 201, response.text
    campaign_id = response.json()["campaigns"][0]["id"]
    assert await stored_keys(key_api.engine, campaign_id) == {DEFAULT}


@POSTGRES_REQUIRED
@pytest.mark.asyncio
@pytest.mark.parametrize(("actor", "keys", "expected_status"), [
    (OWNER, [OWNED, DEFAULT, DEFAULT], 201),
    (OWNER, [FOREIGN], 422),
    (OWNER, ["missing-key"], 422),
    (ADMIN, [FOREIGN, CAMPAIGN_ONLY], 201),
])
async def test_import_accepts_granted_keys_and_rejects_unavailable_keys(key_api, actor, keys, expected_status):
    key_api.user = actor
    response = await key_api.client.post("/campaigns/from-import", json=import_body(actor, api_keys=keys))
    assert response.status_code == expected_status, response.text
    if expected_status == 201:
        campaign_id = response.json()["campaigns"][0]["id"]
        assert await stored_keys(key_api.engine, campaign_id) == set(keys)
    else:
        assert response.json()["detail"] == "Один из выбранных API-ключей недоступен"
        async with AsyncSession(key_api.engine) as session:
            assert (await session.execute(select(models.Campaign.id))).scalars().all() == []
            assert (await session.execute(select(models.CampaignDst.id))).scalars().all() == []


@POSTGRES_REQUIRED
@pytest.mark.asyncio
async def test_editing_list_row_preserves_campaign_only_key_without_granting_reuse(key_api):
    key_api.user = ADMIN
    created = await key_api.client.post(
        "/campaigns/from-import",
        json=import_body(ADMIN, user_id=OWNER.id, api_keys=[OWNED, CAMPAIGN_ONLY]),
    )
    assert created.status_code == 201, created.text
    campaign_id = created.json()["campaigns"][0]["id"]
    key_api.user = OWNER
    listing = await key_api.client.get("/campaigns/")
    detail = await key_api.client.get(f"/campaigns/{campaign_id}")
    assert listing.status_code == detail.status_code == 200
    row = next(row for row in listing.json()["data"] if row["id"] == campaign_id)
    assert set(row["api_keys"]) == set(detail.json()["api_keys"]) == {OWNED, CAMPAIGN_ONLY}
    assert await stored_keys(key_api.engine, campaign_id) == {OWNED, CAMPAIGN_ONLY}

    # The table form resubmits the selected keys even when only the name changes.
    saved = await key_api.client.put(f"/campaigns/{campaign_id}", json={
        "name": "Renamed from the table", "api_keys": row["api_keys"],
    })
    assert saved.status_code == 200, saved.text
    assert await stored_keys(key_api.engine, campaign_id) == {OWNED, CAMPAIGN_ONLY}
    available = await key_api.client.get("/options/api_key")
    assert CAMPAIGN_ONLY not in {item["value"] for item in available.json()}
    reused = await key_api.client.post(
        "/campaigns/from-import", json=import_body(OWNER, api_keys=[CAMPAIGN_ONLY]),
    )
    assert reused.status_code == 422, reused.text


@POSTGRES_REQUIRED
@pytest.mark.asyncio
@pytest.mark.parametrize(("keys", "expected_status"), [
    ([OWNED, DEFAULT], 200),
    ([FOREIGN], 422),
])
async def test_legacy_creation_enforces_the_same_key_access_as_import(key_api, keys, expected_status):
    response = await key_api.client.post("/campaigns/", json={
        "name": "Legacy key access", "msg_template": "Test message",
        "data_text": "79991234567", "api_keys": keys,
    })
    assert response.status_code == expected_status, response.text
    if expected_status == 200:
        assert await stored_keys(key_api.engine, response.json()["id"]) == set(keys)


@POSTGRES_REQUIRED
@pytest.mark.asyncio
async def test_update_cannot_add_an_unassigned_foreign_key(key_api):
    created = await key_api.client.post(
        "/campaigns/from-import", json=import_body(OWNER, api_keys=[OWNED]),
    )
    assert created.status_code == 201, created.text
    campaign_id = created.json()["campaigns"][0]["id"]
    response = await key_api.client.put(f"/campaigns/{campaign_id}", json={
        "name": "Must not save", "api_keys": [OWNED, FOREIGN],
    })
    assert response.status_code == 422, response.text
    assert await stored_keys(key_api.engine, campaign_id) == {OWNED}
    detail = await key_api.client.get(f"/campaigns/{campaign_id}")
    assert detail.json()["name"] == "Key access regression"


@POSTGRES_REQUIRED
@pytest.mark.asyncio
@pytest.mark.parametrize("submitted_keys", [{"api_keys": []}, {"api_keys": [FOREIGN]}, {"keys": []}])
async def test_user_without_key_assignment_permission_cannot_change_links(key_api, submitted_keys):
    created = await key_api.client.post(
        "/campaigns/from-import", json=import_body(OWNER, api_keys=[OWNED, DEFAULT]),
    )
    assert created.status_code == 201, created.text
    campaign_id = created.json()["campaigns"][0]["id"]
    key_api.user = SimpleNamespace(
        id=OWNER.id, is_superuser=False, ext_api_key=None, permissions=["campaign.manage"],
    )
    response = await key_api.client.put(f"/campaigns/{campaign_id}", json={
        "name": "Allowed non-key edit", **submitted_keys,
    })
    assert response.status_code == 200, response.text
    assert await stored_keys(key_api.engine, campaign_id) == {OWNED, DEFAULT}


@POSTGRES_REQUIRED
@pytest.mark.asyncio
async def test_existing_assignment_does_not_bypass_other_campaign_owner_access(key_api):
    created = await key_api.client.post(
        "/campaigns/from-import", json=import_body(OWNER, api_keys=[DEFAULT]),
    )
    assert created.status_code == 201, created.text
    campaign_id = created.json()["campaigns"][0]["id"]
    key_api.user = SimpleNamespace(
        id=8, is_superuser=False, ext_api_key=None,
        permissions=["campaign.manage", "campaign.assign_api_keys"],
    )
    detail = await key_api.client.get(f"/campaigns/{campaign_id}")
    saved = await key_api.client.put(f"/campaigns/{campaign_id}", json={"api_keys": [FOREIGN]})
    assert detail.status_code == saved.status_code == 404
    assert await stored_keys(key_api.engine, campaign_id) == {DEFAULT}


@POSTGRES_REQUIRED
@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/campaigns/from-import", "/campaigns/"])
async def test_malformed_api_key_value_returns_validation_error(key_api, route):
    payload = import_body(OWNER, api_keys=[{"value": OWNED}]) if route.endswith("from-import") else {
        "name": "Invalid key payload", "msg_template": "Test message",
        "data_text": "79991234567", "api_keys": [{"value": OWNED}],
    }
    response = await key_api.client.post(route, json=payload)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "Ожидается список строковых API-ключей"


@POSTGRES_REQUIRED
@pytest.mark.asyncio
@pytest.mark.parametrize(("permissions", "payload", "detail"), [
    (["campaign.manage"], {"user_id": ADMIN.id}, "Нельзя изменить владельца кампании"),
    (["campaign.assign_api_keys"], {"name": "Forbidden edit"}, "Недостаточно прав для изменения кампаний"),
])
async def test_owner_edit_permission_and_owner_transfer_are_enforced(key_api, permissions, payload, detail):
    created = await key_api.client.post(
        "/campaigns/from-import", json=import_body(OWNER, api_keys=[OWNED]),
    )
    assert created.status_code == 201, created.text
    campaign_id = created.json()["campaigns"][0]["id"]
    key_api.user = SimpleNamespace(
        id=OWNER.id, is_superuser=False, ext_api_key=None, permissions=permissions,
    )
    response = await key_api.client.put(f"/campaigns/{campaign_id}", json=payload)
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == detail
    async with AsyncSession(key_api.engine) as session:
        row = (await session.execute(select(models.Campaign.user_id, models.Campaign.name)
            .where(models.Campaign.id == campaign_id))).one()
        assert row.user_id == OWNER.id
        assert row.name == "Key access regression"
    assert await stored_keys(key_api.engine, campaign_id) == {OWNED}


@POSTGRES_REQUIRED
@pytest.mark.asyncio
async def test_existing_admin_tag_is_preserved_but_does_not_grant_new_foreign_tags(key_api):
    async with AsyncSession(key_api.engine) as session:
        session.add_all([
            models.Tag(id=11, user_id=ADMIN.id, name="Assigned by admin"),
            models.Tag(id=12, user_id=ADMIN.id, name="Not assigned to campaign"),
        ])
        await session.commit()
    key_api.user = ADMIN
    created = await key_api.client.post(
        "/campaigns/from-import",
        json=import_body(ADMIN, user_id=OWNER.id, tags=[11], api_keys=[OWNED]),
    )
    assert created.status_code == 201, created.text
    campaign_id = created.json()["campaigns"][0]["id"]
    key_api.user = SimpleNamespace(
        id=OWNER.id, is_superuser=False, ext_api_key=None,
        permissions=[*OWNER.permissions, "campaign.assign_tags"],
    )
    listing = await key_api.client.get("/campaigns/")
    detail = await key_api.client.get(f"/campaigns/{campaign_id}")
    assert listing.status_code == detail.status_code == 200
    row = next(row for row in listing.json()["data"] if row["id"] == campaign_id)
    assert {tag["id"] for tag in row["tags"]} == {tag["id"] for tag in detail.json()["tags"]} == {11}

    saved = await key_api.client.put(f"/campaigns/{campaign_id}", json={
        "name": "Saved existing tag", "tags": [tag["id"] for tag in row["tags"]],
        "api_keys": row["api_keys"],
    })
    assert saved.status_code == 200, saved.text
    assert {tag["id"] for tag in saved.json()["tags"]} == {11}
    rejected = await key_api.client.put(f"/campaigns/{campaign_id}", json={"tags": [11, 12]})
    assert rejected.status_code == 422, rejected.text

    key_api.user = OWNER  # No permission to assign tags: an unsolicited clear is ignored.
    ignored = await key_api.client.put(f"/campaigns/{campaign_id}", json={
        "name": "Allowed non-tag edit", "tags": [],
    })
    assert ignored.status_code == 200, ignored.text
    assert {tag["id"] for tag in ignored.json()["tags"]} == {11}
    async with AsyncSession(key_api.engine) as session:
        tag_ids = set((await session.execute(select(models.CampaignTags.tag_id)
            .where(models.CampaignTags.campaign_id == campaign_id))).scalars())
        assert tag_ids == {11}
    assert await stored_keys(key_api.engine, campaign_id) == {OWNED}
