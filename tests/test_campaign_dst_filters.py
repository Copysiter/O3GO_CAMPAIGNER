"""Filter messages in a campaign by content and delivery status."""
import pytest
from sqlalchemy import create_engine, insert, select

from crud.campaign_dst import campaign_dst
from models.campaign_dst import CampaignDst


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    CampaignDst.__table__.create(engine)
    try:
        with engine.begin() as conn:
            conn.execute(insert(CampaignDst), [
                {"id": id, "text": value, "reply_text": value}
                for id, value in enumerate(
                    ["alpha beta", "alpha gamma", "beta alpha", "delta", None, ""],
                    start=1,
                )
            ])
            yield conn
    finally:
        engine.dispose()


@pytest.mark.parametrize("field", ["text", "reply_text"])
@pytest.mark.parametrize(("operator", "value", "expected"), [
    ("eq", "alpha beta", [1]),
    ("neq", "alpha beta", [2, 3, 4, 6]),
    ("startswith", "alpha", [1, 2]),
    ("contains", "alpha", [1, 2, 3]),
    ("doesnotcontain", "alpha", [4, 6]),
    ("endswith", "alpha", [3]),
    ("isnull", None, [5]),
    ("isnotnull", None, [1, 2, 3, 4, 6]),
    ("isempty", None, [6]),
    ("isnotempty", None, [1, 2, 3, 4]),
    ("isnullorempty", None, [5, 6]),
    ("isnotnullorempty", None, [1, 2, 3, 4]),
])
def test_message_and_reply_support_all_default_string_filters(
    connection, field, operator, value, expected,
):
    filter_in = {"field": field, "operator": operator}
    if value is not None:
        filter_in["value"] = value
    statement = (
        select(CampaignDst.id)
        .where(*campaign_dst.get_filters([filter_in]))
        .order_by(CampaignDst.id)
    )
    assert list(connection.execute(statement).scalars()) == expected


@pytest.mark.parametrize("value", [None, ""])
def test_null_filter_also_accepts_an_explicit_value(connection, value):
    statement = select(CampaignDst.id).where(*campaign_dst.get_filters([
        {"field": "reply_text", "operator": "isnull", "value": value},
    ]))
    assert list(connection.execute(statement).scalars()) == [5]


def test_selected_statuses_include_zero_and_null_within_the_campaign(connection):
    connection.execute(insert(CampaignDst), [
        {"id": 7, "campaign_id": 1, "status": 0},
        {"id": 8, "campaign_id": 1, "status": 2},
        {"id": 9, "campaign_id": 1, "status": None},
        {"id": 10, "campaign_id": 1, "status": 3},
        {"id": 11, "campaign_id": 2, "status": 2},
    ])
    statement = select(CampaignDst.id).where(*campaign_dst.get_filters([
        {"field": "status", "operator": "overlaps", "value": [0, 2, None]},
        {"field": "campaign_id", "operator": "eq", "value": 1},
    ])).order_by(CampaignDst.id)
    assert list(connection.execute(statement).scalars()) == [7, 8, 9]
