import asyncio
import importlib

import pytest
from pydantic import ValidationError

from schemas.link import LinkShortenItem, LinkShortenRequest


class FakeResponse:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def json(self):
        return self.payload

    async def text(self):
        return str(self.payload)


class FakeSession:
    def __init__(self, response, captured):
        self.response = response
        self.captured = captured

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def post(self, url, **kwargs):
        self.captured["url"] = url
        self.captured.update(kwargs)
        return self.response


class FakeDbSession:
    def __init__(self):
        self.updates = []
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def execute(self, statement, params):
        self.updates.append(params)

    async def commit(self):
        self.committed = True


def test_shorten_uses_json_key_and_matches_unordered_response(
    monkeypatch,
    tmp_path,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANDROID_API_URL", "http://localhost")
    link_service = importlib.import_module("services.link")
    captured = {}
    response = FakeResponse(
        [
            {
                "url": "https://example.com/personal",
                "dst_addr": "79001112233",
                "ext_id": 501,
                "new_url": "https://short.test/personal",
            },
            {
                "url": "https://example.com/common",
                "ext_id": 501,
                "new_url": "https://short.test/common",
            },
        ]
    )
    monkeypatch.setattr(
        link_service.aiohttp,
        "ClientSession",
        lambda: FakeSession(response, captured),
    )

    results = asyncio.run(
        link_service.shorten(
            [
                LinkShortenItem(
                    url="https://example.com/common",
                    ext_id=501,
                ),
                LinkShortenItem(
                    url="https://example.com/personal",
                    ext_id=501,
                    dst_addr="79001112233",
                ),
            ],
            "secret-key",
        )
    )

    assert len(results) == 2
    assert captured["json"]["x_api_key"] == "secret-key"
    assert "params" not in captured
    assert "dst_addr" not in captured["json"]["urls"][0]
    assert captured["json"]["urls"][1]["dst_addr"] == "79001112233"


def test_shorten_rejects_response_with_different_keys(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANDROID_API_URL", "http://localhost")
    link_service = importlib.import_module("services.link")
    response = FakeResponse(
        [
            {
                "url": "https://example.com/unexpected",
                "ext_id": 501,
                "new_url": "https://short.test/unexpected",
            }
        ]
    )
    monkeypatch.setattr(
        link_service.aiohttp,
        "ClientSession",
        lambda: FakeSession(response, {}),
    )

    with pytest.raises(ValueError, match="does not match request"):
        asyncio.run(
            link_service.shorten(
                [
                    LinkShortenItem(
                        url="https://example.com/expected",
                        ext_id=501,
                    )
                ],
                "secret-key",
            )
        )


def test_link_shorten_request_rejects_more_than_500_items():
    item = LinkShortenItem(url="https://example.com", ext_id=501)

    with pytest.raises(ValidationError):
        LinkShortenRequest(
            x_api_key="secret-key",
            urls=[item] * 501,
        )


def test_shorten_links_batches_and_correlates_by_key(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANDROID_API_URL", "http://localhost")
    tasks = importlib.import_module("tasks")

    batch_sizes = []
    inserted_links = []
    db = FakeDbSession()

    async def fake_shorten(items, x_api_key):
        assert x_api_key == "secret-key"
        batch_sizes.append(len(items))
        return [
            tasks.schemas.LinkShortenResult(
                url=item.url,
                ext_id=item.ext_id,
                dst_addr=item.dst_addr,
                new_url=f"https://short.test/{item.dst_addr}",
            )
            for item in reversed(items)
        ]

    async def fake_insert(*, db, results):
        inserted_links.extend(results)
        return []

    monkeypatch.setattr(tasks, "shorten", fake_shorten)
    monkeypatch.setattr(tasks, "async_session", lambda: db)
    monkeypatch.setattr(tasks.crud.link, "insert", fake_insert)

    campaign_dsts = [
        {
            "id": index,
            "dst_addr": f"7900{index:07d}",
            "text": "Visit [short]https://example.com[/short]",
            "field_1": None,
            "field_2": None,
            "field_3": None,
            "field_4": None,
            "field_5": None,
        }
        for index in range(501)
    ]

    result = asyncio.run(
        tasks.shorten_links.run(
            campaign_id=501,
            campaign_dsts=campaign_dsts,
            msg_template="",
            x_api_key="secret-key",
            unique_shorten_link=True,
        )
    )

    assert batch_sizes == [500, 1]
    assert len(inserted_links) == 501
    assert result == {"campaign_id": 501, "shortened": 501}
    assert db.committed is True
    assert db.updates[0]["msg_text"].endswith("/79000000000")
    assert db.updates[-1]["msg_text"].endswith("/79000000500")
