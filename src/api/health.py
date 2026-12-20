"""Health routes independent of authentication and application startup."""
import asyncio
from collections.abc import Awaitable, Callable

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text


SERVICE_NAME = "o3go-campaigner"
CHECK_TIMEOUT_SECONDS = 3.0
router = APIRouter(prefix="/health", include_in_schema=False)


async def check_postgres() -> None:
    from db.session import engine

    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


async def check_redis() -> None:
    from redis.asyncio import Redis
    from core.config import settings

    async with Redis.from_url(
        settings.CELERY_BROKER_URL,
        socket_connect_timeout=1,
        socket_timeout=1,
    ) as client:
        if not await client.ping():
            raise RuntimeError("Redis did not respond to PING")


async def run_check(probe: Callable[[], Awaitable[None]]) -> str:
    try:
        # Bound pool acquisition, I/O and connection cleanup together.
        await asyncio.wait_for(probe(), timeout=CHECK_TIMEOUT_SECONDS)
    except Exception:
        # Connection strings and exception details must not leave the service.
        return "error"
    return "ok"


def health_response(checks: dict[str, str]) -> JSONResponse:
    healthy = all(status == "ok" for status in checks.values())
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "service": SERVICE_NAME,
            "status": "ok" if healthy else "error",
            "checks": checks,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/live")
async def liveness() -> JSONResponse:
    return health_response({})


@router.get("/ready")
async def readiness() -> JSONResponse:
    postgres, redis = await asyncio.gather(
        run_check(check_postgres), run_check(check_redis),
    )
    return health_response({"postgres": postgres, "redis": redis})
