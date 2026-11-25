import os
import re

import pandas as pd
import openpyxl

from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from typing import Any, List, Dict
from datetime import datetime, timedelta
from io import BytesIO
from uuid import UUID
from celery import group
from starlette.concurrency import run_in_threadpool

from fastapi import (
    APIRouter, BackgroundTasks, Body, Depends, Request, HTTPException, status
)
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.encoders import jsonable_encoder

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.permissions import AUTO_SHORTEN_LINKS_PERMISSION
from api import deps
from tasks import prepare_campaign, check_dst_batch

import crud, models, schemas
from services.android import AndroidService
from services.api_key_access import available_api_keys_statement, validate_api_keys
from services.link import create_clicker_task

router = APIRouter()


@router.post("/from-import", response_model=schemas.CampaignImportResult, status_code=201)
async def create_import_campaigns(
    *,
    campaign_in: schemas.CampaignFromImportRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
):
    from services.campaign_creation import create_from_import, dispatch_import_jobs
    from services.campaign_import import CampaignImportError
    try:
        result, jobs = await create_from_import(db, current_user, campaign_in)
    except CampaignImportError as exc:
        raise HTTPException(exc.status_code, exc.detail) from exc
    if jobs:
        background_tasks.add_task(dispatch_import_jobs, jobs, campaign_in, current_user.ext_api_key)
        if campaign_in.clicker_url:
            background_tasks.add_task(
                create_clicker_task, campaign_id=result["campaigns"][0]["id"],
                url=campaign_in.clicker_url, x_api_key=current_user.ext_api_key,
                clicks_goal=campaign_in.clicker_goal, start_time=campaign_in.clicker_start_ts,
                end_time=campaign_in.clicker_stop_ts, geo=campaign_in.clicker_geo,
                click_type=campaign_in.clicker_type, split_713=campaign_in.clicker_split,
                utm_source=campaign_in.clicker_utm_source,
            )
    return result


@router.get("/imports/{import_id}/geo-links-report")
async def download_import_geo_report(
    import_id: UUID,
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
):
    from services.campaign_geo_report import get_import_report_rows, build_geo_workbook
    if not current_user.is_superuser and not any(
        permission in current_user.permissions for permission in ("campaign.read", "campaign.manage")
    ):
        raise HTTPException(403, "Недостаточно прав для просмотра отчёта")
    rows = await get_import_report_rows(db, import_id, current_user)
    if rows is None:
        raise HTTPException(404, "Кампании загрузки не найдены")
    content = await run_in_threadpool(build_geo_workbook, rows)
    return StreamingResponse(
        BytesIO(content),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="links-geo-{import_id}.xlsx"'},
    )

AUTO_SHORTEN_TOKEN_RE = re.compile(
    r"\[short\].*?\[/short\]|https?://[^\s<>\[\]\"']+",
    re.IGNORECASE | re.DOTALL,
)


def mark_links_for_shortening(text: str) -> str:
    """Wrap unmarked HTTP(S) URLs in the existing shortening syntax."""
    def replace_token(match: re.Match) -> str:
        token = match.group(0)
        if token.lower().startswith("[short]"):
            return token

        url = token
        suffix = ""
        while url and url[-1] in ".,!?;:":
            suffix = url[-1] + suffix
            url = url[:-1]
        while url.endswith(")") and url.count(")") > url.count("("):
            suffix = ")" + suffix
            url = url[:-1]
        while url.endswith("}") and url.count("}") > url.count("{"):
            suffix = "}" + suffix
            url = url[:-1]

        return f"[short]{url}[/short]{suffix}"

    return AUTO_SHORTEN_TOKEN_RE.sub(replace_token, text)


def can_auto_shorten_links(user: models.User) -> bool:
    return user.is_superuser or AUTO_SHORTEN_LINKS_PERMISSION in user.permissions


