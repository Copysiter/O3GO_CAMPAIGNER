from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import openpyxl
import pytest
from sqlalchemy import create_engine, insert
from sqlalchemy.dialects.postgresql import asyncpg

from api.v1.endpoints import campaigns
from crud.link import link as link_crud
from models.link import Link
from schemas.status import CampaignDstStatus


@pytest.fixture
def link_db():
    """Execute real link queries in memory without a PostgreSQL server."""
    engine = create_engine("sqlite://")
    try:
        Link.__table__.create(engine)
        with engine.connect() as connection:
            yield SimpleNamespace(
                connection=connection,
                execute=AsyncMock(side_effect=connection.execute),
            )
    finally:
        engine.dispose()


def insert_links(db, rows):
    db.connection.execute(
        insert(Link.__table__),
        [
            {
                "campaign_id": campaign_id,
                "dst_addr": dst_addr,
                "clicks": clicks,
                "original": "https://example.com",
            }
            for campaign_id, dst_addr, clicks in rows
        ],
    )


def assert_campaign_only_query(db, campaign_id):
    db.execute.assert_awaited_once()
    statement = db.execute.call_args.args[0]
    compiled = statement.compile(dialect=asyncpg.dialect())
    assert compiled.params == {
        "campaign_id_1": campaign_id,
        "clicks_1": 0,
    }
    assert "SELECT DISTINCT link.dst_addr" in str(compiled)
    assert " IN " not in str(compiled)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "campaign_id, expected",
    [(501, {"79000000000"}), (999, set())],
)
async def test_campaign_clicked_recipients(link_db, campaign_id, expected):
    insert_links(link_db, [
        (501, "79000000000", 1),
        (501, "79000000000", 5),
        (501, "79000000001", 0),
        (502, "79000000001", 2),
        (502, "79000000002", 1),
        (501, "79000000003", -1),
        (501, "79000000004", None),
        (501, None, 1),
        (501, "", 1),
    ])

    recipients = await link_crud.get_campaign_clicked_recipients(
        link_db, campaign_id=campaign_id,
    )

    assert recipients == expected
    assert_campaign_only_query(link_db, campaign_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("recipient_count", [1_000, 18_000])
async def test_report_uses_campaign_clicks(
    monkeypatch, link_db, recipient_count,
):
    campaign = SimpleNamespace(
        id=501,
        name="Report test",
        msg_total=recipient_count,
        msg_template="Hello",
    )
    recipients = [
        SimpleNamespace(
            campaign_id=campaign.id,
            dst_addr=f"7900{index:07d}",
            sent_ts=None,
            status=CampaignDstStatus.CREATED,
            text="Prepared message",
            **{f"field_{field}": None for field in range(1, 6)},
        )
        for index in range(recipient_count)
    ]
    insert_links(link_db, [
        (campaign.id, recipients[0].dst_addr, 1),
        (campaign.id, recipients[0].dst_addr, 3),
        (campaign.id, recipients[-1].dst_addr, 1),
        (campaign.id, recipients[1].dst_addr, 0),
        (502, recipients[1].dst_addr, 1),
    ])
    monkeypatch.setattr(
        campaigns.crud.campaign, "get", AsyncMock(return_value=campaign),
    )
    monkeypatch.setattr(
        campaigns.crud.campaign_dst,
        "get_rows",
        AsyncMock(return_value=recipients),
    )
    pair_lookup = AsyncMock(
        side_effect=AssertionError("Report must not query recipient pairs"),
    )
    monkeypatch.setattr(campaigns.crud.link, "get_clicked_pairs", pair_lookup)

    response = await campaigns.download_campaign_report(
        db=link_db, campaign_id=campaign.id,
    )
    content = b"".join([chunk async for chunk in response.body_iterator])

    pair_lookup.assert_not_called()
    assert_campaign_only_query(link_db, campaign.id)
    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith(
        "attachment; filename=501_report_",
    )
    workbook = openpyxl.load_workbook(BytesIO(content), read_only=True)
    try:
        sheet = workbook.active
        assert sheet.max_row == recipient_count + 1
        rows = list(sheet.iter_rows(values_only=True))
        assert rows[0][4] == "Клики"
        assert [row[1] for row in rows[1:]] == [
            recipient.dst_addr for recipient in recipients
        ]
        assert [row[4] for row in rows[1:]] == (
            [1] + [0] * (recipient_count - 2) + [1]
        )
    finally:
        workbook.close()
