"""GEO import integration against PostgreSQL, isolated in temporary schemas.

Set GEO_TEST_DATABASE_URL to a PostgreSQL asyncpg URL. Every test drops only
the schema it created; no application tables or external send services are used.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import os
from pathlib import Path
import runpy
from types import SimpleNamespace
from uuid import UUID, uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import crud
import models
from db.base_class import Base
from schemas.campaign import CampaignFromImportRequest
from schemas.status import CampaignDstStatus, CampaignStatus
from services import campaign_import as imports
from services.campaign_creation import create_from_import
from services.campaign_geo_report import get_import_report_rows
from services.message import check_processing, get_next_processing, get_processing


pytestmark = pytest.mark.skipif(
    not os.getenv("GEO_TEST_DATABASE_URL"), reason="PostgreSQL required",
)
MIGRATION = Path(__file__).resolve().parents[1] / "migrations/versions/geo_import_20261114.py"
OWNER = SimpleNamespace(id=7, is_superuser=False, permissions=["campaign.manage"])
OTHER = SimpleNamespace(id=8, is_superuser=False, permissions=["campaign.manage"])
ADMIN = SimpleNamespace(id=9, is_superuser=True, permissions=[])


@pytest.fixture(autouse=True)
def isolated_imports(tmp_path, monkeypatch):
    monkeypatch.setattr(imports, "import_root", lambda: tmp_path / "imports")


@asynccontextmanager
async def geo_database(create_tables=True):
    schema = "geo_test_" + uuid4().hex
    engine = create_async_engine(
        os.environ["GEO_TEST_DATABASE_URL"],
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            if create_tables:
                await connection.run_sync(Base.metadata.create_all)
        if create_tables:
            async with AsyncSession(engine) as session:
                session.add_all([
                    models.User(id=user.id, login=f"user-{user.id}", hashed_password="unused")
                    for user in (OWNER, OTHER, ADMIN)
                ])
                await session.commit()
        yield engine
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()


def import_request(user=OWNER, **overrides):
    uploaded = imports.create_import(
        "phones.txt", b"79991234567\n77011234567\n919876543210\n79991234567\n", user.id,
    )
    values = {
        "import_id": uploaded["import_id"], "name": "GEO integration",
        "msg_template": "Message https://example.test/original",
        "split_by_geo": True, "msg_sending_timeout": 60,
    }
    values.update(overrides)
    return CampaignFromImportRequest(**values)


async def db_counts(engine):
    async with AsyncSession(engine) as session:
        return tuple([
            await session.scalar(select(func.count()).select_from(model))
            for model in (models.Campaign, models.CampaignDst)
        ])


@pytest.mark.asyncio
async def test_split_is_atomic_and_retry_succeeds_after_second_group_failure(monkeypatch):
    async with geo_database() as engine:
        request = import_request()
        async with AsyncSession(engine, expire_on_commit=False) as session:
            original_flush = session.flush
            calls = 0

            async def fail_second_group(*args, **kwargs):
                nonlocal calls
                calls += 1
                await original_flush(*args, **kwargs)
                if calls == 2:
                    raise RuntimeError("Simulated second GEO failure")

            monkeypatch.setattr(session, "flush", fail_second_group)
            with pytest.raises(RuntimeError, match="second GEO failure"):
                await create_from_import(session, OWNER, request)
        assert await db_counts(engine) == (0, 0)

        async with AsyncSession(engine, expire_on_commit=False) as session:
            result, jobs = await create_from_import(session, OWNER, request)
        assert result["created_count"] == 3
        assert len(jobs) == 3
        assert await db_counts(engine) == (3, 4)


@pytest.mark.asyncio
async def test_concurrent_creation_is_idempotent_and_survives_deleted_upload():
    async with geo_database() as engine:
        request = import_request()

        async def create():
            async with AsyncSession(engine, expire_on_commit=False) as session:
                return await create_from_import(session, OWNER, request)

        results = await asyncio.gather(create(), create(), create())
        assert results[0][0] == results[1][0] == results[2][0]
        assert sorted(len(jobs) for _, jobs in results) == [0, 0, 3]
        assert await db_counts(engine) == (3, 4)
        imports.remove_import(request.import_id, OWNER.id)
        repeated, jobs = await create()
        assert repeated == results[0][0]
        assert jobs == []


@pytest.mark.asyncio
async def test_permission_and_upload_ownership_are_enforced_before_creation():
    async with geo_database() as engine:
        request = import_request()
        denied = SimpleNamespace(id=OWNER.id, is_superuser=False, permissions=[])
        async with AsyncSession(engine, expire_on_commit=False) as session:
            with pytest.raises(HTTPException) as error:
                await create_from_import(session, denied, request)
            assert error.value.status_code == 403
            with pytest.raises(imports.CampaignImportError) as error:
                await create_from_import(session, OTHER, request)
            assert error.value.status_code == 404
            with pytest.raises(HTTPException) as error:
                await create_from_import(session, OWNER, request.model_copy(update={"user_id": OTHER.id}))
            assert error.value.status_code == 403
        assert await db_counts(engine) == (0, 0)


@pytest.mark.asyncio
async def test_reports_and_idempotency_results_do_not_expose_other_owners():
    async with geo_database() as engine:
        request = import_request()
        async with AsyncSession(engine, expire_on_commit=False) as session:
            result, _ = await create_from_import(session, OWNER, request)
            assert {item["name"] for item in result["campaigns"]} == {
                "[ru] GEO integration", "[kz] GEO integration", "[in] GEO integration",
            }
            with pytest.raises(HTTPException) as error:
                await create_from_import(session, OTHER, request)
            assert error.value.status_code == 404
            owner_rows = await get_import_report_rows(session, request.import_id, OWNER)
            assert len(owner_rows) == 4
            assert all(row.link == "https://example.test/original" for row in owner_rows)
            assert await get_import_report_rows(session, request.import_id, OTHER) is None
            assert len(await get_import_report_rows(session, request.import_id, ADMIN)) == 4
            assert await get_import_report_rows(session, uuid4(), OWNER) is None


@pytest.mark.asyncio
async def test_invalid_rows_require_explicit_exclusion():
    async with geo_database() as engine:
        request = import_request()
        invalid_upload = imports.create_import("phones.txt", b"79991234567\ninvalid\n", OWNER.id)
        request.import_id = UUID(invalid_upload["import_id"])
        async with AsyncSession(engine, expire_on_commit=False) as session:
            with pytest.raises(HTTPException) as error:
                await create_from_import(session, OWNER, request)
            assert error.value.status_code == 422
            assert await db_counts(engine) == (0, 0)
            request.exclude_invalid = True
            result, _ = await create_from_import(session, OWNER, request)
        assert result["created_count"] == 1
        assert await db_counts(engine) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("previous_status", [CampaignStatus.CREATED, CampaignStatus.STOPPED])
async def test_import_deadlines_begin_only_at_first_start(bulk, previous_status):
    async with geo_database() as engine:
        future_start = datetime.utcnow() + timedelta(hours=1)
        request = import_request(split_by_geo=False, start_ts=future_start)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            result, _ = await create_from_import(session, OWNER, request)
            campaign_id = result["campaigns"][0]["id"]
            destinations = (await session.execute(select(models.CampaignDst))).scalars().all()
            assert all(row.expire_ts is None for row in destinations)
            assert all(row.status == CampaignDstStatus.CREATED for row in destinations)
            campaign = await crud.campaign.get(session, id=campaign_id)
            if previous_status != CampaignStatus.CREATED:
                campaign.status = previous_status
                await session.commit()
            if bulk:
                await crud.campaign.update_rows(session, ids=[campaign_id], obj_in={"status": CampaignStatus.RUNNING}, user_id=OWNER.id)
            else:
                await crud.campaign.update(session, db_obj=campaign, obj_in={"status": CampaignStatus.RUNNING})
            await session.refresh(destinations[0])
            assert destinations[0].expire_ts == future_start + timedelta(seconds=60)
            original_expiry = destinations[0].expire_ts
            await crud.campaign.update_rows(session, ids=[campaign_id], obj_in={"status": CampaignStatus.STOPPED}, user_id=OWNER.id)
            await crud.campaign.update_rows(session, ids=[campaign_id], obj_in={"status": CampaignStatus.RUNNING}, user_id=OWNER.id)
            await session.refresh(destinations[0])
            assert destinations[0].expire_ts == original_expiry


@pytest.mark.asyncio
async def test_first_start_uses_simultaneously_edited_timeout_and_start_date():
    async with geo_database() as engine:
        request = import_request(split_by_geo=False)
        future_start = datetime.utcnow() + timedelta(hours=2)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            result, _ = await create_from_import(session, OWNER, request)
            campaign = await crud.campaign.get(session, id=result["campaigns"][0]["id"])
            await crud.campaign.update(session, db_obj=campaign, obj_in={
                "status": CampaignStatus.RUNNING, "start_ts": future_start,
                "msg_sending_timeout": 120,
            })
            expires = (await session.execute(select(models.CampaignDst.expire_ts))).scalars().all()
            assert expires == [future_start + timedelta(seconds=120)] * 4


@pytest.mark.asyncio
async def test_direct_message_lookup_uses_only_the_requested_geo_campaign():
    async with geo_database() as engine:
        request = import_request(follow_limit=100)
        now = datetime.utcnow()
        async with AsyncSession(engine, expire_on_commit=False) as session:
            result, _ = await create_from_import(session, OWNER, request)
            campaigns = {c["geo"]: c["id"] for c in result["campaigns"]}
            waiting = (await session.execute(select(models.CampaignDst).where(
                models.CampaignDst.campaign_id == campaigns["KZ"],
            ))).scalar_one()
            waiting.status = CampaignDstStatus.WAITING
            await session.commit()
            selection = {"campaign_id": campaigns["RU"], "now": now, "weekday": now.isoweekday(), "hour": now.hour}
            assert await check_processing(session, OWNER, **selection) is True
            offered = await get_next_processing(session, OWNER, **selection)
            assert offered["phone"] == "79991234567"
            with pytest.raises(HTTPException) as error:
                await get_processing(session, OWNER, campaign_id=campaigns["RU"], dst_addr="77011234567")
            assert error.value.status_code == 404
            offered_waiting = await get_processing(session, OWNER, campaign_id=campaigns["KZ"], dst_addr="77011234567")
            assert offered_waiting["phone"] == "77011234567"


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", [{"device": "test-device"}, {"api_key": "test-key"}])
async def test_assigned_messages_require_running_campaign_and_scheduled_hour(selector):
    now = datetime(2026, 11, 16, 10)
    request = import_request(
        user=ADMIN, androids=["test-device"], api_keys=["test-key"],
        schedule={now.isoweekday(): [now.hour]},
    )
    async with geo_database() as engine:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            session.add(models.ApiKey(user_id=ADMIN.id, value="test-key"))
            await session.commit()
            result, _ = await create_from_import(session, ADMIN, request)
            selection = {**selector, "now": now, "weekday": now.isoweekday(), "hour": now.hour}
            assert not await check_processing(session, ADMIN, **selection)
            with pytest.raises(HTTPException) as error:
                await get_next_processing(session, ADMIN, **selection)
            assert error.value.status_code == 404

            kz_id = next(c["id"] for c in result["campaigns"] if c["geo"] == "KZ")
            campaign = await session.get(models.Campaign, kz_id)
            campaign.status = CampaignStatus.RUNNING
            await session.commit()
            later = now + timedelta(hours=1)
            outside_schedule = {**selection, "now": later, "hour": later.hour}
            assert not await check_processing(session, ADMIN, **outside_schedule)
            with pytest.raises(HTTPException) as error:
                await get_next_processing(session, ADMIN, **outside_schedule)
            assert error.value.status_code == 404
            assert await check_processing(session, ADMIN, **selection)
            offered = await get_next_processing(session, ADMIN, **selection)
            assert offered["phone"] == "77011234567"


def migrate(connection, direction):
    migration = runpy.run_path(str(MIGRATION))
    with Operations.context(MigrationContext.configure(connection)):
        migration[direction]()


@pytest.mark.asyncio
async def test_geo_migration_roundtrip_preserves_legacy_campaign_and_message():
    async with geo_database(create_tables=False) as engine:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE campaign (id bigint PRIMARY KEY, name text, status integer)"))
            await connection.execute(text("CREATE TABLE campaign_dst (id bigint PRIMARY KEY, campaign_id bigint, dst_addr text, text text)"))
            await connection.execute(text("INSERT INTO campaign VALUES (1, 'Existing campaign', 1)"))
            await connection.execute(text("INSERT INTO campaign_dst VALUES (10, 1, '79991234567', 'Existing message')"))
            await connection.run_sync(migrate, "upgrade")
            campaign = (await connection.execute(text("SELECT * FROM campaign"))).mappings().one()
            destination = (await connection.execute(text("SELECT * FROM campaign_dst"))).mappings().one()
            assert campaign["name"] == "Existing campaign" and campaign["status"] == 1
            assert campaign["import_id"] is None and campaign["geo"] is None
            assert destination["text"] == "Existing message"
            assert destination["geo"] is None and destination["link"] is None
            await connection.run_sync(migrate, "downgrade")
            campaign = (await connection.execute(text("SELECT * FROM campaign"))).mappings().one()
            destination = (await connection.execute(text("SELECT * FROM campaign_dst"))).mappings().one()
            assert dict(campaign) == {"id": 1, "name": "Existing campaign", "status": 1}
            assert dict(destination) == {"id": 10, "campaign_id": 1, "dst_addr": "79991234567", "text": "Existing message"}