def extract_links(msg_template: str, dst_data: Dict) -> List[str]:
    """
    Extract links from msg_template that need to be shortened.

    Args:
        msg_template: Template with [short]...[/short] placeholders
        dst_data: Dictionary with field values (field_1, field_2, etc.)

    Returns:
        List of unique URLs to shorten
    """
    pattern = r"\[short\](.+?)\[/short\]"
    matches = re.findall(pattern, msg_template)

    urls = []
    for match in matches:
        # Check if it's a field reference like {field_1}
        if match.startswith("{field_") and match.endswith("}"):
            field_name = match[1:-1]  # Remove { }
            field_value = dst_data.get(field_name, "")
            if field_value:
                urls.append(field_value)
        else:
            # Direct URL in template
            urls.append(match)

    # Return unique URLs preserving order
    seen = set()
    unique_urls = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            unique_urls.append(url)

    return unique_urls


async def validate_campaign_tags(db, user, tag_ids, *, existing_ids=()):
    """An existing campaign tag can be retained without granting its use elsewhere."""
    if not tag_ids or user.is_superuser:
        return
    if "campaign.assign_tags" not in user.permissions:
        raise HTTPException(403, "Недостаточно прав для назначения тегов")
    new_ids = set(tag_ids) - set(existing_ids)
    if new_ids:
        allowed = (await db.execute(select(models.Tag.id).where(
            models.Tag.id.in_(new_ids), models.Tag.user_id == user.id,
        ))).scalars().all()
        if len(allowed) != len(new_ids):
            raise HTTPException(422, "Один из выбранных тегов недоступен")


def campaign_list_filters(filters: list, user: models.User) -> list:
    grouped = {"tags": [], "status": [], "api_keys": []}
    result = []
    for group in filters:
        for entry in group.get("filters") or [group]:
            field = entry["field"]
            if field == "api_keys":
                operator = entry.get("operator")
                if operator not in ("eq", "in", "overlaps"):
                    raise HTTPException(status_code=422, detail="Unsupported API key filter operator")
                value = entry.get("value")
                key_ids = [value] if operator == "eq" else value
                if not isinstance(key_ids, list) or not key_ids or not all(
                    type(key_id) is int and -(2**63) <= key_id < 2**63 for key_id in key_ids
                ):
                    raise HTTPException(status_code=422, detail="Expected numeric API key IDs")
                grouped[field].extend(key_ids)
            elif field in grouped:
                grouped[field].append(entry["value"])
            else:
                result.append(entry)

    if grouped["tags"]:
        result.append({
            "relationship": models.Campaign.campaign_tags,
            "field": models.CampaignTags.tag_id,
            "operator": "overlaps",
            "value": grouped["tags"],
        })
    if grouped["status"]:
        result.append({"field": "status", "operator": "overlaps", "value": grouped["status"]})
    if key_ids := grouped["api_keys"]:
        key_values = available_api_keys_statement(user).with_only_columns(
            models.ApiKey.value,
        ).where(models.ApiKey.id.in_(key_ids))
        result.append({"field": "api_keys", "operator": "in", "value": key_values})
    return result


@router.get("/", response_model=schemas.CampaignRows)
async def read_campaigns(
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
    filters: List[schemas.Filter] = Depends(deps.request_filters),
    orders: List[schemas.Order] = Depends(deps.request_orders),
    skip: int = 0,
    limit: int = 100,
) -> Any:
    """
    Retrieve campaigns.
    """
    if not orders:
        orders = [{"field": "id", "dir": "desc"}]
    filters = campaign_list_filters(filters, current_user)

    if current_user.is_superuser:
        campaigns = await crud.campaign.get_rows(
            db, skip=skip, limit=limit, filters=filters, orders=orders
        )
        count = await crud.campaign.get_count(db, filters=filters)
    else:
        campaigns = await crud.campaign.get_rows_by_user(
            db,
            user_id=current_user.id,
            filters=filters,
            orders=orders,
            skip=skip,
            limit=limit,
        )
        count = await crud.campaign.get_count_by_user(
            db, user_id=current_user.id, filters=filters
        )

    # Получаем данные Android устройств
    android = AndroidService()
    data = await android.get_device_options(x_api_key=current_user.ext_api_key)

    # Создаём словарь для быстрого маппинга value -> text
    android_map = {
        item["value"]: item["text"]
        for item in data
        if "value" in item and "text" in item
    }

    # Обогащаем каждую кампанию полем android_names
    for campaign in campaigns:
        campaign.android_names = []
        if campaign.androids:
            for android_id in campaign.androids:
                android_name = android_map.get(android_id, android_id)
                campaign.android_names.append(android_name)

    return {"data": campaigns, "total": count}


