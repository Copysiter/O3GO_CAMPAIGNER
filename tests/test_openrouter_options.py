import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from api.v1.endpoints import options
from core.permissions import (
    DEFAULT_PERMISSION_KEYS,
    OPENROUTER_MODEL_PERMISSION,
)
from services.ai import openrouter


def test_openrouter_model_permission_key():
    assert OPENROUTER_MODEL_PERMISSION == "campaign.openrouter.model"
    assert OPENROUTER_MODEL_PERMISSION in DEFAULT_PERMISSION_KEYS


def test_fetch_openrouter_models_uses_server_credentials(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def get(self, url):
            captured["url"] = url
            return httpx.Response(
                200,
                json={"data": [{"id": "openai/gpt-4o-mini"}]},
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(openrouter.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(
        openrouter.settings,
        "AI_OPENROUTER_MODELS_URL",
        "https://openrouter.test/api/v1/models/user",
    )

    result = asyncio.run(openrouter.fetch_openrouter_models("secret-key"))

    assert result == [{"id": "openai/gpt-4o-mini"}]
    assert captured["url"] == "https://openrouter.test/api/v1/models/user"
    assert captured["headers"]["Authorization"] == "Bearer secret-key"
    assert "secret-key" not in captured["url"]


def test_model_options_are_empty_without_permission(monkeypatch):
    called = False

    async def fake_fetch(api_key):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(options, "fetch_openrouter_models", fake_fetch)
    user = SimpleNamespace(is_superuser=False, permissions=[])

    result = asyncio.run(options.get_openrouter_model_options(user=user))

    assert result == []
    assert called is False


@pytest.mark.parametrize(
    "user",
    [
        SimpleNamespace(
            is_superuser=False,
            permissions=[OPENROUTER_MODEL_PERMISSION],
        ),
        SimpleNamespace(is_superuser=True, permissions=[]),
    ],
)
def test_model_options_map_sort_and_deduplicate(monkeypatch, user):
    async def fake_fetch(api_key):
        assert api_key == "secret-key"
        return [
            {"id": "z/model", "name": "Zulu"},
            {"id": "a/model", "name": "alpha"},
            {"id": "fallback/model", "name": ""},
            {"id": "a/model", "name": "Duplicate"},
            {"name": "Missing ID"},
            None,
        ]

    monkeypatch.setattr(options, "fetch_openrouter_models", fake_fetch)
    monkeypatch.setattr(
        options.settings,
        "AI_OPENROUTER_API_KEY",
        "secret-key",
    )

    result = asyncio.run(options.get_openrouter_model_options(user=user))

    assert result == [
        {"text": "alpha", "value": "a/model"},
        {"text": "fallback/model", "value": "fallback/model"},
        {"text": "Zulu", "value": "z/model"},
    ]


def test_model_options_require_configured_key(monkeypatch):
    monkeypatch.setattr(options.settings, "AI_OPENROUTER_API_KEY", "")
    user = SimpleNamespace(is_superuser=True, permissions=[])

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(options.get_openrouter_model_options(user=user))

    assert exc_info.value.status_code == 503


@pytest.mark.parametrize(
    ("service_error", "expected_status"),
    [
        (openrouter.OpenRouterModelsError("failed"), 502),
        (openrouter.OpenRouterModelsTimeoutError("timeout"), 504),
    ],
)
def test_model_options_map_service_errors(
    monkeypatch,
    service_error,
    expected_status,
):
    async def fake_fetch(api_key):
        raise service_error

    monkeypatch.setattr(options, "fetch_openrouter_models", fake_fetch)
    monkeypatch.setattr(
        options.settings,
        "AI_OPENROUTER_API_KEY",
        "secret-key",
    )
    user = SimpleNamespace(is_superuser=True, permissions=[])

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(options.get_openrouter_model_options(user=user))

    assert exc_info.value.status_code == expected_status
