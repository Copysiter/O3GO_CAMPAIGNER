"""API-key use is granted by ownership or an explicit user default assignment."""

from fastapi import HTTPException
from sqlalchemy import or_, select

from models.api_key import ApiKey
from models.user import UserApiKeys


def available_api_keys_statement(user):
    statement = select(ApiKey)
    if not user.is_superuser:
        assigned = select(UserApiKeys.api_key).where(UserApiKeys.user_id == user.id)
        statement = statement.where(or_(
            ApiKey.user_id == user.id,
            ApiKey.value.in_(assigned),
        ))
    return statement


async def validate_api_keys(db, user, values, *, existing_keys=()):
    """Validate new assignments, allowing an owner's existing campaign links to remain.

    Callers supplying existing_keys must first check access to that campaign.
    A campaign link does not grant use of its key in any other campaign.
    """
    if any(not isinstance(value, str) for value in (values or [])):
        raise HTTPException(422, "Ожидается список строковых API-ключей")
    keys = list(dict.fromkeys(values or []))
    retained = set(existing_keys)
    new_keys = [key for key in keys if key not in retained]
    if new_keys:
        statement = available_api_keys_statement(user).where(ApiKey.value.in_(new_keys))
        allowed = (await db.execute(statement)).unique().scalars().all()
        if len(allowed) != len(new_keys):
            raise HTTPException(422, "Один из выбранных API-ключей недоступен")
    return keys