@router.post("/", response_model=schemas.Campaign)
async def create_campaign(
    *,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
    campaign_in: schemas.CampaignRequest,
) -> Any:
    """
    Create new campaign.
    """

    if campaign_in.auto_shorten_links and not can_auto_shorten_links(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not enough permissions to automatically shorten links",
        )

    ts = datetime.utcnow()
    campaign_user_id = campaign_in.user_id if campaign_in.user_id else current_user.id
    if not current_user.is_superuser:
        if "campaign.manage" not in current_user.permissions:
            raise HTTPException(403, "Недостаточно прав для создания кампаний")
        if campaign_user_id != current_user.id:
            raise HTTPException(403, "Нельзя создать кампанию другого пользователя")
    can_assign_api_keys = (
        current_user.is_superuser
        or "campaign.assign_api_keys" in current_user.permissions
    )
    campaign_api_keys = campaign_in.api_keys

    if not can_assign_api_keys:
        campaign_user = current_user
        if campaign_user.id != campaign_user_id:
            campaign_user = await crud.user.get(db=db, id=campaign_user_id)
        campaign_api_keys = list(campaign_user.api_keys or []) if campaign_user else []

    campaign_api_keys = await validate_api_keys(db, current_user, campaign_api_keys)
    await validate_campaign_tags(db, current_user, campaign_in.tags)

    campaign_db_in = schemas.CampaignCreate(
        name=campaign_in.name,
        user_id=campaign_user_id,
        webhook_url=campaign_in.webhook_url,
        api_keys=campaign_api_keys,
        androids=campaign_in.androids,
        tags=campaign_in.tags,
        schedule=campaign_in.schedule,
        msg_attempts=campaign_in.msg_attempts,
        msg_sending_timeout=campaign_in.msg_sending_timeout,
        msg_status_timeout=campaign_in.msg_status_timeout,
        msg_template=campaign_in.msg_template,
        follow_limit=campaign_in.follow_limit,
        order=campaign_in.order,
        create_ts=ts,
        start_ts=campaign_in.start_ts,
        stop_ts=campaign_in.stop_ts,
        status=campaign_in.status,
    )

    campaign_dst_in = []
    fields = campaign_in.data_fields

    if (
        campaign_in.data_text
        and campaign_in.data_text_row_sep
        and campaign_in.data_text_col_sep
    ):
        for line in campaign_in.data_text.split(campaign_in.data_text_row_sep):
            campaign_dst = {}
            campaign_dst["attempts"] = campaign_in.msg_attempts
            if campaign_in.msg_sending_timeout:
                campaign_dst["expire_ts"] = ts + timedelta(
                    seconds=campaign_in.msg_sending_timeout
                )
            row = line.split(campaign_in.data_text_col_sep)
            for f in fields:
                if (
                    f
                    in [
                        "dst_addr",
                        "field_1",
                        "field_2",
                        "field_3",
                        "field_4",
                        "field_5",
                    ]
                    and fields[f] is not None
                    and int(fields[f]) < len(row)
                ):
                    campaign_dst[f] = row[int(fields[f])]
            campaign_dst_in.append(campaign_dst)

    if campaign_in.data_file_name:
        ext = os.path.splitext(campaign_in.data_file_name)[1]
        data = pd.DataFrame()
        if ext in [".csv", ".txt"]:
            try:
                data = pd.read_csv(
                    f"upload/{campaign_in.data_file_name}", sep="[\s+|,;:]", header=None
                )
            except pd.errors.ParserError:
                data = pd.read_csv(f"upload/{campaign_in.data_file_name}", header=None)
            data = data.astype(str)
        if ext in [".xls", ".xlsx"]:
            data = pd.read_excel(
                f"upload/{campaign_in.data_file_name}", sheet_name=0, header=None
            )
            data = data.astype(str)
        for i, row in data.iterrows():
            campaign_dst = {}
            campaign_dst["attempts"] = campaign_in.msg_attempts
            if campaign_in.msg_sending_timeout:
                campaign_dst["expire_ts"] = ts + timedelta(
                    seconds=campaign_in.msg_sending_timeout
                )
            for i in fields:
                if (
                    i
                    in [
                        "dst_addr",
                        "field_1",
                        "field_2",
                        "field_3",
                        "field_4",
                        "field_5",
                    ]
                    and fields[i] is not None
                    and int(fields[i]) in row
                ):
                    campaign_dst[i] = row[int(fields[i])].strip().strip('"').strip("'")
            campaign_dst_in.append(campaign_dst)

    campaign_db_in.msg_total = len(campaign_dst_in)
    campaign = await crud.campaign.create(db=db, obj_in=campaign_db_in)

    if campaign.id and campaign_in.clicker_url:
        background_tasks.add_task(
            create_clicker_task,
            campaign_id=campaign.id,
            url=campaign_in.clicker_url,
            x_api_key=current_user.ext_api_key,
            clicks_goal=campaign_in.clicker_goal,
            start_time=campaign_in.clicker_start_ts,
            end_time=campaign_in.clicker_stop_ts,
            geo=campaign_in.clicker_geo,
            click_type=campaign_in.clicker_type,
            split_713=campaign_in.clicker_split,
            utm_source=campaign_in.clicker_utm_source,
        )

    if campaign.id and len(campaign_dst_in) > 0:
        # Добавляем campaign_id и заполняем text с подстановкой полей для всех записей
        for dst_data in campaign_dst_in:
            dst_data["campaign_id"] = campaign.id

            # Подстановка полей {field_1} ... {field_5}
            text_with_fields = campaign.msg_template or ""
            for field_name in [
                "field_1",
                "field_2",
                "field_3",
                "field_4",
                "field_5",
            ]:
                if dst_data.get(field_name):
                    text_with_fields = text_with_fields.replace(
                        "{" + field_name + "}", dst_data[field_name]
                    )
            if campaign_in.auto_shorten_links:
                text_with_fields = mark_links_for_shortening(text_with_fields)
            dst_data["text"] = text_with_fields

        # Проверяем наличие ссылок для сокращения
        has_links_to_shorten = False
        if campaign.msg_template:
            for dst_data in campaign_dst_in:
                links = extract_links(dst_data.get("text", campaign.msg_template), dst_data)
                if links:
                    has_links_to_shorten = True
                    break

        # Определяем шаги для prepare_campaign (сокращение ссылок и/или рерайт)
        steps = []
        if has_links_to_shorten:
            steps.append("shorten_links")
        if campaign_in.rewrite and campaign_in.provider:
            steps.append("rewrite")

        # Создаем записи campaign_dst
        # Статус WAITING только если есть сокращение ссылок или рерайт
        if steps:
            for dst_data in campaign_dst_in:
                dst_data["status"] = schemas.CampaignDstStatus.WAITING

            created_objects = await crud.campaign_dst.create_rows(
                db=db, obj_in=campaign_dst_in
            )

            # Запускаем Celery задачу предобработки (ссылки + рерайт)
            rewrite_config = None
            if campaign_in.rewrite and campaign_in.provider:
                api_key = ""
                if campaign_in.provider.lower() == "ollama":
                    api_key = settings.AI_OLLAMA_API_KEY
                elif campaign_in.provider.lower() == "openrouter":
                    api_key = settings.AI_OPENROUTER_API_KEY

                rewrite_config = {
                    "provider": campaign_in.provider,
                    "model": campaign_in.model,
                    "api_key": api_key,
                    "prompt": campaign_in.prompt or settings.AI_REWRITE_SYSTEM_PROMPT,
                }

            prepare_campaign.delay(
                campaign_id=campaign.id,
                steps=steps,
                x_api_key=current_user.ext_api_key,
                unique_shorten_link=campaign_in.unique_shorten_link,
                rewrite_config=rewrite_config,
            )
        else:
            # Нет сокращения ссылок или рерайта - сразу статус CREATED
            for dst_data in campaign_dst_in:
                dst_data["status"] = schemas.CampaignDstStatus.CREATED

            created_objects = await crud.campaign_dst.create_rows(
                db=db, obj_in=campaign_dst_in
            )

        # НЕЗАВИСИМАЯ проверка номеров (если требуется)
        # Не влияет на статус campaign_dst, запускается параллельно
        if campaign_in.check_dst:
            # Создаем батчи для проверки
            check_batches = [
                created_objects[i: i + settings.PHONE_CHECKER_BATCH_SIZE]
                for i in range(0, len(created_objects), settings.PHONE_CHECKER_BATCH_SIZE)
            ]

            check_tasks = []
            for batch in check_batches:
                batch_data = [
                    {"id": dst["id"], "phone": dst["dst_addr"]}
                    for dst in batch if dst.get("dst_addr")
                ]
                if batch_data:
                    check_tasks.append(check_dst_batch.si(batch_data))

            if check_tasks:
                job = group(*check_tasks)
                job.apply_async()

    return campaign


