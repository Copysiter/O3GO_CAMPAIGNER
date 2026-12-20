"""Exercise health routes without startup jobs, database or broker access."""
import ast
import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import ORJSONResponse

from api import health
from middlewares.http import HttpLoggingMiddleware


def build_app():
    # Execute the real factory, including router ordering and middleware, while
    # excluding import-time initialization of unrelated endpoints and settings.
    path = Path(__file__).resolve().parents[1] / "src" / "main.py"
    factory = next(node for node in ast.parse(path.read_text()).body
                   if isinstance(node, ast.FunctionDef) and node.name == "init_app")
    external = APIRouter()

    @external.get("/health/{name}", status_code=418)
    async def shadow_health(name: str):
        return {"wrong_router": name}

    namespace = {
        "FastAPI": FastAPI, "ORJSONResponse": ORJSONResponse,
        "CORSMiddleware": CORSMiddleware, "asynccontextmanager": asynccontextmanager,
        "HttpLoggingMiddleware": HttpLoggingMiddleware,
        "init_db": AsyncMock(), "health_router": health.router,
        "api_router": APIRouter(), "ext_api_router": external,
        "settings": SimpleNamespace(
            PROJECT_NAME="test", BACKEND_CORS_ORIGINS=[],
            API_VERSION_PREFIX="/api/v1", EXT_API_VERSION_PREFIX="/ext/api/v1",
            SECRET_KEY="test",
        ),
    }
    exec(compile(ast.Module(body=[factory], type_ignores=[]), str(path), "exec"), namespace)
    return namespace["init_app"]()


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setattr(health, "check_postgres", AsyncMock())
    monkeypatch.setattr(health, "check_redis", AsyncMock())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app()), base_url="http://test") as http:
        yield http


async def test_live_is_public_and_does_not_access_dependencies(client):
    health.check_postgres.side_effect = RuntimeError("offline")
    health.check_redis.side_effect = RuntimeError("offline")
    response = await client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"service": "o3go-campaigner", "status": "ok", "checks": {}}
    assert response.headers["cache-control"] == "no-store"
    health.check_postgres.assert_not_awaited()
    health.check_redis.assert_not_awaited()


async def test_ready_checks_dependencies(client):
    response = await client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {
        "service": "o3go-campaigner", "status": "ok",
        "checks": {"postgres": "ok", "redis": "ok"},
    }
    health.check_postgres.assert_awaited_once()
    health.check_redis.assert_awaited_once()


@pytest.mark.parametrize("dependency", ["postgres", "redis"])
async def test_ready_reports_failure_without_details_and_recovers(client, dependency):
    check = getattr(health, f"check_{dependency}")
    check.side_effect = RuntimeError("password=secret host=private-db")
    response = await client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["status"] == "error"
    assert response.json()["checks"][dependency] == "error"
    assert "secret" not in response.text and "private-db" not in response.text
    assert response.headers["cache-control"] == "no-store"
    check.side_effect = None
    assert (await client.get("/health/ready")).status_code == 200


async def test_timeout_cancels_pending_probe(client, monkeypatch):
    cancelled = asyncio.Event()

    async def stalled():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    health.check_postgres.side_effect = stalled
    monkeypatch.setattr(health, "CHECK_TIMEOUT_SECONDS", 0.02)
    response = await asyncio.wait_for(client.get("/health/ready"), timeout=1)
    assert response.status_code == 503
    assert cancelled.is_set()


async def test_dependencies_are_checked_concurrently(client):
    postgres_started, redis_started = asyncio.Event(), asyncio.Event()

    async def postgres():
        postgres_started.set()
        await redis_started.wait()

    async def redis():
        redis_started.set()
        await postgres_started.wait()

    health.check_postgres.side_effect = postgres
    health.check_redis.side_effect = redis
    assert (await asyncio.wait_for(client.get("/health/ready"), timeout=1)).status_code == 200


async def test_external_cancellation_is_not_swallowed():
    async def cancelled():
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await health.run_check(cancelled)


def test_health_is_hidden_from_openapi():
    paths = build_app().openapi()["paths"]
    assert "/health/live" not in paths
    assert "/health/ready" not in paths


@pytest.mark.parametrize("failure", [False, True])
async def test_postgres_uses_read_only_query_and_closes_connection(monkeypatch, failure):
    connection = SimpleNamespace(execute=AsyncMock(side_effect=RuntimeError() if failure else None))
    context = AsyncMock()
    context.__aenter__.return_value = connection
    context.__aexit__.return_value = False
    monkeypatch.setitem(sys.modules, "db.session", SimpleNamespace(
        engine=SimpleNamespace(connect=Mock(return_value=context)),
    ))
    assert await health.run_check(health.check_postgres) == ("error" if failure else "ok")
    assert str(connection.execute.call_args.args[0]) == "SELECT 1"
    context.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("stage", ["acquire", "query"])
async def test_postgres_timeout_bounds_pool_acquisition_and_query(monkeypatch, stage):
    async def stalled(*args):
        await asyncio.Event().wait()

    context = AsyncMock()
    context.__aexit__.return_value = False
    context.__aenter__.return_value = SimpleNamespace(execute=stalled)
    if stage == "acquire":
        context.__aenter__.side_effect = stalled
    monkeypatch.setitem(sys.modules, "db.session", SimpleNamespace(
        engine=SimpleNamespace(connect=Mock(return_value=context)),
    ))
    monkeypatch.setattr(health, "CHECK_TIMEOUT_SECONDS", 0.02)
    assert await health.run_check(health.check_postgres) == "error"
    assert context.__aexit__.await_count == (0 if stage == "acquire" else 1)


@pytest.mark.parametrize("result", [True, False, RuntimeError("offline"), "timeout"])
async def test_redis_uses_actual_broker_and_closes_connection(monkeypatch, result):
    async def stalled():
        await asyncio.Event().wait()

    connection = AsyncMock()
    connection.__aenter__.return_value = connection
    connection.__aexit__.return_value = False
    if result == "timeout":
        connection.ping.side_effect = stalled
    elif isinstance(result, Exception):
        connection.ping.side_effect = result
    else:
        connection.ping.return_value = result
    redis = SimpleNamespace(from_url=Mock(return_value=connection))
    monkeypatch.setitem(sys.modules, "redis.asyncio", SimpleNamespace(Redis=redis))
    monkeypatch.setitem(sys.modules, "core.config", SimpleNamespace(
        settings=SimpleNamespace(CELERY_BROKER_URL="redis://test-broker:6379/2"),
    ))
    monkeypatch.setattr(health, "CHECK_TIMEOUT_SECONDS", 0.02)
    assert await health.run_check(health.check_redis) == ("ok" if result is True else "error")
    redis.from_url.assert_called_once_with("redis://test-broker:6379/2", socket_connect_timeout=1, socket_timeout=1)
    connection.__aexit__.assert_awaited_once()
