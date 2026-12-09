# routers/repair_router.py
from datetime import date
from typing import Annotated, Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Response,
    UploadFile,
)
from sqlalchemy.ext.asyncio import AsyncSession

from database.setup import get_db
from dependencies.auth import get_current_user
from dependencies.permissions import (
    require_archive_note_permission,
    require_write_permission,
)
from models.repair_model import MAX_REPAIR_DOCUMENT_BYTES
from models.user_model import UserModel
from repositories.pdf_documents import content_disposition
from repositories.repair_repository import RepairRepository
from schemas.repair_schemas import (
    PaginatedRepairSchema,
    RepairCancelSchema,
    RepairCloseSchema,
    RepairCreateSchema,
    RepairEstimateSchema,
    RepairFetchItemSchema,
    RepairMachineOptionSchema,
    RepairNoteCreateSchema,
    RepairNoteUpdateSchema,
    RepairReopenSchema,
    RepairSortField,
    RepairSortOrder,
    RepairStatusCode,
    RepairSummarySchema,
    RepairTypeItemSchema,
    RepairUpdateSchema,
)

# Every repair endpoint requires a valid access token. Write endpoints also
# enforce require_write_permission.
router = APIRouter(dependencies=[Depends(get_current_user)])


# =========================================================
# READ
# =========================================================

@router.get("/fetch_repairs", response_model=PaginatedRepairSchema)
async def fetch_repairs(
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(100, ge=1, le=100),
    offset: int = Query(0, ge=0),
    search: Optional[str] = Query(None, max_length=100),
    status: Optional[RepairStatusCode] = Query(None),
    repair_type_id: Optional[int] = Query(None),
    garage_service_id: Optional[int] = Query(None),
    territory_id: Optional[int] = Query(None),
    type_id: Optional[int] = Query(None),
    company_id: Optional[int] = Query(None),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    overdue: Optional[bool] = Query(None),
    due_soon: Optional[bool] = Query(None),
    # ``true`` lists the archived (completed / cancelled) repairs instead of the
    # open ones; the "Arşiv" tab of the Arızalı Ekipman page uses it.
    archived: Optional[bool] = Query(None),
    # Per-column filters used by the table header inputs.
    identification_no: Optional[str] = Query(None, max_length=50),
    plate_no: Optional[str] = Query(None, max_length=50),
    fault_location: Optional[str] = Query(None, max_length=255),
    notes: Optional[str] = Query(None, max_length=255),
    exit_date_from: Optional[date] = Query(None),
    exit_date_to: Optional[date] = Query(None),
    # ``sort_by=remaining`` orders the list by the estimated exit date —
    # gecikenler → az kalanlar → tarihi girilmemişler. Dashboard'un
    # "Arızadan Çıkacak Makineler" kartı ilk `limit` satırı bununla seçer.
    sort_by: Optional[RepairSortField] = Query(None),
    sort_order: Optional[RepairSortOrder] = Query(None),
):
    try:
        return await RepairRepository(db).fetch_paginated(
            limit=limit,
            offset=offset,
            search=search,
            status=status,
            repair_type_id=repair_type_id,
            garage_service_id=garage_service_id,
            territory_id=territory_id,
            type_id=type_id,
            company_id=company_id,
            date_from=date_from,
            date_to=date_to,
            overdue=overdue,
            due_soon=due_soon,
            identification_no=identification_no,
            plate_no=plate_no,
            fault_location=fault_location,
            notes=notes,
            exit_date_from=exit_date_from,
            exit_date_to=exit_date_to,
            sort_by=sort_by,
            sort_order=sort_order,
            archive=bool(archived),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Tamir listesi getirilemedi: {e}")


@router.get("/summary", response_model=RepairSummarySchema)
async def fetch_repair_summary(
    db: Annotated[AsyncSession, Depends(get_db)],
):
    try:
        return await RepairRepository(db).get_summary()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Tamir özeti getirilemedi: {e}")


@router.get("/repair_types", response_model=list[RepairTypeItemSchema])
async def fetch_repair_types(
    db: Annotated[AsyncSession, Depends(get_db)],
):
    try:
        return await RepairRepository(db).get_repair_types()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Tamir tipleri getirilemedi: {e}"
        )


@router.get("/machines", response_model=list[RepairMachineOptionSchema])
async def fetch_repair_machine_options(
    db: Annotated[AsyncSession, Depends(get_db)],
    search: Optional[str] = Query(None, max_length=100),
    limit: int = Query(20, ge=1, le=50),
):
    try:
        return await RepairRepository(db).get_machine_options(
            search=search,
            limit=limit,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Makine listesi getirilemedi: {e}"
        )


