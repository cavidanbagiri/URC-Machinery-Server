# routers/document_tracking_router.py
"""API for the Evrak Takip Tablosu (per-machine document dates)."""

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from database.setup import get_db
from dependencies.auth import get_current_user
from dependencies.permissions import require_write_permission
from models.user_model import UserModel
from repositories.document_tracking_repository import (
    DEFAULT_FIELD_MACHINE_LIMIT,
    DEFAULT_SOON_DAYS,
    MAX_FIELD_MACHINE_LIMIT,
    MAX_SOON_DAYS,
    DocumentTrackingRepository,
)
from schemas.document_tracking_schemas import (
    DocumentExpirySummarySchema,
    DocumentTrackingItemSchema,
    DocumentTrackingUpdateSchema,
    PaginatedDocumentTrackingSchema,
)

# Every endpoint requires a valid access token; the update additionally needs
# write permission, exactly like the maintenance and repair modules.
router = APIRouter(dependencies=[Depends(get_current_user)])


@router.get(
    "/fetch_document_tracking",
    response_model=PaginatedDocumentTrackingSchema,
)
async def fetch_document_tracking(
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(100, ge=1, le=100),
    offset: int = Query(0, ge=0),
    search: Optional[str] = Query(None, max_length=100),
    territory_id: Optional[int] = Query(None),
    type_id: Optional[int] = Query(None),
    car_mark_id: Optional[int] = Query(None),
    car_model_id: Optional[int] = Query(None),
):
    try:
        return await DocumentTrackingRepository(db).fetch_paginated(
            limit=limit,
            offset=offset,
            search=search,
            territory_id=territory_id,
            type_id=type_id,
            car_mark_id=car_mark_id,
            car_model_id=car_model_id,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Evrak takip listesi getirilemedi: {e}",
        )


@router.get(
    "/expiring_summary",
    response_model=DocumentExpirySummarySchema,
)
async def fetch_expiring_summary(
    db: Annotated[AsyncSession, Depends(get_db)],
    soon_days: int = Query(
        DEFAULT_SOON_DAYS,
        ge=1,
        le=MAX_SOON_DAYS,
        description="Bu kadar gün içinde dolan tarihler 'yakında' sayılır.",
    ),
    limit_per_field: int = Query(
        DEFAULT_FIELD_MACHINE_LIMIT,
        ge=1,
        le=MAX_FIELD_MACHINE_LIMIT,
        description="Kartın tooltip'i için evrak türü başına makine örneği.",
    ),
):
    """Dashboard "Evrak Süreleri" kartı: tür bazlı süre özeti.

    Zorunlu Trafik Sigortası, Muayene (Тех.осмотр), Kısmi Teknik Muayene (ЧТО),
    Tam Teknik Muayene (ПТО), Metan Gazı Kontrolü ve Kaldırma Ekipmanları
    Sigortası (ОПО) için **süresi geçen** ve **yakında dolacak** makine
    sayılarını döner. Hurda ve tabloda gizlenen COM / IJ / JD makineler sayılmaz.
    """

    try:
        return await DocumentTrackingRepository(db).expiry_summary(
            soon_days=soon_days,
            limit_per_field=limit_per_field,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Evrak süre özeti getirilemedi: {e}",
        )


@router.put("/update/{machine_id}", response_model=DocumentTrackingItemSchema)
async def update_document_tracking(
    machine_id: int,
    data: DocumentTrackingUpdateSchema,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[UserModel, Depends(require_write_permission)],
):
    try:
        return await DocumentTrackingRepository(db).upsert(
            machine_id,
            data,
            current_user.id,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Evrak bilgileri güncellenemedi: {e}",
        )
