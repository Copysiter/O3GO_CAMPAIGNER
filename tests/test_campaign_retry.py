import asyncio
from datetime import datetime

import pytest

from crud.campaign import campaign as campaign_crud
from models.campaign import (
    Campaign,
    CampaignAndroids,
    CampaignApiKeys,
    CampaignTags,
)
from models.campaign_dst import CampaignDst
from schemas.status import CampaignDstStatus, CampaignStatus


class FakeScalarResult:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def all(self):
        return self.rows


class FakeCampaignResult:
    def __init__(self, campaign):
        self.campaign = campaign

    def unique(self):
        return self

    def scalar_one_or_none(self):
        return self.campaign


class FakeDb:
    def __init__(self, source_dsts, fail_insert=False):
        self.source_dsts = source_dsts
        self.fail_insert = fail_insert
        self.campaign = None
        self.inserted_rows = []
        self.select_count = 0
        self.committed = False
        self.rolled_back = False

    async def execute(self, statement, params=None):
        if params is not None:
            if self.fail_insert:
                raise RuntimeError("insert failed")
            self.inserted_rows.extend(params)
            return None

        self.select_count += 1
        if self.select_count == 1:
            return FakeScalarResult(self.source_dsts)
        return FakeCampaignResult(self.campaign)

    def add(self, campaign):
        campaign.id = 999
        self.campaign = campaign

    async def flush(self):
        pass

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True


def make_source():
    return Campaign(
        id=10,
        name="September campaign",
        user_id=20,
        schedule={1: [9, 10]},
        msg_template="Hello {field_1}",
        msg_attempts=3,
        msg_sending_timeout=60,
        msg_status_timeout=120,
        follow_limit=5,
        webhook_url="https://example.com/webhook",
        order=7,
        status=CampaignStatus.COMPLETE,
        keys=[CampaignApiKeys(api_key="key-1")],
        campaign_androids=[CampaignAndroids(device="device-1")],
        campaign_tags=[CampaignTags(tag_id=30)],
    )


def test_retry_undelivered_resets_delivery_state_and_copies_configuration():
    old_ts = datetime(2025, 1, 1)
    source_dst = CampaignDst(
        id=100,
        ext_id="external-1",
        campaign_id=10,
        src_addr="device-number",
        dst_addr="79001112233",
        field_1="Alex",
        text="Prepared https://short.test/link",
        reply_text="Old reply",
        reply_ts=old_ts,
        attempts=0,
        status=CampaignDstStatus.UNDELIVERED,
        error="timeout",
        score=0.75,
        create_ts=old_ts,
        sent_ts=old_ts,
        update_ts=old_ts,
    )
    db = FakeDb([source_dst])

    retry = asyncio.run(
        campaign_crud.retry_undelivered(db=db, source=make_source())
    )

    assert db.committed is True
    assert db.rolled_back is False
    assert retry.id == 999
    assert retry.name == "[Retry] September campaign"
    assert retry.user_id == 20
    assert retry.status == CampaignStatus.CREATED
    assert retry.msg_total == 1
    assert retry.msg_sent == 0
    assert retry.msg_delivered == 0
    assert retry.msg_undelivered == 0
    assert retry.msg_failed == 0
    assert retry.follow_count == 0
    assert retry.link_clicks == 0
    assert retry.fake_clicks == 0
    assert list(retry.api_keys) == ["key-1"]
    assert list(retry.androids) == ["device-1"]
    assert [item.tag_id for item in retry.campaign_tags] == [30]

    row = db.inserted_rows[0]
    assert row["campaign_id"] == 999
    assert row["ext_id"] == "external-1"
    assert row["dst_addr"] == "79001112233"
    assert row["text"] == "Prepared https://short.test/link"
    assert row["attempts"] == 3
    assert row["status"] == CampaignDstStatus.CREATED
    assert row["src_addr"] is None
    assert row["error"] is None
    assert row["sent_ts"] is None
    assert row["update_ts"] is None
    assert row.get("reply_text") is None
    assert row.get("reply_ts") is None
    assert (row["expire_ts"] - row["create_ts"]).total_seconds() == 60


def test_retry_undelivered_does_not_create_empty_campaign():
    db = FakeDb([])

    retry = asyncio.run(
        campaign_crud.retry_undelivered(db=db, source=make_source())
    )

    assert retry is None
    assert db.campaign is None
    assert db.committed is False


def test_retry_undelivered_rolls_back_insert_failure():
    source_dst = CampaignDst(
        id=100,
        campaign_id=10,
        dst_addr="79001112233",
        status=CampaignDstStatus.UNDELIVERED,
    )
    db = FakeDb([source_dst], fail_insert=True)

    with pytest.raises(RuntimeError, match="insert failed"):
        asyncio.run(
            campaign_crud.retry_undelivered(db=db, source=make_source())
        )

    assert db.committed is False
    assert db.rolled_back is True