@router.post("/start", response_model=List[schemas.Campaign])
async def update_campaign_rows(
    *,
    current_user: models.User = Depends(deps.get_current_active_user),
    db: AsyncSession = Depends(deps.get_db),
    ids: List[int] = Body(..., embed=True),
) -> Any:
    """
    Start a campaigns.
    """
    user_id = None if current_user.is_superuser else current_user.id
    result = await crud.campaign.update_rows(
        db, ids=ids, user_id=user_id, obj_in={"status": schemas.CampaignStatus.RUNNING}
    )
    return result


@router.post("/stop", response_model=List[schemas.Campaign])
async def update_campaign_rows(
    *,
    current_user: models.User = Depends(deps.get_current_active_user),
    db: AsyncSession = Depends(deps.get_db),
    ids: List[int] = Body(..., embed=True),
) -> Any:
    """
    Start a campaigns.
    """
    user_id = None if current_user.is_superuser else current_user.id
    result = await crud.campaign.update_rows(
        db, ids=ids, user_id=user_id, obj_in={"status": schemas.CampaignStatus.STOPPED}
    )
    return result


@router.delete("/", response_model=List[int])
async def delete_campaign_rows(
    *,
    current_user: models.User = Depends(deps.get_current_active_user),
    db: AsyncSession = Depends(deps.get_db),
    ids: List[int] = Body(..., embed=True),
) -> Any:
    """
    Start a campaigns.
    """
    user_id = None if current_user.is_superuser else current_user.id
    result = await crud.campaign.delete_rows(db, ids=ids, user_id=user_id)
    return result


