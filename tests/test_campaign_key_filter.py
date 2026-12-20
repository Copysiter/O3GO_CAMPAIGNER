from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select

import crud
import models
from api.v1.endpoints.campaigns import campaign_list_filters
from models.user import UserApiKeys


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE campaign (id INTEGER PRIMARY KEY, status INTEGER)")
        conn.exec_driver_sql("INSERT INTO campaign VALUES (1, 0), (2, 0), (3, 1), (4, 0), (5, 0)")
        models.ApiKey.__table__.create(conn)
        models.CampaignApiKeys.__table__.create(conn)
        models.CampaignTags.__table__.create(conn)
        UserApiKeys.__table__.create(conn)
        conn.exec_driver_sql("INSERT INTO api_key (id, user_id, value) VALUES "
                             "(10, 7, '001'), (11, 7, 'null'), (12, 8, 'foreign'), "
                             "(13, 9, 'assigned-default')")
        conn.exec_driver_sql("INSERT INTO user_api_keys VALUES (7, 'assigned-default')")
        conn.exec_driver_sql("INSERT INTO campaign_api_keys VALUES "
                             "(1, '001'), (1, 'null'), (2, 'null'), (3, '001'), "
                             "(4, 'foreign'), (5, 'assigned-default')")
        conn.exec_driver_sql("INSERT INTO campaign_tags VALUES (1, 20), (3, 20), (4, 20)")
        yield conn
    engine.dispose()


@pytest.mark.parametrize(("key_ids", "is_admin", "extra", "expected"), [
    ([10], False, [], [1, 3]),
    ([10, 11], False, [], [1, 2, 3]),
    ([12], False, [], []),
    ([13], False, [], [5]),
    ([12], True, [], [4]),
    ([99], True, [], []),
    ([10, 11], True, [{"field": "tags", "operator": "eq", "value": 20},
                       {"field": "status", "operator": "eq", "value": 0}], [1]),
])
def test_campaign_key_filter(connection, key_ids, is_admin, extra, expected):
    user = SimpleNamespace(id=7, is_superuser=is_admin)
    filters = [{"field": "api_keys", "operator": "eq", "value": key_id} for key_id in key_ids]
    conditions = crud.campaign.get_filters(campaign_list_filters(filters + extra, user))
    query = select(models.Campaign.id).where(*conditions).order_by(models.Campaign.id)
    assert list(connection.execute(query).scalars()) == expected


@pytest.mark.parametrize("condition", [
    {"operator": "eq"}, {"operator": "isnull"}, {"operator": "neq", "value": 10},
    {"operator": "eq", "value": "invalid"}, {"operator": "eq", "value": 2**63},
    {"operator": "overlaps", "value": []},
])
def test_invalid_key_filter_is_rejected(condition):
    user = SimpleNamespace(id=7, is_superuser=False)
    with pytest.raises(HTTPException) as exc:
        campaign_list_filters([{"field": "api_keys", **condition}], user)
    assert exc.value.status_code == 422
