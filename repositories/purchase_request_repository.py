# repositories/purchase_request_repository.py
"""Database access for spare-part and service purchase requests."""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.machines_model import AllMachineModel, TerritoryModel
from models.purchase_request_model import (
    MAX_DOCUMENT_BYTES,
    SPARE_PART_STATUSES,
    ServiceRequestModel,
    SparePartRequestDocumentModel,
    SparePartRequestItemModel,
    SparePartRequestModel,
    SparePartRequestTypeModel,
    status_label,
)
from models.user_model import UserModel
from models.warehouse_model import WarehouseMovementModel
from repositories.car_status_lookup import exclude_scrap_machines
from repositories.pdf_documents import validate_document
from schemas.purchase_request_schemas import (
    ServiceRequestCreateSchema,
    SparePartRequestCreateSchema,
    SparePartRequestUpdateSchema,
)

DEFAULT_LIMIT = 100
MAX_LIMIT = 100
MAX_MACHINE_OPTIONS = 50


# =========================================================
# PURE HELPERS (unit tested without a database)
# =========================================================

def clamp_pagination(limit: int, offset: int) -> tuple[int, int]:
    """Keep client supplied paging inside the API limits."""

    limit = DEFAULT_LIMIT if limit < 1 else min(limit, MAX_LIMIT)
    offset = max(offset, 0)
    return limit, offset


def build_search_pattern(search: Optional[str]) -> Optional[str]:
    """``None`` for a blank box so the query stays unfiltered."""

    search = (search or "").strip()
    return f"%{search}%" if search else None


def machine_label(
    identification_no: Optional[str],
    plate_no: Optional[str],
    vin_no: Optional[str],
    machine_id: Optional[int],
) -> str:
    """What the "ID No" column shows; falls back to the database id."""

    return (
        (identification_no or "").strip()
        or (plate_no or "").strip()
        or (vin_no or "").strip()
        or (f"Makine #{machine_id}" if machine_id else "")
    )


def validate_status_filter(status: Optional[str]) -> Optional[str]:
    """Filter values come from a query string, so validate them here."""

    if status is None or not str(status).strip():
        return None
    status = str(status).strip().lower()
    if status not in SPARE_PART_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=(
                "Talep durumu yalnızca "
                + ", ".join(f"'{value}'" for value in SPARE_PART_STATUSES)
                + " olabilir"
            ),
        )
    return status


#: ``sort_by`` values the spare-part list understands. ``request_date`` is the
#: table's own order (newest request date first); ``created_at`` is the moment
#: the record was typed into the system — the dashboard card orders by it.
SPARE_PART_SORT_COLUMNS = {
    "request_date": SparePartRequestModel.request_date,
    "created_at": SparePartRequestModel.created_at,
}


def spare_part_order(
    sort_by: Optional[str] = None, sort_order: Optional[str] = None
):
    """ORDER BY clauses of the spare-part list.

    A blank or unknown ``sort_by`` falls back to the default list order
    (``request_date DESC``), so the purchase-request table is unchanged. The
    ``id`` tie-breaker stays ``DESC`` in both directions: two requests carrying
    the same date / timestamp are listed with the newest id first.
    """

    column = SPARE_PART_SORT_COLUMNS.get((sort_by or "").strip().lower())
    if column is None:
        return (
            SparePartRequestModel.request_date.desc(),
            SparePartRequestModel.id.desc(),
        )

    direction = (sort_order or "").strip().lower()
    order = column.asc() if direction == "asc" else column.desc()
    return (order, SparePartRequestModel.id.desc())


# =========================================================
# REPOSITORY
# =========================================================

class PurchaseRequestRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ---------- SHARED HELPERS ----------

    @staticmethod
    def _creator_name(
        firstname: Optional[str], lastname: Optional[str]
    ) -> Optional[str]:
        name = " ".join(part for part in (firstname, lastname) if part).strip()
        return name or None

    async def _require(self, model, obj_id: int, message: str):
        obj = await self.db.get(model, obj_id)
        if obj is None:
            raise HTTPException(status_code=404, detail=message)
        return obj

    async def _require_machines(self, machine_ids: list[int]) -> None:
        """Every part row that picked a machine must point at an existing one.

        Rows whose machine numbers were typed by hand ("Makine ID No") carry no
        ``machine_id`` at all, so they are simply skipped here.
        """

        machine_ids = [machine_id for machine_id in machine_ids if machine_id]
        if not machine_ids:
            return
        result = await self.db.execute(
            select(AllMachineModel.id).where(AllMachineModel.id.in_(machine_ids))
        )
        found = set(result.scalars().all())
        missing = [
            machine_id for machine_id in machine_ids if machine_id not in found
        ]
        if missing:
            raise HTTPException(
                status_code=404,
                detail="Makine bulunamadı: "
                + ", ".join(str(machine_id) for machine_id in missing),
            )

    # ---------- SPARE PART REQUESTS ----------

    def _spare_select(self):
        return (
            select(
                SparePartRequestModel,
                TerritoryModel.name.label("territory_name"),
                SparePartRequestTypeModel.name.label("request_type_name"),
                UserModel.firstname.label("creator_firstname"),
                UserModel.lastname.label("creator_lastname"),
            )
            .select_from(SparePartRequestModel)
            .join(
                TerritoryModel,
                SparePartRequestModel.territory_id == TerritoryModel.id,
            )
            .join(
                SparePartRequestTypeModel,
                SparePartRequestModel.request_type_id
                == SparePartRequestTypeModel.id,
            )
            .outerjoin(
                UserModel, SparePartRequestModel.created_by_id == UserModel.id
            )
        )

    async def _spare_rows(
        self,
        *,
        search: Optional[str] = None,
        identification_no: Optional[str] = None,
        status: Optional[str] = None,
        territory_id: Optional[int] = None,
        request_type_id: Optional[int] = None,
        date_from=None,
        date_to=None,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
    ):
        query = self._spare_select()

        pattern = build_search_pattern(search)
        if pattern:
            # Machine / garage numbers live on the item rows, so search them
            # through correlated EXISTS sub-queries instead of a JOIN that
            # would duplicate the request rows. The outer join keeps the rows
            # whose machine was typed by hand (``machine_no``).
            machine_match = (
                select(SparePartRequestItemModel.id)
                .outerjoin(
                    AllMachineModel,
                    SparePartRequestItemModel.machine_id == AllMachineModel.id,
                )
                .where(
                    SparePartRequestItemModel.request_id
                    == SparePartRequestModel.id,
                    or_(
                        AllMachineModel.identification_no.ilike(pattern),
                        AllMachineModel.plate_no.ilike(pattern),
                        AllMachineModel.vin_no.ilike(pattern),
                        SparePartRequestItemModel.machine_no.ilike(pattern),
                    ),
                )
                .exists()
            )
            garage_match = (
                select(SparePartRequestItemModel.id)
                .where(
                    SparePartRequestItemModel.request_id
                    == SparePartRequestModel.id,
                    SparePartRequestItemModel.garage_request_no.ilike(pattern),
                )
                .exists()
            )
            query = query.where(
                or_(
                    SparePartRequestModel.title.ilike(pattern),
                    SparePartRequestModel.stf_htf_no.ilike(pattern),
                    machine_match,
                    garage_match,
                )
            )

        machine_pattern = build_search_pattern(identification_no)
        if machine_pattern:
            # Excel-style "ID No" column filter: match the machine numbers of
            # the request's item rows — both the linked machine and the numbers
            # typed by hand — without duplicating the request itself.
            query = query.where(
                select(SparePartRequestItemModel.id)
                .outerjoin(
                    AllMachineModel,
                    SparePartRequestItemModel.machine_id == AllMachineModel.id,
                )
                .where(
                    SparePartRequestItemModel.request_id
                    == SparePartRequestModel.id,
                    or_(
                        AllMachineModel.identification_no.ilike(machine_pattern),
                        AllMachineModel.plate_no.ilike(machine_pattern),
                        AllMachineModel.vin_no.ilike(machine_pattern),
                        SparePartRequestItemModel.machine_no.ilike(
                            machine_pattern
                        ),
                    ),
                )
                .exists()
            )

        if status:
            query = query.where(SparePartRequestModel.status == status)
        if territory_id:
            query = query.where(
                SparePartRequestModel.territory_id == territory_id
            )
        if request_type_id:
            query = query.where(
                SparePartRequestModel.request_type_id == request_type_id
            )
        if date_from:
            query = query.where(SparePartRequestModel.request_date >= date_from)
        if date_to:
            query = query.where(SparePartRequestModel.request_date <= date_to)

        result = await self.db.execute(
            query.order_by(*spare_part_order(sort_by, sort_order))
        )
        return result.all()

    async def _items_for(
        self, request_ids: list[int]
    ) -> dict[int, list[dict[str, Any]]]:
        grouped: dict[int, list[dict[str, Any]]] = {
            request_id: [] for request_id in request_ids
        }
        if not request_ids:
            return grouped

        result = await self.db.execute(
            select(
                SparePartRequestItemModel,
                AllMachineModel.identification_no,
                AllMachineModel.plate_no,
                AllMachineModel.vin_no,
            )
            .outerjoin(
                AllMachineModel,
                SparePartRequestItemModel.machine_id == AllMachineModel.id,
            )
            .where(SparePartRequestItemModel.request_id.in_(request_ids))
            .order_by(SparePartRequestItemModel.id.asc())
        )

        for item, identification_no, plate_no, vin_no in result.all():
            grouped[item.request_id].append(
                {
                    "id": item.id,
                    "machine_id": item.machine_id,
                    "machine_no": item.machine_no,
                    "identification_no": identification_no,
                    "plate_no": plate_no,
                    "vin_no": vin_no,
                    "garage_request_no": item.garage_request_no,
                    "part_number": item.part_number,
                    "description_ru": item.description_ru,
                    "description_tr": item.description_tr,
                    "quantity": float(item.quantity or 0),
                    "arrived_quantity": float(item.arrived_quantity or 0),
                    "unit": item.unit,
                    "supply_date": item.supply_date,
                    "is_arrived": bool(item.is_arrived),
                    "arrived_at": item.arrived_at,
                }
            )
        return grouped

    async def _documents_for(
        self, request_ids: list[int]
    ) -> dict[int, list[dict[str, Any]]]:
        """Document metadata of every request; the PDF bytes stay untouched."""

        grouped: dict[int, list[dict[str, Any]]] = {
            request_id: [] for request_id in request_ids
        }
        if not request_ids:
            return grouped

        result = await self.db.execute(
            select(SparePartRequestDocumentModel)
            .where(SparePartRequestDocumentModel.request_id.in_(request_ids))
            .order_by(SparePartRequestDocumentModel.id.asc())
        )

        for document in result.scalars().all():
            grouped[document.request_id].append(
                {
                    "id": document.id,
                    "file_name": document.file_name,
                    "content_type": document.content_type,
                    "file_size": document.file_size,
                    "created_at": document.created_at,
                }
            )
        return grouped

    def _spare_row_to_item(
        self,
        row,
        items: list[dict[str, Any]],
        documents: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        request: SparePartRequestModel = row[0]

        machine_ids: list[int] = []
        machine_labels: list[str] = []
        for item in items:
            # The numbers typed by hand win: one row may cover several machines
            # ("1042, 1043"), while the linked machine only exists on the rows
            # that were picked from the list.
            label = (item.get("machine_no") or "").strip() or machine_label(
                item["identification_no"],
                item["plate_no"],
                item["vin_no"],
                item["machine_id"],
            )
            if not label or label in machine_labels:
                continue
            machine_labels.append(label)
            if item.get("machine_id") and item["machine_id"] not in machine_ids:
                machine_ids.append(item["machine_id"])

        return {
            "id": request.id,
            "title": request.title,
            "stf_htf_no": request.stf_htf_no,
            "territory_id": request.territory_id,
            "territory_name": row.territory_name,
            "request_type_id": request.request_type_id,
            "request_type_name": row.request_type_name,
            "request_date": request.request_date,
            "status": request.status,
            "status_label": status_label(request.status),
            "machine_ids": machine_ids,
            "machine_labels": machine_labels,
            "item_count": len(items),
            "arrived_count": sum(1 for item in items if item.get("is_arrived")),
            "created_by_id": request.created_by_id,
            "created_by_name": self._creator_name(
                row.creator_firstname, row.creator_lastname
            ),
            "created_at": request.created_at,
            "updated_at": request.updated_at,
            "items": items,
            "documents": documents or [],
        }

    async def _get_spare_request(self, request_id: int) -> dict[str, Any]:
        result = await self.db.execute(
            self._spare_select().where(SparePartRequestModel.id == request_id)
        )
        row = result.first()
        if row is None:
            raise HTTPException(
                status_code=404, detail="Yedek parça talebi bulunamadı"
            )
        items = await self._items_for([request_id])
        documents = await self._documents_for([request_id])
        return self._spare_row_to_item(
            row,
            items.get(request_id, []),
            documents.get(request_id, []),
        )

    async def fetch_spare_part_requests(
        self,
        *,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        search: Optional[str] = None,
        identification_no: Optional[str] = None,
        status: Optional[str] = None,
        territory_id: Optional[int] = None,
        request_type_id: Optional[int] = None,
        date_from=None,
        date_to=None,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
    ) -> dict[str, Any]:
        limit, offset = clamp_pagination(limit, offset)
        rows = await self._spare_rows(
            search=search,
            identification_no=identification_no,
            status=status,
            territory_id=territory_id,
            request_type_id=request_type_id,
            date_from=date_from,
            date_to=date_to,
            sort_by=sort_by,
            sort_order=sort_order,
        )

        page = rows[offset : offset + limit]
        items = await self._items_for([row[0].id for row in page])
        documents = await self._documents_for([row[0].id for row in page])
        return {
            "total": len(rows),
            "limit": limit,
            "offset": offset,
            "items": [
                self._spare_row_to_item(
                    row,
                    items.get(row[0].id, []),
                    documents.get(row[0].id, []),
                )
                for row in page
            ],
        }

    async def list_request_types(self) -> list[dict[str, Any]]:
        result = await self.db.execute(
            select(SparePartRequestTypeModel).order_by(
                SparePartRequestTypeModel.id.asc()
            )
        )
        return [
            {"id": request_type.id, "name": request_type.name}
            for request_type in result.scalars().all()
        ]

    async def get_machine_options(
        self, *, search: Optional[str] = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        limit = max(1, min(limit, MAX_MACHINE_OPTIONS))

        query = select(AllMachineModel)
        pattern = build_search_pattern(search)
        if pattern:
            query = query.where(
                or_(
                    AllMachineModel.identification_no.ilike(pattern),
                    AllMachineModel.plate_no.ilike(pattern),
                    AllMachineModel.vin_no.ilike(pattern),
                )
            )

        # Scrapped machines can not receive new purchase requests.
        query = query.where(exclude_scrap_machines())

        result = await self.db.execute(
            query.order_by(AllMachineModel.identification_no.asc()).limit(limit)
        )
        return [
            {
                "id": machine.id,
                "identification_no": machine.identification_no,
                "plate_no": machine.plate_no,
                "vin_no": machine.vin_no,
            }
            for machine in result.scalars().all()
        ]

    # ---------- SPARE PART WRITE ----------

    async def create_spare_part_request(
        self, data: SparePartRequestCreateSchema, user_id: Optional[int]
    ) -> dict[str, Any]:
        await self._require(
            TerritoryModel, data.territory_id, "Şantiye bulunamadı"
        )
        await self._require(
            SparePartRequestTypeModel,
            data.request_type_id,
            "Talep türü bulunamadı",
        )

        machine_ids = sorted(
            {item.machine_id for item in data.items if item.machine_id}
        )
        await self._require_machines(machine_ids)

        request = SparePartRequestModel(
            title=data.title,
            stf_htf_no=data.stf_htf_no,
            territory_id=data.territory_id,
            request_type_id=data.request_type_id,
            request_date=data.request_date,
            status=data.status,
            created_by_id=user_id,
            items=[
                SparePartRequestItemModel(
                    machine_id=item.machine_id,
                    machine_no=item.machine_no,
                    garage_request_no=item.garage_request_no,
                    part_number=item.part_number,
                    description_ru=item.description_ru,
                    description_tr=item.description_tr,
                    quantity=item.quantity,
                    unit=item.unit,
                    supply_date=item.supply_date,
                )
                for item in data.items
            ],
        )
        self.db.add(request)
        try:
            await self.db.flush()
            request_id = request.id
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise HTTPException(
                status_code=409, detail="Yedek parça talebi kaydedilemedi"
            ) from exc
        except Exception:
            await self.db.rollback()
            raise
        return await self._get_spare_request(request_id)

    async def update_spare_status(
        self, request_id: int, status: str
    ) -> dict[str, Any]:
        request = await self.db.get(SparePartRequestModel, request_id)
        if request is None:
            raise HTTPException(
                status_code=404, detail="Yedek parça talebi bulunamadı"
            )
        request.status = status
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return await self._get_spare_request(request_id)

    async def update_spare_part_request(
        self, request_id: int, data: SparePartRequestUpdateSchema
    ) -> dict[str, Any]:
        """Rewrite the header and reconcile the part rows.

        Rows that carry an ``id`` are updated in place, so their "geldi" flag
        survives the edit. Rows without an id are appended and rows that are no
        longer in the payload are deleted — unless the warehouse already took
        them into stock, because then the ledger must stay traceable.
        """

        request = await self._require(
            SparePartRequestModel, request_id, "Yedek parça talebi bulunamadı"
        )
        await self._require(
            TerritoryModel, data.territory_id, "Şantiye bulunamadı"
        )
        await self._require(
            SparePartRequestTypeModel,
            data.request_type_id,
            "Talep türü bulunamadı",
        )
        await self._require_machines(
            sorted({item.machine_id for item in data.items if item.machine_id})
        )

        result = await self.db.execute(
            select(SparePartRequestItemModel).where(
                SparePartRequestItemModel.request_id == request_id
            )
        )
        existing = {item.id: item for item in result.scalars().all()}

        unknown = [
            row_id
            for row_id in (item.id for item in data.items)
            if row_id is not None and row_id not in existing
        ]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail="Talep kalemi bu talebe ait değil: "
                + ", ".join(str(row_id) for row_id in unknown),
            )

        request.title = data.title
        request.stf_htf_no = data.stf_htf_no
        request.territory_id = data.territory_id
        request.request_type_id = data.request_type_id
        request.request_date = data.request_date
        request.status = data.status

        kept: set[int] = set()
        for row in data.items:
            item = existing.get(row.id) if row.id else None
            if item is None:
                item = SparePartRequestItemModel(request_id=request_id)
                self.db.add(item)
            else:
                kept.add(item.id)

            item.machine_id = row.machine_id
            item.machine_no = row.machine_no
            item.garage_request_no = row.garage_request_no
            item.part_number = row.part_number
            item.description_ru = row.description_ru
            item.description_tr = row.description_tr
            item.quantity = row.quantity
            # Sipariş miktarı küçüldüyse gelen adet yeni miktara çekilir;
            # "Geldi" bayrağı her düzenlemede yeniden hesaplanır.
            self._sync_item_arrival(item)
            item.unit = row.unit
            item.supply_date = row.supply_date

        removed = [
            item for item_id, item in existing.items() if item_id not in kept
        ]
        if removed:
            await self._ensure_not_received([item.id for item in removed])
            for item in removed:
                await self.db.delete(item)

        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise HTTPException(
                status_code=409, detail="Yedek parça talebi güncellenemedi"
            ) from exc
        except Exception:
            await self.db.rollback()
            raise
        return await self._get_spare_request(request_id)

    async def _ensure_not_received(self, item_ids: list[int]) -> None:
        """Refuse deleting rows the warehouse already booked in."""

        if not item_ids:
            return
        result = await self.db.execute(
            select(WarehouseMovementModel.source_request_item_id).where(
                WarehouseMovementModel.source_request_item_id.in_(item_ids)
            )
        )
        received = [str(value) for value in result.scalars().all() if value]
        if received:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Depoya alınmış kalemler silinemez: "
                    + ", ".join(received)
                ),
            )

    @staticmethod
    def _sync_item_arrival(item: SparePartRequestItemModel) -> None:
        """Gelen adedi sipariş miktarına sığdır ve ``is_arrived``'ı türet.

        Sipariş miktarı sonradan düşürüldüğünde gelen adet yeni miktara
        çekilir; ``is_arrived`` yalnızca siparişin tamamı geldiğinde TRUE olur
        (depo "Gelen Talepler" listesi bu bayrağa bakar). Hiç parça gelmediyse
        ``arrived_at`` silinir.
        """

        ordered = Decimal(item.quantity or 0)
        arrived = Decimal(item.arrived_quantity or 0)
        if arrived < 0:
            arrived = Decimal(0)
        if ordered > 0 and arrived > ordered:
            arrived = ordered

        item.arrived_quantity = arrived
        item.is_arrived = ordered > 0 and arrived >= ordered
        if arrived <= 0:
            item.arrived_at = None

    async def set_item_arrival(
        self,
        request_id: int,
        item_id: int,
        is_arrived: Optional[bool] = None,
        arrived_quantity: Optional[Decimal] = None,
    ) -> dict[str, Any]:
        """Kaydın kaç adedinin geldiğini yaz; bütün talep geri döner.

        ``arrived_quantity`` sipariş miktarına kırpılır ve ``is_arrived``
        buradan türetilir: ``0`` Gelmedi, siparişin tamamı Geldi, aradaki değer
        Kısmi Geldi. Eski istemciler sadece ``is_arrived`` gönderir (TRUE = tüm
        miktar, FALSE = sıfır). Liste yanıttan tazelendiği için satır özeti
        (``arrived_count``) ve alt tablo aynı anda güncellenir.
        """

        result = await self.db.execute(
            select(SparePartRequestItemModel).where(
                SparePartRequestItemModel.id == item_id,
                SparePartRequestItemModel.request_id == request_id,
            )
        )
        item = result.scalar_one_or_none()
        if item is None:
            raise HTTPException(status_code=404, detail="Talep kalemi bulunamadı")

        ordered = Decimal(item.quantity or 0)
        if arrived_quantity is not None:
            target = Decimal(arrived_quantity)
        else:
            target = ordered if is_arrived else Decimal(0)

        if target < 0:
            target = Decimal(0)
        if ordered > 0 and target > ordered:
            target = ordered

        item.arrived_quantity = target
        if target > 0:
            item.arrived_at = datetime.now(timezone.utc)
        self._sync_item_arrival(item)
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return await self._get_spare_request(request_id)

    async def delete_spare_part_request(self, request_id: int) -> None:
        request = await self.db.get(SparePartRequestModel, request_id)
        if request is None:
            raise HTTPException(
                status_code=404, detail="Yedek parça talebi bulunamadı"
            )
        await self.db.delete(request)
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise

    # ---------- SPARE PART DOCUMENTS ----------

    async def add_document(
        self,
        request_id: int,
        *,
        file_name: Optional[str],
        content_type: Optional[str],
        data: bytes,
        user_id: Optional[int],
    ) -> dict[str, Any]:
        """Attach a PDF to a request; the request row is returned with it."""

        request = await self.db.get(SparePartRequestModel, request_id)
        if request is None:
            raise HTTPException(
                status_code=404, detail="Yedek parça talebi bulunamadı"
            )

        try:
            info = validate_document(
                file_name,
                content_type,
                data,
                max_bytes=MAX_DOCUMENT_BYTES,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        document = SparePartRequestDocumentModel(
            request_id=request.id,
            file_name=info["file_name"],
            content_type=info["content_type"],
            file_size=info["file_size"],
            file_data=data,
            uploaded_by_id=user_id,
        )
        self.db.add(document)
        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise HTTPException(
                status_code=409, detail="Evrak kaydedilemedi"
            ) from exc
        except Exception:
            await self.db.rollback()
            raise
        return await self._get_spare_request(request.id)

    async def get_document(
        self, request_id: int, document_id: int
    ) -> SparePartRequestDocumentModel:
        document = await self.db.get(SparePartRequestDocumentModel, document_id)
        if document is None or document.request_id != request_id:
            raise HTTPException(status_code=404, detail="Evrak bulunamadı")
        return document

    async def delete_document(
        self, request_id: int, document_id: int
    ) -> dict[str, Any]:
        document = await self.get_document(request_id, document_id)
        await self.db.delete(document)
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return await self._get_spare_request(request_id)

    # ---------- SERVICE REQUESTS ----------

    def _service_select(self):
        return (
            select(
                ServiceRequestModel,
                AllMachineModel.identification_no.label("identification_no"),
                AllMachineModel.plate_no.label("plate_no"),
                AllMachineModel.vin_no.label("vin_no"),
                UserModel.firstname.label("creator_firstname"),
                UserModel.lastname.label("creator_lastname"),
            )
            .select_from(ServiceRequestModel)
            .join(
                AllMachineModel, ServiceRequestModel.machine_id == AllMachineModel.id
            )
            .outerjoin(UserModel, ServiceRequestModel.created_by_id == UserModel.id)
        )

    async def _service_rows(
        self,
        *,
        search: Optional[str] = None,
        identification_no: Optional[str] = None,
        company_name: Optional[str] = None,
        service_description: Optional[str] = None,
        date_from=None,
        date_to=None,
    ):
        query = self._service_select()

        pattern = build_search_pattern(search)
        if pattern:
            query = query.where(
                or_(
                    ServiceRequestModel.title.ilike(pattern),
                    ServiceRequestModel.service_form_no.ilike(pattern),
                    ServiceRequestModel.company_name.ilike(pattern),
                    ServiceRequestModel.service_description.ilike(pattern),
                    AllMachineModel.identification_no.ilike(pattern),
                    AllMachineModel.plate_no.ilike(pattern),
                    AllMachineModel.vin_no.ilike(pattern),
                )
            )

        if date_from:
            query = query.where(ServiceRequestModel.request_date >= date_from)
        if date_to:
            query = query.where(ServiceRequestModel.request_date <= date_to)

        # Excel-style column filters — each one narrows a single table column.
        machine_pattern = build_search_pattern(identification_no)
        if machine_pattern:
            query = query.where(
                or_(
                    AllMachineModel.identification_no.ilike(machine_pattern),
                    AllMachineModel.plate_no.ilike(machine_pattern),
                    AllMachineModel.vin_no.ilike(machine_pattern),
                )
            )
        company_pattern = build_search_pattern(company_name)
        if company_pattern:
            query = query.where(
                ServiceRequestModel.company_name.ilike(company_pattern)
            )
        description_pattern = build_search_pattern(service_description)
        if description_pattern:
            query = query.where(
                ServiceRequestModel.service_description.ilike(description_pattern)
            )

        result = await self.db.execute(
            query.order_by(
                ServiceRequestModel.request_date.desc(),
                ServiceRequestModel.id.desc(),
            )
        )
        return result.all()

    def _service_row_to_item(self, row) -> dict[str, Any]:
        request: ServiceRequestModel = row[0]
        return {
            "id": request.id,
            "title": request.title,
            "service_form_no": request.service_form_no,
            "machine_id": request.machine_id,
            "identification_no": row.identification_no,
            "plate_no": row.plate_no,
            "vin_no": row.vin_no,
            "company_name": request.company_name,
            "service_description": request.service_description,
            "request_date": request.request_date,
            "created_by_id": request.created_by_id,
            "created_by_name": self._creator_name(
                row.creator_firstname, row.creator_lastname
            ),
            "created_at": request.created_at,
            "updated_at": request.updated_at,
        }

    async def _get_service_request(self, request_id: int) -> dict[str, Any]:
        result = await self.db.execute(
            self._service_select().where(ServiceRequestModel.id == request_id)
        )
        row = result.first()
        if row is None:
            raise HTTPException(
                status_code=404, detail="Servis/hizmet talebi bulunamadı"
            )
        return self._service_row_to_item(row)

    async def fetch_service_requests(
        self,
        *,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        search: Optional[str] = None,
        identification_no: Optional[str] = None,
        company_name: Optional[str] = None,
        service_description: Optional[str] = None,
        date_from=None,
        date_to=None,
    ) -> dict[str, Any]:
        limit, offset = clamp_pagination(limit, offset)
        rows = await self._service_rows(
            search=search,
            identification_no=identification_no,
            company_name=company_name,
            service_description=service_description,
            date_from=date_from,
            date_to=date_to,
        )
        return {
            "total": len(rows),
            "limit": limit,
            "offset": offset,
            "items": [
                self._service_row_to_item(row)
                for row in rows[offset : offset + limit]
            ],
        }

    async def create_service_request(
        self, data: ServiceRequestCreateSchema, user_id: Optional[int]
    ) -> dict[str, Any]:
        await self._require(AllMachineModel, data.machine_id, "Makine bulunamadı")

        request = ServiceRequestModel(
            title=data.title,
            service_form_no=data.service_form_no,
            machine_id=data.machine_id,
            company_name=data.company_name,
            service_description=data.service_description,
            request_date=data.request_date,
            created_by_id=user_id,
        )
        self.db.add(request)
        try:
            await self.db.flush()
            request_id = request.id
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise HTTPException(
                status_code=409, detail="Servis/hizmet talebi kaydedilemedi"
            ) from exc
        except Exception:
            await self.db.rollback()
            raise
        return await self._get_service_request(request_id)

    async def delete_service_request(self, request_id: int) -> None:
        request = await self.db.get(ServiceRequestModel, request_id)
        if request is None:
            raise HTTPException(
                status_code=404, detail="Servis/hizmet talebi bulunamadı"
            )
        await self.db.delete(request)
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise


__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "MAX_MACHINE_OPTIONS",
    "PurchaseRequestRepository",
    "build_search_pattern",
    "clamp_pagination",
    "machine_label",
    "validate_status_filter",
]
