"""PostgreSQL integration tests.

Set REPLY_TEST_DATABASE_URL to an isolated PostgreSQL database.
The tests create temporary schemas and apply the reply migration there.
"""
import asyncio
import os
import runpy
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from schemas.status import CampaignDstStatus, CampaignStatus
from services.message import reply_processing


pytestmark = pytest.mark.skipif(
    not os.getenv("REPLY_TEST_DATABASE_URL"), reason="PostgreSQL required",
)
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations/versions/21eb30d42d53_.py"
)
OWNER = SimpleNamespace(id=7, is_superuser=False)


def migrate(connection, direction):
    migration = runpy.run_path(str(MIGRATION))
    with Operations.context(MigrationContext.configure(connection)):
        migration[direction]()


@asynccontextmanager
async def reply_database():
    schema = "reply_test_" + uuid4().hex
    engine = create_async_engine(
        os.environ["REPLY_TEST_DATABASE_URL"],
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(text("""
                CREATE TABLE campaign (
                    id bigint PRIMARY KEY, user_id bigint NOT NULL,
                    status integer NOT NULL, msg_total integer DEFAULT 1,
                    msg_sent integer DEFAULT 1, msg_delivered integer DEFAULT 1,
                    msg_undelivered integer DEFAULT 0, msg_failed integer DEFAULT 0,
                    ban_count integer DEFAULT 0
                )
            """))
            await conn.execute(text("""
                CREATE TABLE campaign_dst (
                    id bigint PRIMARY KEY,
                    campaign_id bigint REFERENCES campaign(id) ON DELETE CASCADE,
                    dst_addr text, text text,
                    status integer NOT NULL, attempts integer DEFAULT 2,
                    ban_count integer DEFAULT 0,
                    sent_ts timestamp, expire_ts timestamp, update_ts timestamp
                )
            """))
            await conn.execute(text("""
                INSERT INTO campaign (id, user_id, status)
                VALUES (1, 7, :status)
            """), {"status": CampaignStatus.COMPLETE})
            await conn.execute(text("""
                INSERT INTO campaign_dst
                    (id, campaign_id, dst_addr, text, status, sent_ts, expire_ts, update_ts)
                VALUES
                    (10, 1, '79001112233', 'Outgoing message', :status,
                     timestamp '2026-01-01 10:00:00',
                     timestamp '2026-01-01 12:00:00',
                     timestamp '2026-01-01 11:00:00')
            """), {"status": CampaignDstStatus.DELIVERED})
            await conn.run_sync(migrate, "upgrade")
        yield engine
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


async def snapshot(engine):
    async with engine.connect() as conn:
        dst = (await conn.execute(text(
            "SELECT * FROM campaign_dst WHERE id = 10"
        ))).mappings().one()
        campaign = (await conn.execute(text(
            "SELECT * FROM campaign WHERE id = 1"
        ))).mappings().one()
    return dict(dst), dict(campaign)


async def add_other_recipients(engine):
    async with engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO campaign (id, user_id, status) VALUES (2, 8, 3)
        """))
        await conn.execute(text("""
            INSERT INTO campaign_dst (id, campaign_id, dst_addr, text, status)
            VALUES
                (11, 1, '79001112233', 'Duplicate', 2),
                (12, 1, '79009999999', 'Other recipient', 2),
                (20, 2, '79001112233', 'Other campaign', 2),
                (21, 2, '79001112233', 'Other campaign duplicate', 2)
        """))


async def all_destinations(engine):
    async with engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT * FROM campaign_dst ORDER BY id"
        ))).mappings().all()
    return {row["id"]: dict(row) for row in rows}


@pytest.mark.asyncio
async def test_migration_preserves_existing_messages_and_downgrades():
    async with reply_database() as engine:
        dst, _ = await snapshot(engine)
        assert dst["text"] == "Outgoing message"
        assert dst["reply_text"] is None
        assert dst["reply_ts"] is None
        async with engine.begin() as conn:
            await conn.run_sync(migrate, "downgrade")
        dst, _ = await snapshot(engine)
        assert dst["text"] == "Outgoing message"
        assert "reply_text" not in dst and "reply_ts" not in dst


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [
    CampaignDstStatus.WAITING, CampaignDstStatus.CREATED, CampaignDstStatus.SENT,
    CampaignDstStatus.DELIVERED, CampaignDstStatus.UNDELIVERED, CampaignDstStatus.FAILED,
])
@pytest.mark.parametrize("campaign_status", [
    CampaignStatus.COMPLETE, CampaignStatus.STOPPED,
])
async def test_reply_does_not_change_delivery_state(status, campaign_status):
    async with reply_database() as engine:
        async with engine.begin() as conn:
            await conn.execute(text(
                "UPDATE campaign_dst SET status = :status WHERE id = 10"
            ), {"status": status})
            await conn.execute(text(
                "UPDATE campaign SET status = :status WHERE id = 1"
            ), {"status": campaign_status})
        before_dst, before_campaign = await snapshot(engine)
        reply = 'Да!\n"Ответ" & <b>текст</b> 👍'
        ts = datetime(2026, 7, 17, 10, 30)
        async with AsyncSession(engine) as session:
            first = await reply_processing(
                session, OWNER, id=10, reply_text=reply, reply_ts=ts,
            )
            repeated = await reply_processing(
                session, OWNER, id=10, reply_text=reply, reply_ts=ts,
            )
            older = await reply_processing(
                session, OWNER, id=10, reply_text="Old",
                reply_ts=ts - timedelta(minutes=1),
            )
        assert first == repeated == older
        after_dst, after_campaign = await snapshot(engine)
        assert after_dst.pop("reply_text") == reply
        assert after_dst.pop("reply_ts") == ts
        before_dst.pop("reply_text")
        before_dst.pop("reply_ts")
        assert before_dst == after_dst
        assert before_campaign == after_campaign


@pytest.mark.asyncio
@pytest.mark.parametrize(("user_id", "is_superuser", "message_id", "allowed"), [
    (7, False, 10, True), (8, False, 10, False),
    (8, True, 10, True), (7, False, 999, False),
])
async def test_reply_checks_owner_and_message_id(user_id, is_superuser, message_id, allowed):
    async with reply_database() as engine:
        async with AsyncSession(engine) as session:
            user = SimpleNamespace(id=user_id, is_superuser=is_superuser)
            if allowed:
                await reply_processing(session, user, id=message_id, reply_text="Reply")
            else:
                with pytest.raises(HTTPException) as error:
                    await reply_processing(session, user, id=message_id, reply_text="Reply")
                assert error.value.status_code == 404
                await session.rollback()
        dst, _ = await snapshot(engine)
        assert dst["reply_text"] == ("Reply" if allowed else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_ts", [False, True])
async def test_pair_updates_all_duplicates_but_not_other_recipients_or_campaigns(explicit_ts):
    async with reply_database() as engine:
        await add_other_recipients(engine)
        before = await all_destinations(engine)
        _, before_campaign = await snapshot(engine)
        ts = datetime(2026, 7, 17, 10) if explicit_ts else None
        start = datetime.utcnow()
        async with AsyncSession(engine) as session:
            result = await reply_processing(
                session, OWNER, campaign_id=1, dst_addr="79001112233",
                reply_text="Reply for both", reply_ts=ts,
            )
        end = datetime.utcnow()
        assert [row["id"] for row in result] == [10, 11]
        assert all(row["reply_text"] == "Reply for both" for row in result)
        assert result[0]["reply_ts"] == result[1]["reply_ts"]

        after = await all_destinations(engine)
        for id in (10, 11):
            assert after[id]["reply_text"] == "Reply for both"
            if explicit_ts:
                assert after[id]["reply_ts"] == ts
            else:
                assert start <= after[id]["reply_ts"] <= end
            # Only reply fields are allowed to change.
            after[id]["reply_text"] = before[id]["reply_text"]
            after[id]["reply_ts"] = before[id]["reply_ts"]
        assert after == before
        _, after_campaign = await snapshot(engine)
        assert after_campaign == before_campaign


@pytest.mark.asyncio
@pytest.mark.parametrize(("id", "allowed"), [(10, True), (999, False), (20, False)])
async def test_id_priority_never_updates_pair_matches(id, allowed):
    async with reply_database() as engine:
        await add_other_recipients(engine)
        async with AsyncSession(engine) as session:
            kwargs = dict(
                id=id, campaign_id=2 if allowed else 1,
                dst_addr="79001112233", reply_text="Only by ID",
            )
            if allowed:
                result = await reply_processing(session, OWNER, **kwargs)
                assert result["id"] == id
            else:
                with pytest.raises(HTTPException) as error:
                    await reply_processing(session, OWNER, **kwargs)
                assert error.value.status_code == 404
                await session.rollback()
        rows = await all_destinations(engine)
        for row in rows.values():
            assert row["reply_text"] == ("Only by ID" if allowed and row["id"] == id else None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("user_id", "superuser", "campaign_id", "dst_addr", "allowed"), [
    (7, False, 2, "79001112233", False),
    (8, False, 2, "79001112233", True),
    (7, True, 2, "79001112233", True),
    (7, False, 999, "79001112233", False),
    (7, False, 1, "79000000000", False),
    (7, False, 1, "+79001112233", False),
])
async def test_pair_checks_exact_match_and_owner(user_id, superuser, campaign_id, dst_addr, allowed):
    async with reply_database() as engine:
        await add_other_recipients(engine)
        user = SimpleNamespace(id=user_id, is_superuser=superuser)
        async with AsyncSession(engine) as session:
            kwargs = dict(campaign_id=campaign_id, dst_addr=dst_addr, reply_text="Reply")
            if allowed:
                result = await reply_processing(session, user, **kwargs)
                assert [row["id"] for row in result] == [20, 21]
            else:
                with pytest.raises(HTTPException) as error:
                    await reply_processing(session, user, **kwargs)
                assert error.value.status_code == 404
                await session.rollback()
        rows = await all_destinations(engine)
        for row in rows.values():
            expected = "Reply" if allowed and row["campaign_id"] == campaign_id else None
            assert row["reply_text"] == expected


@pytest.mark.asyncio
async def test_pair_applies_timestamp_rules_to_each_duplicate():
    async with reply_database() as engine:
        await add_other_recipients(engine)
        async with engine.begin() as conn:
            await conn.execute(text("""
                UPDATE campaign_dst SET reply_text = :reply, reply_ts = :ts
                WHERE id = :id
            """), [
                {"id": 10, "reply": "Newer", "ts": datetime(2026, 7, 17, 12)},
                {"id": 11, "reply": "Older", "ts": datetime(2026, 7, 17, 10)},
            ])
        async with AsyncSession(engine) as session:
            kwargs = dict(
                campaign_id=1, dst_addr="79001112233",
                reply_text="Current", reply_ts=datetime(2026, 7, 17, 11),
            )
            first = await reply_processing(session, OWNER, **kwargs)
            repeated = await reply_processing(session, OWNER, **kwargs)
        assert first == repeated
        assert [row["reply_text"] for row in first] == ["Newer", "Current"]
        rows = await all_destinations(engine)
        assert rows[10]["reply_ts"] == datetime(2026, 7, 17, 12)
        assert rows[11]["reply_ts"] == datetime(2026, 7, 17, 11)


@pytest.mark.asyncio
async def test_pair_timestamp_conflict_leaves_all_matches_unchanged():
    async with reply_database() as engine:
        await add_other_recipients(engine)
        ts = datetime(2026, 7, 17, 10)
        async with engine.begin() as conn:
            await conn.execute(text("""
                UPDATE campaign_dst SET reply_text = 'Existing', reply_ts = :ts
                WHERE id = 11
            """), {"ts": ts})
        before = await all_destinations(engine)
        async with AsyncSession(engine) as session:
            with pytest.raises(HTTPException) as error:
                await reply_processing(
                    session, OWNER, campaign_id=1, dst_addr="79001112233",
                    reply_text="Conflicting", reply_ts=ts,
                )
            assert error.value.status_code == 409
            await session.rollback()
        assert await all_destinations(engine) == before


@pytest.mark.asyncio
async def test_concurrent_pair_and_id_replies_keep_latest_for_all_duplicates():
    async with reply_database() as engine:
        await add_other_recipients(engine)
        async def register(hour, **selectors):
            async with AsyncSession(engine) as session:
                return await reply_processing(
                    session, OWNER, reply_text=f"Reply {hour}",
                    reply_ts=datetime(2026, 7, 17, hour), **selectors,
                )
        pair = {"campaign_id": 1, "dst_addr": "79001112233"}
        await asyncio.gather(
            register(11, **pair), register(10, **pair),
            register(12, id=11), register(13, **pair),
        )
        rows = await all_destinations(engine)
        for id in (10, 11):
            assert rows[id]["reply_text"] == "Reply 13"
            assert rows[id]["reply_ts"] == datetime(2026, 7, 17, 13)


@pytest.mark.asyncio
async def test_concurrent_replies_keep_latest_timestamp():
    async with reply_database() as engine:
        async def register(hour):
            async with AsyncSession(engine) as session:
                return await reply_processing(
                    session, OWNER, id=10, reply_text=f"Reply {hour}",
                    reply_ts=datetime(2026, 7, 17, hour),
                )
        await asyncio.gather(register(11), register(10), register(12))
        dst, _ = await snapshot(engine)
        assert dst["reply_text"] == "Reply 12"
        assert dst["reply_ts"] == datetime(2026, 7, 17, 12)


@pytest.mark.asyncio
async def test_concurrent_conflicting_replies_do_not_overwrite_each_other():
    async with reply_database() as engine:
        async def register(reply):
            async with AsyncSession(engine) as session:
                try:
                    await reply_processing(
                        session, OWNER, id=10, reply_text=reply,
                        reply_ts=datetime(2026, 7, 17, 10),
                    )
                    return 200
                except HTTPException as error:
                    await session.rollback()
                    return error.status_code
        results = await asyncio.gather(register("First"), register("Second"))
        assert sorted(results) == [200, 409]
        dst, _ = await snapshot(engine)
        assert dst["reply_text"] in {"First", "Second"}