@router.put("/{id}", response_model=schemas.Campaign)
async def update_campaign(
    *,
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
    id: int,
    campaign_in: schemas.CampaignUpdate,
) -> Any:
    """
    Update a campaign.
    """
    campaign = await crud.campaign.get(db=db, id=id)
    if not campaign or (
        campaign.user_id != current_user.id and not current_user.is_superuser
    ):
        raise HTTPException(status_code=404, detail="Campaign not found")
    update_data = campaign_in.model_dump(exclude_unset=True)
    # Clients assign string values through api_keys, never raw ORM relations.
    update_data.pop("keys", None)
    if not current_user.is_superuser:
        if "campaign.manage" not in current_user.permissions:
            raise HTTPException(403, "Недостаточно прав для изменения кампаний")
        if "user_id" in update_data and update_data["user_id"] != campaign.user_id:
            raise HTTPException(403, "Нельзя изменить владельца кампании")
        if "campaign.assign_api_keys" not in current_user.permissions:
            update_data.pop("api_keys", None)
        if "campaign.assign_tags" not in current_user.permissions:
            update_data.pop("tags", None)
    if "tags" in update_data:
        await validate_campaign_tags(
            db, current_user, update_data["tags"],
            existing_ids=[link.tag_id for link in campaign.campaign_tags],
        )
    if "api_keys" in update_data:
        update_data["api_keys"] = await validate_api_keys(
            db, current_user, update_data["api_keys"],
            existing_keys=campaign.api_keys,
        )
    campaign = await crud.campaign.update(db=db, db_obj=campaign, obj_in=update_data)
    if campaign.create_ts:
        campaign.create_ts = campaign.create_ts.strftime("%Y-%m-%d %H:%M:%S")
    if campaign.start_ts:
        campaign.start_ts = campaign.start_ts.strftime("%Y-%m-%d %H:%M:%S")
    if campaign.stop_ts:
        campaign.stop_ts = campaign.stop_ts.strftime("%Y-%m-%d %H:%M:%S")
    return campaign


