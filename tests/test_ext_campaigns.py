from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import models
import schemas
from api.ext.v1.endpoints import campaigns


class FakeScalarResult:
    def __init__(self, rows):
        self.rows = rows

    def unique(self):
        return self

    def scalars(self):
        return self

    def all(self):
        return self.rows


class RelationSession:
    def __init__(self, rows_by_model):
        self.rows_by_model = rows_by_model
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        model = statement.column_descriptions[0]["entity"]
        return FakeScalarResult(self.rows_by_model.get(model, []))


def test_external_campaign_request_normalizes_relation_values():
    request = schemas.ExternalCampaignCreate(
        name="  Campaign  ",
        androids=[" device-1 ", "device-1", ""],
        api_keys=[" key-1 ", "key-1"],
        tags=[" marketing ", "marketing"],
    )

    assert request.name == "Campaign"
    assert request.androids == ["device-1"]
    assert request.api_keys == ["key-1"]
    assert request.tags == ["marketing"]


@pytest.mark.asyncio
async def test_resolve_relations_uses_values_owned_by_user():
    tag = SimpleNamespace(
        id=30,
        name="marketing",
        keys=[SimpleNamespace(api_key="tag-key")],
    )
    db = RelationSession({
        models.Android: [SimpleNamespace(device="device-1")],
        models.Tag: [tag],
        models.ApiKey: [
            SimpleNamespace(value="direct-key"),
            SimpleNamespace(value="tag-key"),
        ],
    })

    result = await campaigns.resolve_relations(
        db,
        user=SimpleNamespace(id=10, is_superuser=False),
        androids=["device-1"],
        api_keys=["direct-key"],
        tags=["marketing"],
    )

    assert result == (
        ["device-1"],
        ["direct-key"],
        [30],
        ["marketing"],
    )
    assert all(
        len(statement._where_criteria) == 2
        for statement in db.statements
    )


@pytest.mark.asyncio
async def test_superuser_can_use_relations_owned_by_other_users():
    tag = SimpleNamespace(id=30, name="marketing", keys=[])
    db = RelationSession({
        models.Android: [SimpleNamespace(device="device-1")],
        models.Tag: [tag],
        models.ApiKey: [SimpleNamespace(value="key-1")],
    })

    result = await campaigns.resolve_relations(
        db,
        user=SimpleNamespace(id=10, is_superuser=True),
        androids=["device-1"],
        api_keys=["key-1"],
        tags=["marketing"],
    )

    assert result == (["device-1"], ["key-1"], [30], ["marketing"])
    assert all(
        len(statement._where_criteria) == 1
        for statement in db.statements
    )


@pytest.mark.asyncio
async def test_resolve_relations_rejects_unknown_values():
    db = RelationSession({})

    with pytest.raises(HTTPException) as error:
        await campaigns.resolve_relations(
            db,
            user=SimpleNamespace(id=10, is_superuser=False),
            androids=["missing-device"],
            api_keys=["missing-key"],
            tags=["missing-tag"],
        )

    assert error.value.status_code == 422
    assert error.value.detail["androids"] == ["missing-device"]
    assert error.value.detail["api_keys"] == ["missing-key"]
    assert error.value.detail["tags"] == ["missing-tag"]


@pytest.mark.asyncio
async def test_create_external_campaign_sets_full_time_schedule(monkeypatch):
    captured = {}

    async def fake_resolve_relations(*args, **kwargs):
        return ["device-1"], ["key-1"], [30], ["marketing"]

    async def fake_create(*, db, obj_in):
        captured["campaign"] = obj_in
        return SimpleNamespace(
            id=100,
            name=obj_in.name,
            status=obj_in.status,
            create_ts=obj_in.create_ts,
            start_ts=None,
            stop_ts=None,
            androids=["device-1"],
            api_keys=["key-1"],
            tags=[SimpleNamespace(name="marketing")],
        )

    monkeypatch.setattr(campaigns, "resolve_relations", fake_resolve_relations)
    monkeypatch.setattr(campaigns.crud.campaign, "create", fake_create)

    await campaigns.create_campaign(
        db=SimpleNamespace(),
        user=SimpleNamespace(id=10),
        campaign_in=schemas.ExternalCampaignCreate(
            name="Campaign",
            androids=["device-1"],
            api_keys=["key-1"],
            tags=["marketing"],
        ),
    )

    campaign_in = captured["campaign"]
    assert campaign_in.androids == ["device-1"]
    assert campaign_in.api_keys == ["key-1"]
    assert campaign_in.tags == [30]
    assert campaign_in.schedule == campaigns.FULL_TIME_SCHEDULE
    assert set(campaign_in.schedule) == set(range(1, 8))
    assert all(
        hours == list(range(24))
        for hours in campaign_in.schedule.values()
    )


class LifecycleSession:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1

    async def refresh(self, campaign):
        return None


def make_campaign(status):
    return SimpleNamespace(
        id=100,
        name="Campaign",
        status=status,
        create_ts=None,
        start_ts=None,
        stop_ts=None,
        androids=[],
        api_keys=[],
        tags=[],
    )


@pytest.mark.asyncio
async def test_start_and_stop_external_campaign(monkeypatch):
    db = LifecycleSession()
    campaign = make_campaign(schemas.CampaignStatus.CREATED)

    async def fake_get_owned_campaign(*args, **kwargs):
        return campaign

    monkeypatch.setattr(
        campaigns,
        "get_owned_campaign",
        fake_get_owned_campaign,
    )

    started = await campaigns.start_campaign(
        campaign_id=campaign.id,
        db=db,
        user=SimpleNamespace(id=10),
    )
    assert started["status"] == schemas.CampaignStatus.RUNNING
    assert started["start_ts"] is not None

    stopped = await campaigns.stop_campaign(
        campaign_id=campaign.id,
        db=db,
        user=SimpleNamespace(id=10),
    )
    assert stopped["status"] == schemas.CampaignStatus.STOPPED
    assert stopped["stop_ts"] is not None
    assert db.commits == 2
