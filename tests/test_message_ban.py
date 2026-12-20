"""PostgreSQL integration checks for atomic ban accounting.

Set BAN_TEST_DATABASE_URL to an isolated PostgreSQL database to run them.
"""
import asyncio
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from api.ext.v1.endpoints.messages import router
from schemas.status import CampaignDstStatus, CampaignStatus
from services.message import ban_processing


def test_ban_is_a_get_endpoint():
    assert any(
        route.path == "/ban" and "GET" in route.methods
        for route in router.routes
    )


@asynccontextmanager
async def ban_database():
    schema = "ban_test_" + uuid4().hex
    engine = create_async_engine(
        os.environ["BAN_TEST_DATABASE_URL"],
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(text("""
                CREATE TABLE campaign (
                    id bigint PRIMARY KEY, user_id bigint NOT NULL,
                    ban_count integer NOT NULL DEFAULT 0,
                    msg_total integer NOT NULL DEFAULT 0,
                    msg_failed integer NOT NULL DEFAULT 0,
                    msg_delivered integer NOT NULL DEFAULT 0,
                    msg_undelivered integer NOT NULL DEFAULT 0,
                    status integer NOT NULL
                )
            """))
            await conn.execute(text("""
                CREATE TABLE campaign_dst (
                    id bigint PRIMARY KEY, campaign_id bigint REFERENCES campaign(id),
                    status integer NOT NULL, attempts integer NOT NULL,
                    ban_count integer NOT NULL DEFAULT 0,
                    expire_ts timestamp, update_ts timestamp
                )
            """))
        yield engine
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def insert_message(engine, *, status, attempts):
    async with engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO campaign
                (id, user_id, msg_total, msg_failed, msg_delivered,
                 msg_undelivered, status)
            VALUES
                (1, 7, 1, :failed, :delivered, :undelivered, :campaign_status)
        """), {
            "failed": int(status == CampaignDstStatus.FAILED),
            "delivered": int(status == CampaignDstStatus.DELIVERED),
            "undelivered": int(status == CampaignDstStatus.UNDELIVERED),
            "campaign_status": (
                CampaignStatus.COMPLETE if status in (
                    CampaignDstStatus.DELIVERED,
                    CampaignDstStatus.UNDELIVERED,
                ) else CampaignStatus.RUNNING
            ),
        })
        await conn.execute(text("""
            INSERT INTO campaign_dst
                (id, campaign_id, status, attempts, expire_ts, update_ts)
            VALUES (10, 1, :status, :attempts,
                    timestamp '2025-01-01 12:00:00', timestamp '2025-01-01 11:00:00')
        """), {"status": status, "attempts": attempts})


@pytest.mark.skipif(not os.getenv("BAN_TEST_DATABASE_URL"), reason="PostgreSQL required")
@pytest.mark.parametrize("old_status", [
    CampaignDstStatus.WAITING,
    CampaignDstStatus.CREATED,
    CampaignDstStatus.SENT,
    CampaignDstStatus.DELIVERED,
    CampaignDstStatus.UNDELIVERED,
    CampaignDstStatus.FAILED,
])
@pytest.mark.parametrize("attempts", [0, 2])
def test_ban_any_status_and_count_repeated_events(old_status, attempts):
    async def check():
        async with ban_database() as engine:
            await insert_message(engine, status=old_status, attempts=attempts)
            user = SimpleNamespace(id=7, is_superuser=False)
            async with AsyncSession(engine) as session:
                first = await ban_processing(session, user, id=10)
                second = await ban_processing(session, user, id=10)

            assert first["status"] == second["status"] == (
                CampaignDstStatus.name(old_status).lower()
            )
            assert (first["ban_count"], second["ban_count"]) == (1, 2)
            assert (first["campaign_ban_count"], second["campaign_ban_count"]) == (1, 2)
            async with engine.connect() as conn:
                dst = (await conn.execute(text("""
                    SELECT status, attempts, ban_count, expire_ts, update_ts
                    FROM campaign_dst WHERE id = 10
                """))).mappings().one()
                campaign = (await conn.execute(text("""
                    SELECT ban_count, msg_failed, msg_delivered, msg_undelivered, status
                    FROM campaign WHERE id = 1
                """))).mappings().one()
            assert dst["status"] == old_status
            assert dst["attempts"] == attempts
            assert dst["ban_count"] == campaign["ban_count"] == 2
            assert str(dst["expire_ts"]) == "2025-01-01 12:00:00"
            assert str(dst["update_ts"]) == "2025-01-01 11:00:00"
            assert campaign["msg_failed"] == int(old_status == CampaignDstStatus.FAILED)
            assert campaign["msg_delivered"] == int(
                old_status == CampaignDstStatus.DELIVERED
            )
            assert campaign["msg_undelivered"] == int(
                old_status == CampaignDstStatus.UNDELIVERED
            )
            assert campaign["status"] == (
                CampaignStatus.COMPLETE if old_status in (
                    CampaignDstStatus.DELIVERED,
                    CampaignDstStatus.UNDELIVERED,
                ) else CampaignStatus.RUNNING
            )

    asyncio.run(check())


@pytest.mark.skipif(not os.getenv("BAN_TEST_DATABASE_URL"), reason="PostgreSQL required")
def test_ban_checks_owner_and_does_not_double_count_on_concurrent_requests():
    async def check():
        async with ban_database() as engine:
            await insert_message(engine, status=CampaignDstStatus.SENT, attempts=2)
            async with AsyncSession(engine) as session:
                with pytest.raises(HTTPException) as exc:
                    await ban_processing(
                        session, SimpleNamespace(id=8, is_superuser=False), id=10
                    )
                assert exc.value.status_code == 404
                await session.rollback()

            async def register_ban():
                async with AsyncSession(engine) as session:
                    return await ban_processing(
                        session, SimpleNamespace(id=8, is_superuser=True), id=10
                    )

            results = await asyncio.gather(register_ban(), register_ban())
            assert sorted(row["ban_count"] for row in results) == [1, 2]
            async with engine.connect() as conn:
                counts = (await conn.execute(text("""
                    SELECT c.ban_count, d.ban_count AS dst_ban_count,
                           c.msg_failed, d.status
                    FROM campaign c JOIN campaign_dst d ON d.campaign_id = c.id
                """))).mappings().one()
            assert counts == {
                "ban_count": 2, "dst_ban_count": 2,
                "msg_failed": 0, "status": CampaignDstStatus.SENT,
            }

    asyncio.run(check())
