# repositories/document_tracking_repository.py
"""Data access for the Evrak Takip Tablosu."""

import re
from datetime import date, timedelta
from typing import Any, Iterable, Optional

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.document_tracking_model import (
    DOCUMENT_DATE_FIELDS,
    MachineDocumentTrackingModel,
)
from models.machines_model import (
    AllMachineModel,
    CarMarkModel,
    CarModelModel,
    TerritoryModel,
    TypeTransportModel,
)
from models.user_model import UserModel
from repositories.car_status_lookup import exclude_scrap_machines
from schemas.document_tracking_schemas import DocumentTrackingUpdateSchema

DEFAULT_LIMIT = 100
MAX_LIMIT = 100

#: Dashboard'un **Evrak Süreleri** kartında izlenen tarih alanları — karttaki
#: sırayla: Zorunlu Trafik Sigortası, Muayene (Тех.осмотр), Kısmi Teknik Muayene
#: (ЧТО), Tam Teknik Muayene (ПТО), Metan Gazı Kontrolü, Kaldırma Ekipmanları
#: Sigortası (ОПО). Kasko, Yolcu Taşıma Lisansı ve Lizing bu kartta izlenmez.
EXPIRING_DOCUMENT_FIELDS = (
    "compulsory_traffic_insurance_date",
    "inspection_end_date",
    "partial_technical_inspection_date",
    "full_technical_inspection_date",
    "equipment_control_date",
    "hazardous_production_facility_date",
)

#: "Az kalan" tanımı: bugünden itibaren bu kadar gün içinde dolan tarih.
#: Evrak Takip tablosundaki amber renk kuralıyla aynıdır (30 gün).
DEFAULT_SOON_DAYS = 30
MAX_SOON_DAYS = 365

#: Bir evrak türü için kartın tooltip'ine konan makine örneği sayısı.
DEFAULT_FIELD_MACHINE_LIMIT = 5
MAX_FIELD_MACHINE_LIMIT = 20

# COM / IJ / JD önekli (motor saatli) makineler Evrak Takip tablosunda
# gizlenir (frontend `utils/documentTracking.js` →
# `HIDDEN_IDENTIFICATION_PREFIXES`). Kart, tablodaki satır sayısıyla uyuşsun
# diye aynı kümeyi sayar. Önekten sonra harf gelmemesi şartı: "COM-12" /
# "IJ 7" / "JD8" elenir, "COMBI-1" / "IJX-2" elenmez.
_HIDDEN_IDENTIFICATION_PATTERN = re.compile(r"^(COM|IJ|JD)(?![A-Z])")


def is_hidden_identification_no(value: Optional[str]) -> bool:
    """Evrak takip görünümünde gizlenen (COM / IJ / JD) makine mi?"""

    if value is None:
        return False
    return bool(_HIDDEN_IDENTIFICATION_PATTERN.match(str(value).strip().upper()))


def build_expiry_item(
    field: str,
    rows: Iterable[Any],
    *,
    today: date,
    limit: int,
) -> dict[str, Any]:
    """Bir tarih alanı için süresi geçen / yakında dolacak sayıları üretir.

    ``rows`` alanın tarihi bugünden itibaren ``soon_days`` içinde dolan (veya
    zaten geçmiş) makinelerdir; sorgu tarihe göre **artan** sıralı gelir, bu
    yüzden ilk ``limit`` satır en acil olanlardır. ``days_left`` negatifse
    tarih geçmiştir.
    """

    usable = [
        row
        for row in rows
        if not is_hidden_identification_no(row.identification_no)
    ]
    expired = sum(1 for row in usable if row.due_date < today)

    machines = [
        {
            "machine_id": row.id,
            "identification_no": row.identification_no,
            "plate_no": row.plate_no,
            "territory_name": row.territory_name,
            "due_date": row.due_date,
            "days_left": (row.due_date - today).days,
        }
        for row in usable[:limit]
    ]

    return {
        "field": field,
        "expired": expired,
        "soon": len(usable) - expired,
        "machines": machines,
    }



class DocumentTrackingRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _base_select(self):
        return (
            select(
                AllMachineModel,
                MachineDocumentTrackingModel,
                TerritoryModel.name.label("territory_name"),
                TypeTransportModel.name.label("type_name"),
                CarMarkModel.name.label("car_mark_name"),
                CarModelModel.name.label("car_model_name"),
                UserModel.firstname.label("updater_firstname"),
                UserModel.lastname.label("updater_lastname"),
            )
            .select_from(AllMachineModel)
            .outerjoin(
                MachineDocumentTrackingModel,
                MachineDocumentTrackingModel.machine_id == AllMachineModel.id,
            )
            .outerjoin(
                TerritoryModel,
                AllMachineModel.territory_id == TerritoryModel.id,
            )
            .outerjoin(
                TypeTransportModel,
                AllMachineModel.type_id == TypeTransportModel.id,
            )
            .outerjoin(
                CarMarkModel,
                AllMachineModel.car_mark_id == CarMarkModel.id,
            )
            .outerjoin(
                CarModelModel,
                AllMachineModel.car_model_id == CarModelModel.id,
            )
            .outerjoin(
                UserModel,
                MachineDocumentTrackingModel.updated_by_id == UserModel.id,
            )
        )

    def _row_to_item(self, row) -> dict[str, Any]:
        machine: AllMachineModel = row[0]
        tracking: Optional[MachineDocumentTrackingModel] = row[1]
        updater_name = " ".join(
            part for part in (row.updater_firstname, row.updater_lastname) if part
        ).strip()

        item: dict[str, Any] = {
            "machine_id": machine.id,
            "identification_no": machine.identification_no,
            "plate_no": machine.plate_no,
            "territory_id": machine.territory_id,
            "type_id": machine.type_id,
            "car_mark_id": machine.car_mark_id,
            "car_model_id": machine.car_model_id,
            "territory_name": row.territory_name,
            "type_name": row.type_name,
            "car_mark_name": row.car_mark_name,
            "car_model_name": row.car_model_name,
            "updated_by_id": tracking.updated_by_id if tracking else None,
            "updated_by_name": updater_name or None,
            "updated_at": tracking.updated_at if tracking else None,
        }
        for field in DOCUMENT_DATE_FIELDS:
            item[field] = getattr(tracking, field, None) if tracking else None
        return item

    def _filters(
        self,
        *,
        search: Optional[str] = None,
        territory_id: Optional[int] = None,
        type_id: Optional[int] = None,
        car_mark_id: Optional[int] = None,
        car_model_id: Optional[int] = None,
    ) -> list:
        filters = [exclude_scrap_machines()]

        if search:
            pattern = f"%{search.strip()}%"
            filters.append(
                or_(
                    AllMachineModel.identification_no.ilike(pattern),
                    AllMachineModel.plate_no.ilike(pattern),
                    AllMachineModel.vin_no.ilike(pattern),
                    TerritoryModel.name.ilike(pattern),
                    TypeTransportModel.name.ilike(pattern),
                    CarMarkModel.name.ilike(pattern),
                    CarModelModel.name.ilike(pattern),
                )
            )
        if territory_id is not None:
            filters.append(AllMachineModel.territory_id == territory_id)
        if type_id is not None:
            filters.append(AllMachineModel.type_id == type_id)
        if car_mark_id is not None:
            filters.append(AllMachineModel.car_mark_id == car_mark_id)
        if car_model_id is not None:
            filters.append(AllMachineModel.car_model_id == car_model_id)

        return filters

    def _count_select(self, filters: list):
        # The search filters may reference lookup tables, so the count query
        # joins exactly the same tables as the list query. The tracking row is
        # irrelevant for the number of machines.
        return (
            select(func.count(AllMachineModel.id))
            .select_from(AllMachineModel)
            .outerjoin(
                TerritoryModel,
                AllMachineModel.territory_id == TerritoryModel.id,
            )
            .outerjoin(
                TypeTransportModel,
                AllMachineModel.type_id == TypeTransportModel.id,
            )
            .outerjoin(
                CarMarkModel,
                AllMachineModel.car_mark_id == CarMarkModel.id,
            )
            .outerjoin(
                CarModelModel,
                AllMachineModel.car_model_id == CarModelModel.id,
            )
            .where(*filters)
        )

    async def fetch_paginated(
        self,
        *,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        search: Optional[str] = None,
        territory_id: Optional[int] = None,
        type_id: Optional[int] = None,
        car_mark_id: Optional[int] = None,
        car_model_id: Optional[int] = None,
    ) -> dict[str, Any]:
        if limit < 1:
            limit = DEFAULT_LIMIT
        if limit > MAX_LIMIT:
            limit = MAX_LIMIT
        if offset < 0:
            offset = 0

        filters = self._filters(
            search=search,
            territory_id=territory_id,
            type_id=type_id,
            car_mark_id=car_mark_id,
            car_model_id=car_model_id,
        )

        total = await self.db.scalar(self._count_select(filters)) or 0

        result = await self.db.execute(
            self._base_select()
            .where(*filters)
            .order_by(
                AllMachineModel.identification_no.asc().nulls_last(),
                AllMachineModel.id.asc(),
            )
            .offset(offset)
            .limit(limit)
        )

        return {
            "total": int(total),
            "limit": limit,
            "offset": offset,
            "items": [self._row_to_item(row) for row in result.all()],
        }

    async def expiry_summary(
        self,
        *,
        soon_days: int = DEFAULT_SOON_DAYS,
        limit_per_field: int = DEFAULT_FIELD_MACHINE_LIMIT,
        today: Optional[date] = None,
    ) -> dict[str, Any]:
        """Süresi geçen / yakında dolacak evrakların tür bazlı özeti.

        Dashboard'un **Evrak Süreleri** kartını besler. Her alan için tarihi
        bugünden önce (**expired**) ve önümüzdeki ``soon_days`` gün içinde
        (**soon**) dolan makine sayıları döner; ayrıca en acil
        ``limit_per_field`` makine örneği verilir (kartın tooltip'i için).

        Tarihi girilmemiş makineler sayılmaz (``IS NOT NULL``), hurda makineler
        ve tabloda gizlenen COM / IJ / JD önekli makineler elenir; böylece
        kartın sayıları Evrak Takip tablosundaki satırlarla uyuşur.
        """

        if soon_days < 1:
            soon_days = DEFAULT_SOON_DAYS
        if soon_days > MAX_SOON_DAYS:
            soon_days = MAX_SOON_DAYS
        if limit_per_field < 1:
            limit_per_field = DEFAULT_FIELD_MACHINE_LIMIT
        if limit_per_field > MAX_FIELD_MACHINE_LIMIT:
            limit_per_field = MAX_FIELD_MACHINE_LIMIT

        today = today or date.today()
        deadline = today + timedelta(days=soon_days)

        items: list[dict[str, Any]] = []
        for field in EXPIRING_DOCUMENT_FIELDS:
            column = getattr(MachineDocumentTrackingModel, field)
            result = await self.db.execute(
                select(
                    AllMachineModel.id,
                    AllMachineModel.identification_no,
                    AllMachineModel.plate_no,
                    TerritoryModel.name.label("territory_name"),
                    column.label("due_date"),
                )
                .select_from(AllMachineModel)
                .join(
                    MachineDocumentTrackingModel,
                    MachineDocumentTrackingModel.machine_id == AllMachineModel.id,
                )
                .outerjoin(
                    TerritoryModel,
                    AllMachineModel.territory_id == TerritoryModel.id,
                )
                .where(
                    column.is_not(None),
                    column <= deadline,
                    exclude_scrap_machines(),
                )
                .order_by(column.asc(), AllMachineModel.id.asc())
            )

            # Tarihi hiç girilmemiş bir tür, "süresi geçen yok" gibi yeşil
            # görünmesin: kart `tracked == 0` ise "Tarih girilmedi" yazar.
            tracked = int(
                (
                    await self.db.scalar(
                        select(func.count(AllMachineModel.id))
                        .select_from(AllMachineModel)
                        .join(
                            MachineDocumentTrackingModel,
                            MachineDocumentTrackingModel.machine_id
                            == AllMachineModel.id,
                        )
                        .where(
                            column.is_not(None),
                            exclude_scrap_machines(),
                        )
                    )
                )
                or 0
            )

            item = build_expiry_item(
                field,
                result.all(),
                today=today,
                limit=limit_per_field,
            )
            item["tracked"] = tracked
            items.append(item)

        return {
            "today": today,
            "soon_days": soon_days,
            "total_expired": sum(item["expired"] for item in items),
            "total_soon": sum(item["soon"] for item in items),
            "items": items,
        }

    async def upsert(
        self,
        machine_id: int,
        data: DocumentTrackingUpdateSchema,
        user_id: Optional[int],
    ) -> dict[str, Any]:
        """Create or replace the tracking row of one machine.

        The payload is a full row update, so a ``None`` date clears the stored
        value. The machine must exist; the table itself only lists non-scrapped
        machines.
        """

        machine = await self.db.get(AllMachineModel, machine_id)
        if machine is None:
            raise HTTPException(status_code=404, detail="Makine bulunamadı")

        result = await self.db.execute(
            select(MachineDocumentTrackingModel).where(
                MachineDocumentTrackingModel.machine_id == machine_id
            )
        )
        tracking = result.scalar_one_or_none()

        if tracking is None:
            tracking = MachineDocumentTrackingModel(machine_id=machine_id)
            self.db.add(tracking)

        for field in DOCUMENT_DATE_FIELDS:
            setattr(tracking, field, getattr(data, field))
        tracking.updated_by_id = user_id

        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise HTTPException(
                status_code=409,
                detail=(
                    "Evrak kaydı aynı anda güncellendi; sayfayı yenileyip "
                    "tekrar deneyin"
                ),
            ) from exc

        row = (
            await self.db.execute(
                self._base_select().where(AllMachineModel.id == machine_id)
            )
        ).first()
        if row is None:
            raise HTTPException(status_code=404, detail="Makine bulunamadı")

        return self._row_to_item(row)