@router.get("/estimate/{repair_type_id}", response_model=RepairEstimateSchema)
async def fetch_repair_estimate(
    repair_type_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    try:
        return await RepairRepository(db).get_estimate(repair_type_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Tahmini çıkış tarihi hesaplanamadı: {e}"
        )


@router.get(
    "/history/{machine_id}",
    response_model=list[RepairFetchItemSchema],
)
async def fetch_repair_history(
    machine_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    try:
        return await RepairRepository(db).get_history(machine_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Tamir geçmişi getirilemedi: {e}")


@router.get("/{repair_id}", response_model=RepairFetchItemSchema)
async def fetch_repair_detail(
    repair_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    try:
        return await RepairRepository(db).get_detail(repair_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Tamir kaydı getirilemedi: {e}")


# =========================================================
# WRITE
# =========================================================

@router.post(
    "/quick_open/{machine_id}",
    response_model=RepairFetchItemSchema,
)
async def quick_open_repair(
    machine_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[UserModel, Depends(require_write_permission)],
):
    try:
        return await RepairRepository(db).quick_open_repair(
            machine_id, current_user.id
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Makine tamire alınamadı: {e}"
        )


@router.post("/create", response_model=RepairFetchItemSchema, status_code=201)
async def create_repair(
    data: RepairCreateSchema,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[UserModel, Depends(require_write_permission)],
):
    try:
        return await RepairRepository(db).create_repair(data, current_user.id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Tamir kaydı oluşturulamadı: {e}")


@router.put("/{repair_id}", response_model=RepairFetchItemSchema)
async def update_repair(
    repair_id: int,
    data: RepairUpdateSchema,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[UserModel, Depends(require_write_permission)],
):
    try:
        return await RepairRepository(db).update_repair(
            repair_id, data, current_user.id
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Tamir kaydı güncellenemedi: {e}")


@router.post("/{repair_id}/close", response_model=RepairFetchItemSchema)
async def close_repair(
    repair_id: int,
    data: RepairCloseSchema,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[UserModel, Depends(require_write_permission)],
):
    try:
        return await RepairRepository(db).close_repair(
            repair_id, data, current_user.id
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Tamir tamamlanamadı: {e}")


@router.post("/{repair_id}/cancel", response_model=RepairFetchItemSchema)
async def cancel_repair(
    repair_id: int,
    data: RepairCancelSchema,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[UserModel, Depends(require_write_permission)],
):
    try:
        return await RepairRepository(db).cancel_repair(
            repair_id, data, current_user.id
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Tamir iptal edilemedi: {e}")


@router.post("/{repair_id}/reopen", response_model=RepairFetchItemSchema)
async def reopen_repair(
    repair_id: int,
    data: RepairReopenSchema,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[UserModel, Depends(require_write_permission)],
):
    try:
        return await RepairRepository(db).reopen_repair(
            repair_id, data, current_user.id
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Tamir yeniden açılamadı: {e}")


@router.post("/{repair_id}/notes", response_model=RepairFetchItemSchema)
async def add_repair_note(
    repair_id: int,
    data: RepairNoteCreateSchema,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[UserModel, Depends(require_write_permission)],
):
    try:
        return await RepairRepository(db).add_note(
            repair_id, data, current_user.id
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Not eklenemedi: {e}")


@router.put("/{repair_id}/archive_note", response_model=RepairFetchItemSchema)
async def update_archive_note(
    repair_id: int,
    data: RepairNoteUpdateSchema,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[
        UserModel, Depends(require_archive_note_permission)
    ],
):
    """Arşivde yanlış girilmiş notu düzeltir.

    Yalnızca ``fyildiz@ustay.com`` (Manager / status 2) hesabı yetkilidir;
    aktif tamir kayıtları reddedilir. Boş ``note`` notu temizler.
    """
    try:
        return await RepairRepository(db).update_archive_note(
            repair_id, data, current_user.id
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Arşiv notu güncellenemedi: {e}"
        )


# =========================================================
# PDF DOCUMENTS
# =========================================================

@router.post(
    "/{repair_id}/documents",
    response_model=RepairFetchItemSchema,
    status_code=201,
)
async def upload_repair_document(
    repair_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[UserModel, Depends(require_write_permission)],
    file: Annotated[UploadFile, File(description="PDF evrak")],
):
    """Attach a PDF (work order, invoice, receipt) to a repair record."""

    try:
        try:
            # Read one byte past the limit so oversized files are detected
            # without buffering an unbounded upload in memory.
            data = await file.read(MAX_REPAIR_DOCUMENT_BYTES + 1)
        finally:
            await file.close()

        return await RepairRepository(db).add_document(
            repair_id,
            file_name=file.filename,
            content_type=file.content_type,
            data=data,
            user_id=current_user.id,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Evrak yüklenemedi: {e}")


@router.get("/{repair_id}/documents/{document_id}")
async def fetch_repair_document(
    repair_id: int,
    document_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    download: bool = Query(False),
):
    """Stream a PDF; ``download=true`` forces the browser save dialog."""

    try:
        document = await RepairRepository(db).get_document(
            repair_id, document_id
        )
        return Response(
            content=document.file_data,
            media_type=document.content_type or "application/pdf",
            headers={
                "Content-Disposition": content_disposition(
                    document.file_name, download=download
                ),
                "Cache-Control": "private, no-store",
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Evrak açılamadı: {e}")


@router.delete(
    "/{repair_id}/documents/{document_id}",
    response_model=RepairFetchItemSchema,
)
async def delete_repair_document(
    repair_id: int,
    document_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[UserModel, Depends(require_write_permission)],
):
    try:
        return await RepairRepository(db).delete_document(
            repair_id, document_id
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Evrak silinemedi: {e}")