@router.post("/{id}/start", response_model=schemas.Campaign)
async def update_campaign(
    *,
    current_user: models.User = Depends(deps.get_current_active_user),
    db: AsyncSession = Depends(deps.get_db),
    id: int,
) -> Any:
    """
    Start a campaign.
    """
    campaign = await crud.campaign.get(db=db, id=id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    start_ts = campaign.start_ts if campaign.start_ts else datetime.utcnow()
    campaign = await crud.campaign.update(
        db=db,
        db_obj=campaign,
        obj_in={"status": schemas.CampaignStatus.RUNNING, "start_ts": start_ts},
    )
    return campaign


@router.post("/{id}/pause", response_model=schemas.Campaign)
async def update_campaign(
    *,
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
    id: int,
) -> Any:
    """
    Pause an campaign.
    """
    campaign = await crud.campaign.get(db=db, id=id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    stop_ts = campaign.stop_ts if campaign.stop_ts else datetime.utcnow()
    campaign = await crud.campaign.update(
        db=db, db_obj=campaign, obj_in={"status": schemas.CampaignStatus.PAUSED}
    )
    return campaign


@router.post("/{id}/stop", response_model=schemas.Campaign)
async def update_campaign(
    *,
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
    id: int,
) -> Any:
    """
    Stop an campaign.
    """
    campaign = await crud.campaign.get(db=db, id=id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    stop_ts = campaign.stop_ts if campaign.stop_ts else datetime.utcnow()
    campaign = await crud.campaign.update(
        db=db,
        db_obj=campaign,
        obj_in={"status": schemas.CampaignStatus.STOPPED, "stop_ts": stop_ts},
    )
    return campaign


@router.post("/{id}/check_dst", response_model=schemas.Campaign)
async def check_campaign_dst(
    *,
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
    id: int,
) -> Any:
    """
    Checking for all numbers in campaign.
    """
    campaign = await crud.campaign.get(db=db, id=id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    # Fetch all campaign_dst records for this campaign
    filters = [{"field": "campaign_id", "operator": "eq", "value": id}]
    campaign_dsts = await crud.campaign_dst.get_all(db=db, filters=filters)

    if not campaign_dsts:
        raise HTTPException(
            status_code=404, detail="No phone numbers found in campaign"
        )

    # Создаем батчи для проверки
    check_batches = [
        campaign_dsts[i : i + settings.PHONE_CHECKER_BATCH_SIZE]
        for i in range(0, len(campaign_dsts), settings.PHONE_CHECKER_BATCH_SIZE)
    ]

    check_tasks = []
    for batch in check_batches:
        batch_data = [
            {"id": dst.id, "phone": dst.dst_addr}
            for dst in batch if dst.dst_addr
        ]
        if batch_data:
            check_tasks.append(check_dst_batch.si(batch_data))

    if check_tasks:
        job = group(*check_tasks)
        job.apply_async()

    return campaign


@router.post(
    "/{id}/retry",
    response_model=schemas.Campaign,
    status_code=status.HTTP_201_CREATED,
)
async def retry_campaign(
    *,
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
    id: int,
) -> Any:
    """Create a campaign containing the source campaign's undelivered messages."""
    campaign = await crud.campaign.get(db=db, id=id)
    if not campaign or (
        campaign.user_id != current_user.id and not current_user.is_superuser
    ):
        raise HTTPException(status_code=404, detail="Campaign not found")

    retry = await crud.campaign.retry_undelivered(db=db, source=campaign)
    if not retry:
        raise HTTPException(
            status_code=404, detail="No undelivered messages found"
        )
    return retry


@router.get("/{id}", response_model=schemas.Campaign)
async def read_campaign(
    *,
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
    id: int,
) -> Any:
    """
    Get campaign by ID.
    """
    campaign = await crud.campaign.get(db=db, id=id)
    if not campaign or (
        campaign.user_id != current_user.id and not current_user.is_superuser
    ):
        raise HTTPException(status_code=404, detail="Campaign not found")
    return campaign


@router.delete("/{id}", response_model=schemas.Campaign)
async def delete_campaign(
    *,
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
    id: int,
) -> Any:
    """
    Delete an campaign.
    """
    campaign = await crud.campaign.get(db=db, id=id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    campaign = await crud.campaign.delete(db=db, id=id)
    return campaign


@router.get("/{id}/campaign_dst", response_model=schemas.CampaignDstRows)
async def read_campaign_campaign_dsts(
    *,
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
    id: int,
    filters: List[schemas.Filter] = Depends(deps.request_filters),
    orders: List[schemas.Order] = Depends(deps.request_orders),
    skip: int = 0,
    limit: int = 100,
    request: Request = None,
) -> Any:
    """
    Get campaign campaign_dsts.
    """
    campaign = await crud.campaign.get(db=db, id=id)
    if not campaign or (
        campaign.user_id != current_user.id and not current_user.is_superuser
    ):
        raise HTTPException(status_code=404, detail="Campaign not found")
    if not orders:
        orders = [{"field": "id", "dir": "asc"}]
    filters.append({"field": "campaign_id", "operator": "eq", "value": id})
    campaign_dst_rows = await crud.campaign_dst.get_rows(
        db=db, skip=skip, limit=limit, filters=filters, orders=orders
    )
    clicked_pairs = await crud.link.get_clicked_pairs(
        db, campaign_dsts=campaign_dst_rows
    )
    campaign_dsts = jsonable_encoder(campaign_dst_rows)
    for i in range(len(campaign_dsts)):
        campaign_dsts[i]["clicked_link"] = (
            campaign_dst_rows[i].campaign_id,
            campaign_dst_rows[i].dst_addr,
        ) in clicked_pairs
        if not campaign_dsts[i]["text"]:
            campaign_dsts[i]["text"] = campaign.msg_template or ""
            for j in range(1, 6):
                field = f"field_{j}"
                if campaign_dsts[i][field]:
                    campaign_dsts[i]["text"] = campaign_dsts[i]["text"].replace(
                        "{" + field + "}", campaign_dsts[i][field]
                    )
    count = await crud.campaign_dst.get_count(db=db, filters=filters)
    return JSONResponse({"data": campaign_dsts, "total": count})


@router.delete("/{id}/campaign_dst", response_model=schemas.Campaign)
async def delete_campaign_campaign_dsts(
    *,
    db: AsyncSession = Depends(deps.get_db),
    current_user: models.User = Depends(deps.get_current_active_user),
    id: int,
    ids: List[int] = Body(None, embed=True),
) -> Any:
    """
    Delete campaign DSTs. If ids is provided, delete only those rows.
    Otherwise delete all DSTs for the campaign.
    """
    campaign = await crud.campaign.get(db=db, id=id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if campaign.user_id != current_user.id and not current_user.is_superuser:
        raise HTTPException(
            status_code=400, detail="The user doesn't have enough privileges"
        )
    user_id = None if current_user.is_superuser else current_user.id
    rowcount = await crud.campaign_dst.delete_rows(
        db, campaign_id=id, ids=ids, user_id=user_id
    )
    is_partial_delete = ids is not None
    new_msg_total = max(0, campaign.msg_total - rowcount) if is_partial_delete else 0
    campaign = await crud.campaign.update(
        db=db,
        db_obj=campaign,
        obj_in={
            "msg_total": new_msg_total,
            "msg_sent": campaign.msg_sent if is_partial_delete else 0,
            "msg_delivered": campaign.msg_delivered if is_partial_delete else 0,
            "msg_undelivered": campaign.msg_undelivered if is_partial_delete else 0,
            "msg_failed": campaign.msg_failed if is_partial_delete else 0,
        },
    )
    return campaign


@router.get("/{campaign_id}/report")
async def download_campaign_report(
    *, db: AsyncSession = Depends(deps.get_db), campaign_id: int
):
    campaign = await crud.campaign.get(db=db, id=campaign_id)
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")

    filters = [{"field": "campaign_id", "operator": "eq", "value": campaign_id}]
    orders = [{"field": "id", "dir": "asc"}]
    campaign_dsts = await crud.campaign_dst.get_rows(
        db=db, limit=campaign.msg_total, filters=filters, orders=orders
    )
    if not campaign_dsts:
        raise HTTPException(status_code=404, detail="No campaign messages found")

    clicked_recipients = await crud.link.get_campaign_clicked_recipients(
        db,
        campaign_id=campaign_id,
    )

    output = BytesIO()
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = f"Campaign_{campaign_id}_report"

    headers = [
        "Название рассылки",
        "Номер телефона",
        "Время отправки",
        "Статус",
        "Клики",
        "Сообщение",
    ]
    sheet.append(headers)

    for dst in campaign_dsts:
        text = campaign.msg_template
        for j in range(1, 6):
            field = f"field_{j}"
            if getattr(dst, field):
                text = text.replace("{" + field + "}", getattr(dst, field))
        sheet.append(
            [
                campaign.name,
                dst.dst_addr,
                dst.sent_ts.strftime("%Y-%m-%d %H:%M:%S") if dst.sent_ts else "",
                schemas.CampaignDstStatus.name(dst.status),
                int(dst.dst_addr in clicked_recipients),
                ILLEGAL_CHARACTERS_RE.sub("", (dst.text or text)),
            ]
        )

    table_ref = "A1:{}".format(
        sheet.cell(row=sheet.max_row, column=sheet.max_column).coordinate
    )
    table = Table(displayName="DataTable", ref=table_ref)
    style = TableStyleInfo(
        name="TableStyleMedium9",
        showFirstColumn=False,
        showLastColumn=False,
        showRowStripes=True,
        showColumnStripes=False,
    )
    table.tableStyleInfo = style
    sheet.add_table(table)

    for column in sheet.columns:
        adjusted_width = max(len(str(cell.value)) for cell in column)
        sheet.column_dimensions[column[0].column_letter].width = adjusted_width + 5

    workbook.save(output)
    output.seek(0)

    filename = "{}_report_{}.xlsx".format(
        campaign_id, datetime.utcnow().strftime("%Y%m%d%H%M%S")
    )
    headers = {"Content-Disposition": f"attachment; filename={filename}"}

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )
