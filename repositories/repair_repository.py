# repositories/repair_repository.py
"""Data access and business rules for machine repair (tamir) records."""

from datetime import date, timedelta
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.garage_service_model import GarageServiceModel
from models.machines_model import (
    AllMachineModel,
    CarMarkModel,
    CarModelModel,
    CarStatusModel,
    CompanyModel,
    TerritoryModel,
    TypeTransportModel,
)
from models.repair_model import (
    MAX_REPAIR_DOCUMENT_BYTES,
    RepairDocumentModel,
    RepairLogModel,
    RepairRecordModel,
    RepairTypeModel,
)
from models.user_model import UserModel
from repositories.car_status_lookup import (
    exclude_scrap_machines,
    resolve_repair_status,
)
from repositories.meter_log_lookup import latest_meter_log_subquery
from repositories.pdf_documents import validate_document
from schemas.repair_schemas import (
    RepairCancelSchema,
    RepairCloseSchema,
    RepairCreateSchema,
    RepairNoteCreateSchema,
    RepairNoteUpdateSchema,
    RepairReopenSchema,
    RepairUpdateSchema,
)


# =========================================================
# STATUS DEFINITIONS
# =========================================================

REPAIR_STATUS_DEFINITIONS: dict[str, dict[str, str]] = {
    "tamirde": {"code": "tamirde", "name": "Tamirde", "color": "blue"},
    "tamamlandi": {"code": "tamamlandi", "name": "Tamamlandı", "color": "green"},
    "iptal": {"code": "iptal", "name": "İptal edildi", "color": "slate"},
}

REPAIR_STATUS_ORDER = ["tamirde", "tamamlandi", "iptal"]

# The "Arızalı Ekipman" page only lists equipment that is still waiting for or
# under repair. Completed/cancelled records stay in the database (machine
# history today, a dedicated log view later) but are never listed.
ACTIVE_REPAIR_STATUS = "tamirde"

# Quick open (from the machine status modal) creates an open repair without
# asking the user for any values. The details are filled in on the Repair page.
QUICK_OPEN_REPAIR_TYPE_NAME = "Diğer"

# Repair records without a garage service are grouped under this name in the
# summary card.
UNASSIGNED_GARAGE_SERVICE_NAME = "Belirtilmemiş"


def repair_status(code: str) -> dict[str, str]:
    return dict(REPAIR_STATUS_DEFINITIONS[code])


def compute_repair_timing(
    status: str,
    entry_date: date,
    estimated_exit_date: Optional[date] = None,
    exit_date: Optional[date] = None,
    today: Optional[date] = None,
) -> dict[str, Any]:
    """Return duration/remaining values used by the list and detail views."""

    current_day = today or date.today()
    duration_days = None
    if exit_date is not None:
        duration_days = max((exit_date - entry_date).days, 0)
    elif status == "tamirde":
        duration_days = max((current_day - entry_date).days, 0)

    days_remaining = None
    is_overdue = False
    if status == "tamirde" and estimated_exit_date is not None:
        days_remaining = (estimated_exit_date - current_day).days
        is_overdue = days_remaining < 0

    return {
        "duration_days": duration_days,
        "days_remaining": days_remaining,
        "is_overdue": is_overdue,
    }


# Eski kayıtlarda `entry_date` yer tutucu olabiliyor (``0001-01-01``); bu tür
# satırlarda hesaplanan `duration_days` yüz binlerce güne çıkar. Eşit kalan
# sürelerde sıralamayı bozmasın diye makul olmayan değerler sıfır sayılır.
MAX_PLAUSIBLE_REPAIR_DURATION_DAYS = 365 * 30


def _plausible_duration(item: dict[str, Any]) -> int:
    days = item.get("duration_days") or 0
    if days < 0 or days > MAX_PLAUSIBLE_REPAIR_DURATION_DAYS:
        return 0
    return days


def _remaining_tie_breaker(item: dict[str, Any]) -> tuple[int, int]:
    """Same deadline → the machine that has been waiting longest goes first."""

    return (-_plausible_duration(item), item.get("id") or 0)


def sort_repair_items(
    items: list[dict[str, Any]],
    *,
    sort_by: Optional[str] = None,
    sort_order: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Sort repair rows in place and return the same list.

    The default keeps the SQL order (active repairs first, newest entry date on
    top). ``sort_by="remaining"`` orders the rows by ``days_remaining`` instead:
    negative values (overdue) come first, then the deadlines closest to today,
    so the card shows "en önce gecikenler, sonra az kalanlar". Rows without an
    estimated exit date (``days_remaining is None``) are not computable, so they
    always stay at the end — in both directions — ordered by the time they have
    already spent in repair.
    """

    if sort_by != "remaining":
        return items

    dated = [item for item in items if item.get("days_remaining") is not None]
    undated = [item for item in items if item.get("days_remaining") is None]

    # Python's sort is stable: the first pass orders the ties, the second pass
    # orders by the remaining value without disturbing the tie-breakers.
    dated.sort(key=_remaining_tie_breaker)
    dated.sort(
        key=lambda item: item["days_remaining"], reverse=sort_order == "desc"
    )
    undated.sort(key=_remaining_tie_breaker)

    items[:] = [*dated, *undated]
    return items


def format_date_tr(value: Optional[date]) -> str:
    return value.strftime("%d.%m.%Y") if value else "—"


def build_created_message(
    repair_type_name: str,
    fault_location: Optional[str],
    garage_service_name: Optional[str] = None,
) -> str:
    message = f"Tamir kaydı oluşturuldu. Tip: {repair_type_name}."
    if garage_service_name:
        message += f" Garaj servisi: {garage_service_name}."
    if fault_location:
        message += f" Arıza yeri: {fault_location}."
    return message


def build_quick_open_message() -> str:
    return (
        "Makine tamire alındı. Giriş/çıkış tarihleri ve detaylar "
        "Tamir sayfasından girilecek."
    )


def build_updated_message(changed_labels: list[str]) -> str:
    return "Tamir kaydı güncellendi: " + ", ".join(changed_labels) + "."


def suggest_exit_date(average_days: float, today: Optional[date] = None) -> date:
    days = max(int(round(average_days)), 1)
    return (today or date.today()) + timedelta(days=days)


def compute_active_ratio(active: int, total: int) -> float:
    """Share (in %) of equipment that is active (not in repair)."""

    if total <= 0:
        return 0.0
    return round(active / total * 100, 1)


def count_available_equipment(total_machines: int, broken_machines: int) -> int:
    """Equipment that is not in repair, never below zero."""

    return max(total_machines - broken_machines, 0)


def build_garage_breakdown(
    items: list[dict[str, Any]],
    garage_services: list[tuple[Optional[int], str]],
) -> list[dict[str, Any]]:
    """Group repair items by garage service for the summary card.

    ``garage_services`` holds ``(id, name)`` pairs in display order. Records
    without a garage service (quick-open/legacy rows) are grouped under
    ``UNASSIGNED_GARAGE_SERVICE_NAME`` so the card total stays accurate.
    """

    counts: dict[Optional[int], int] = {}
    active_counts: dict[Optional[int], int] = {}
    for item in items:
        key = item.get("garage_service_id")
        counts[key] = counts.get(key, 0) + 1
        if item.get("status") == "tamirde":
            active_counts[key] = active_counts.get(key, 0) + 1

    breakdown = [
        {
            "garage_service_id": service_id,
            "name": name,
            "count": counts.get(service_id, 0),
            "active_count": active_counts.get(service_id, 0),
        }
        for service_id, name in garage_services
    ]

    if counts.get(None):
        breakdown.append(
            {
                "garage_service_id": None,
                "name": UNASSIGNED_GARAGE_SERVICE_NAME,
                "count": counts[None],
                "active_count": active_counts.get(None, 0),
            }
        )
    return breakdown


def build_type_breakdown(
    items: list[dict[str, Any]],
    repair_types: list[tuple[int, str]],
) -> list[dict[str, Any]]:
    """Group repair items by repair type (``Tamir Tipi``).

    ``repair_types`` holds ``(id, name)`` pairs in display order; types without
    records stay in the list with zeroed counters so the archive panel can list
    the whole catalogue. ``count`` / ``active_count`` mirror the "Devam eden"
    tab, while ``completed_count`` + ``cancelled_count`` (summed in
    ``archived_count``) describe the "Arşiv" tab. ``average_repair_days`` is the
    mean duration of the completed records of that type; cancelled records have
    no duration and are ignored.
    """

    grouped: dict[Optional[int], list[dict[str, Any]]] = {}
    for item in items:
        grouped.setdefault(item.get("repair_type_id"), []).append(item)

    breakdown = []
    for repair_type_id, name in repair_types:
        type_items = grouped.get(repair_type_id, [])
        completed = [item for item in type_items if item.get("status") == "tamamlandi"]
        cancelled = [item for item in type_items if item.get("status") == "iptal"]
        durations = [
            item["duration_days"]
            for item in completed
            if item.get("duration_days") is not None
        ]
        breakdown.append(
            {
                "repair_type_id": repair_type_id,
                "name": name,
                "count": len(type_items),
                "active_count": sum(
                    1 for item in type_items if item.get("status") == "tamirde"
                ),
                "completed_count": len(completed),
                "cancelled_count": len(cancelled),
                "archived_count": len(completed) + len(cancelled),
                "average_repair_days": (
                    round(sum(durations) / len(durations), 1) if durations else None
                ),
            }
        )
    return breakdown


def build_top_machines(
    items: list[dict[str, Any]], limit: int = 5
) -> list[dict[str, Any]]:
    """Arşiv paneli: en çok arıza yapan ``limit`` makine.

    Her tamir kaydı (açık + kapanmış) makinesine göre gruplanır. ``total``
    bütün kayıtları sayar; ``active_count`` / ``completed_count`` /
    ``cancelled_count`` bu toplamın dağılımıdır ve ``archived_count`` ilk
    ikisinin toplamıdır. ``average_repair_days`` yalnızca tamamlanan
    kayıtların sürelerinden hesaplanır (iptallerde süre yoktur). Eşit sayıda
    arızası olan makineler etikete göre sıralanır, böylece panel istekler
    arasında yer değiştirmez.
    """

    if limit <= 0:
        return []

    grouped: dict[int, dict[str, Any]] = {}
    for item in items:
        machine_id = item.get("machine_id")
        if machine_id is None:
            continue

        entry = grouped.get(machine_id)
        if entry is None:
            entry = {
                "machine_id": machine_id,
                "identification_no": item.get("identification_no"),
                "plate_no": item.get("plate_no"),
                "type_name": item.get("type_name"),
                "car_mark_name": item.get("car_mark_name"),
                "car_model_name": item.get("car_model_name"),
                "total": 0,
                "active_count": 0,
                "completed_count": 0,
                "cancelled_count": 0,
                "archived_count": 0,
                "last_entry_date": None,
                "_durations": [],
            }
            grouped[machine_id] = entry

        entry["total"] += 1
        status = item.get("status")
        if status == "tamirde":
            entry["active_count"] += 1
        elif status == "tamamlandi":
            entry["completed_count"] += 1
            if item.get("duration_days") is not None:
                entry["_durations"].append(item["duration_days"])
        elif status == "iptal":
            entry["cancelled_count"] += 1
        entry["archived_count"] = (
            entry["completed_count"] + entry["cancelled_count"]
        )

        entry_date = item.get("entry_date")
        if entry_date is not None and (
            entry["last_entry_date"] is None
            or entry_date > entry["last_entry_date"]
        ):
            entry["last_entry_date"] = entry_date

    def sort_key(entry: dict[str, Any]) -> tuple[int, str]:
        label = (
            entry.get("identification_no")
            or entry.get("plate_no")
            or f"Makine #{entry['machine_id']}"
        )
        return (-entry["total"], label.casefold())

    rows: list[dict[str, Any]] = []
    for entry in sorted(grouped.values(), key=sort_key)[:limit]:
        durations = entry.pop("_durations")
        rows.append(
            {
                **entry,
                "average_repair_days": (
                    round(sum(durations) / len(durations), 1)
                    if durations
                    else None
                ),
            }
        )
    return rows


# =========================================================
# FAULT TREND (haftalık / aylık arıza sayısı)
# =========================================================
# The "Arşiv" tab shows the last four weeks and the last four months. One extra
# period is computed *before* them, so even the oldest displayed bar has a
# previous-period value to compare with ("% değişim" + arrow).
TREND_PERIODS = ("weekly", "monthly")
TREND_BUCKET_COUNT = 4
TREND_CANCELLED_STATUS = "iptal"


def _month_start(value: date) -> date:
    return value.replace(day=1)


def _shift_months(value: date, months: int) -> date:
    """First day of the month ``months`` away from ``value`` (negatives allowed)."""
    index = value.year * 12 + (value.month - 1) + months
    return date(index // 12, index % 12 + 1, 1)


def _week_start(value: date) -> date:
    """Monday of the ISO week ``value`` belongs to."""
    return value - timedelta(days=value.weekday())


def trend_ranges(
    period: str = "weekly",
    buckets: int = TREND_BUCKET_COUNT,
    today: Optional[date] = None,
) -> list[dict[str, Any]]:
    """Return ``buckets + 1`` period ranges, oldest first.

    Weeks run Monday → Sunday; months are calendar months. The extra range at
    the front is the period just before the first displayed one and only feeds
    the comparison of the oldest bar.
    """
    current = today or date.today()
    count = max(1, int(buckets)) + 1
    ranges: list[dict[str, Any]] = []

    for offset in range(count - 1, -1, -1):
        if period == "monthly":
            start = _shift_months(_month_start(current), -offset)
            end = _shift_months(start, 1) - timedelta(days=1)
            key = f"{start.year}-{start.month:02d}"
        else:
            start = _week_start(current) - timedelta(weeks=offset)
            end = start + timedelta(days=6)
            iso_year, iso_week = start.isocalendar()[:2]
            key = f"{iso_year}-W{iso_week:02d}"
        ranges.append({"key": key, "start": start, "end": end})

    return ranges


def _trend_change(
    count: int, previous: Optional[int]
) -> tuple[Optional[float], str]:
    """Percent change against the previous period plus its direction."""
    if previous is None:
        return None, "flat"
    if previous == 0:
        # 0 → N has no percentage; the card shows "yeni" instead.
        return (None, "new") if count > 0 else (0.0, "flat")

    percent = round((count - previous) / previous * 100, 1)
    if percent > 0:
        return percent, "up"
    if percent < 0:
        return percent, "down"
    return 0.0, "flat"


def build_fault_trend(
    items: list[dict[str, Any]],
    period: str = "weekly",
    buckets: int = TREND_BUCKET_COUNT,
    today: Optional[date] = None,
) -> dict[str, Any]:
    """Count repair records per week / month for the archive trend card.

    The count follows ``entry_date`` (the day the fault was opened) and skips
    cancelled records — the same definition the type and garage breakdowns use,
    so the bars never disagree with the rest of the archive panels.
    """
    safe_period = period if period in TREND_PERIODS else "weekly"
    shown = max(1, int(buckets))
    ranges = trend_ranges(safe_period, shown, today)
    counts = [0] * len(ranges)

    for item in items:
        if item.get("status") == TREND_CANCELLED_STATUS:
            continue
        entry_date = item.get("entry_date")
        if entry_date is None:
            continue
        for index, bucket_range in enumerate(ranges):
            if bucket_range["start"] <= entry_date <= bucket_range["end"]:
                counts[index] += 1
                break

    rows: list[dict[str, Any]] = []
    first_index = len(ranges) - shown
    for index, bucket_range in enumerate(ranges[first_index:], start=first_index):
        previous = counts[index - 1] if index > 0 else None
        percent, direction = _trend_change(counts[index], previous)
        rows.append(
            {
                **bucket_range,
                "count": counts[index],
                "previous_count": previous,
                "change_percent": percent,
                "direction": direction,
                "is_current": index == len(ranges) - 1,
            }
        )

    latest = rows[-1]
    return {
        "period": safe_period,
        "buckets": rows,
        "total": sum(row["count"] for row in rows),
        "current_count": latest["count"],
        "previous_count": latest["previous_count"],
        "change_percent": latest["change_percent"],
        "direction": latest["direction"],
    }


# =========================================================
# REPOSITORY
# =========================================================

class RepairRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ---------- HELPERS ----------

    def _base_select(self):
        return (
            select(
                RepairRecordModel,
                AllMachineModel,
                RepairTypeModel.name.label("repair_type_name"),
                GarageServiceModel.name.label("garage_service_name"),
                TerritoryModel.name.label("territory_name"),
                TypeTransportModel.name.label("type_name"),
                CompanyModel.name.label("company_name"),
                CarMarkModel.name.label("car_mark_name"),
                CarModelModel.name.label("car_model_name"),
                CarStatusModel.name.label("previous_machine_status_name"),
                UserModel.firstname.label("creator_firstname"),
                UserModel.lastname.label("creator_lastname"),
            )
            .select_from(RepairRecordModel)
            .join(AllMachineModel, RepairRecordModel.machine_id == AllMachineModel.id)
            .join(RepairTypeModel, RepairRecordModel.repair_type_id == RepairTypeModel.id)
            .outerjoin(
                GarageServiceModel,
                RepairRecordModel.garage_service_id == GarageServiceModel.id,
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
                CompanyModel,
                AllMachineModel.company_id == CompanyModel.id,
            )
            .outerjoin(CarMarkModel, AllMachineModel.car_mark_id == CarMarkModel.id)
            .outerjoin(CarModelModel, AllMachineModel.car_model_id == CarModelModel.id)
            .outerjoin(
                CarStatusModel,
                RepairRecordModel.previous_machine_status_id == CarStatusModel.id,
            )
            .outerjoin(UserModel, RepairRecordModel.created_by_id == UserModel.id)
        )

    def _row_to_item(
        self,
        row,
        logs: Optional[list[dict[str, Any]]] = None,
        documents: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        record: RepairRecordModel = row[0]
        machine: AllMachineModel = row[1]
        timing = compute_repair_timing(
            record.status,
            record.entry_date,
            record.estimated_exit_date,
            record.exit_date,
        )
        creator_name = " ".join(
            part
            for part in (row.creator_firstname, row.creator_lastname)
            if part
        ).strip()

        return {
            "id": record.id,
            "machine_id": machine.id,
            "repair_type_id": record.repair_type_id,
            "repair_type_name": row.repair_type_name,
            "garage_service_id": record.garage_service_id,
            "garage_service_name": row.garage_service_name,
            "identification_no": machine.identification_no,
            "plate_no": machine.plate_no,
            "vin_no": machine.vin_no,
            "territory_id": machine.territory_id,
            "type_id": machine.type_id,
            "company_id": machine.company_id,
            "territory_name": row.territory_name,
            "type_name": row.type_name,
            "company_name": row.company_name,
            "car_mark_name": row.car_mark_name,
            "car_model_name": row.car_model_name,
            "fault_location": record.fault_location,
            "notes": record.notes,
            "entry_date": record.entry_date,
            "estimated_exit_date": record.estimated_exit_date,
            "exit_date": record.exit_date,
            "status": record.status,
            "status_detail": repair_status(record.status),
            "previous_machine_status_id": record.previous_machine_status_id,
            "previous_machine_status_name": row.previous_machine_status_name,
            "duration_days": timing["duration_days"],
            "days_remaining": timing["days_remaining"],
            "is_overdue": timing["is_overdue"],
            "created_by_id": record.created_by_id,
            "created_by_name": creator_name or None,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "logs": logs or [],
            "documents": documents or [],
        }

    async def _logs_for_records(
        self, repair_ids: list[int]
    ) -> dict[int, list[dict[str, Any]]]:
        grouped: dict[int, list[dict[str, Any]]] = {
            repair_id: [] for repair_id in repair_ids
        }
        if not repair_ids:
            return grouped

        result = await self.db.execute(
            select(
                RepairLogModel,
                UserModel.firstname,
                UserModel.lastname,
            )
            .outerjoin(UserModel, RepairLogModel.created_by_id == UserModel.id)
            .where(RepairLogModel.repair_id.in_(repair_ids))
            .order_by(RepairLogModel.created_at.asc(), RepairLogModel.id.asc())
        )
        for log, firstname, lastname in result.all():
            name = " ".join(part for part in (firstname, lastname) if part).strip()
            grouped.setdefault(log.repair_id, []).append(
                {
                    "id": log.id,
                    "repair_id": log.repair_id,
                    "event_type": log.event_type,
                    "message": log.message,
                    "created_by_id": log.created_by_id,
                    "created_by_name": name or None,
                    "created_at": log.created_at,
                }
            )
        return grouped

    async def _documents_for(
        self, repair_ids: list[int]
    ) -> dict[int, list[dict[str, Any]]]:
        grouped: dict[int, list[dict[str, Any]]] = {
            repair_id: [] for repair_id in repair_ids
        }
        if not repair_ids:
            return grouped

        result = await self.db.execute(
            select(
                RepairDocumentModel,
                UserModel.firstname,
                UserModel.lastname,
            )
            .outerjoin(
                UserModel,
                RepairDocumentModel.uploaded_by_id == UserModel.id,
            )
            .where(RepairDocumentModel.repair_id.in_(repair_ids))
            .order_by(
                RepairDocumentModel.created_at.asc(),
                RepairDocumentModel.id.asc(),
            )
        )
        for document, firstname, lastname in result.all():
            name = " ".join(part for part in (firstname, lastname) if part).strip()
            grouped.setdefault(document.repair_id, []).append(
                {
                    "id": document.id,
                    "repair_id": document.repair_id,
                    "file_name": document.file_name,
                    "content_type": document.content_type,
                    "file_size": document.file_size,
                    "uploaded_by_id": document.uploaded_by_id,
                    "uploaded_by_name": name or None,
                    "created_at": document.created_at,
                }
            )
        return grouped

    async def _get_machine(self, machine_id: int) -> AllMachineModel:
        machine = await self.db.get(AllMachineModel, machine_id)
        if machine is None:
            raise HTTPException(status_code=404, detail="Makine bulunamadı")
        return machine

    async def _get_repair_type(self, repair_type_id: int) -> RepairTypeModel:
        repair_type = await self.db.get(RepairTypeModel, repair_type_id)
        if repair_type is None:
            raise HTTPException(status_code=404, detail="Tamir tipi bulunamadı")
        return repair_type

    async def _get_garage_service(
        self, garage_service_id: int
    ) -> GarageServiceModel:
        garage_service = await self.db.get(GarageServiceModel, garage_service_id)
        if garage_service is None:
            raise HTTPException(status_code=404, detail="Garaj servisi bulunamadı")
        return garage_service

    async def _get_quick_open_repair_type(self) -> RepairTypeModel:
        """Prefer the catch-all "Diğer" type, then fall back to the first one."""
        result = await self.db.execute(
            select(RepairTypeModel)
            .where(
                func.lower(RepairTypeModel.name)
                == QUICK_OPEN_REPAIR_TYPE_NAME.lower()
            )
            .limit(1)
        )
        repair_type = result.scalars().first()
        if repair_type is not None:
            return repair_type

        result = await self.db.execute(
            select(RepairTypeModel).order_by(RepairTypeModel.id.asc()).limit(1)
        )
        repair_type = result.scalars().first()
        if repair_type is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Tamir tipi tanımlı değil. Ayarlar'dan en az bir tamir tipi "
                    "ekleyin."
                ),
            )
        return repair_type

    async def _get_record(self, repair_id: int) -> RepairRecordModel:
        record = await self.db.get(RepairRecordModel, repair_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Tamir kaydı bulunamadı")
        return record

    async def _get_repair_status(self) -> CarStatusModel:
        """Return the machine status that marks a machine as under repair.

        The label is operator-managed (Settings → Makine Durumu can rename
        "Arızalı"), so the lookup accepts the known spellings instead of one
        exact string. See ``repositories.car_status_lookup``.
        """
        return await resolve_repair_status(self.db)

    async def _ensure_no_active_repair(
        self, machine_id: int, exclude_id: Optional[int] = None
    ) -> None:
        query = select(RepairRecordModel.id).where(
            RepairRecordModel.machine_id == machine_id,
            RepairRecordModel.status == "tamirde",
        )
        if exclude_id is not None:
            query = query.where(RepairRecordModel.id != exclude_id)
        if (await self.db.execute(query.limit(1))).scalar_one_or_none() is not None:
            raise HTTPException(
                status_code=409,
                detail="Bu makinenin aktif bir tamir kaydı zaten var",
            )

    async def _restore_machine_status(self, record: RepairRecordModel) -> None:
        machine = await self._get_machine(record.machine_id)
        repair_status = await self._get_repair_status()

        target_id = record.previous_machine_status_id
        if target_id is None or target_id == repair_status.id:
            result = await self.db.execute(
                select(CarStatusModel.id)
                .where(CarStatusModel.id != repair_status.id)
                .order_by(CarStatusModel.id.asc())
                .limit(1)
            )
            target_id = result.scalar_one_or_none()

        if target_id is not None:
            machine.status_id = target_id

    def _add_log(
        self,
        repair_id: int,
        event_type: str,
        message: str,
        created_by_id: Optional[int],
    ) -> None:
        self.db.add(
            RepairLogModel(
                repair_id=repair_id,
                event_type=event_type,
                message=message,
                created_by_id=created_by_id,
            )
        )

    # ---------- READ ----------

    async def _fetch_items(
        self,
        *,
        search: Optional[str] = None,
        status: Optional[str] = None,
        repair_type_id: Optional[int] = None,
        garage_service_id: Optional[int] = None,
        territory_id: Optional[int] = None,
        type_id: Optional[int] = None,
        company_id: Optional[int] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        overdue: Optional[bool] = None,
        due_soon: Optional[bool] = None,
        identification_no: Optional[str] = None,
        plate_no: Optional[str] = None,
        fault_location: Optional[str] = None,
        notes: Optional[str] = None,
        exit_date_from: Optional[date] = None,
        exit_date_to: Optional[date] = None,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
        active_only: bool = True,
        archive: bool = False,
    ) -> list[dict[str, Any]]:
        query = self._base_select()
        filters = []

        if search:
            pattern = f"%{search.strip()}%"
            filters.append(
                or_(
                    AllMachineModel.identification_no.ilike(pattern),
                    AllMachineModel.plate_no.ilike(pattern),
                    AllMachineModel.vin_no.ilike(pattern),
                    RepairRecordModel.fault_location.ilike(pattern),
                    RepairRecordModel.notes.ilike(pattern),
                    RepairTypeModel.name.ilike(pattern),
                )
            )
        if status:
            filters.append(RepairRecordModel.status == status)
        if archive:
            # "Arşiv" sekmesi: kapanmış (tamamlandı / iptal edildi) kayıtlar.
            # Tamirde olanlar "Mevcut" sekmesinde kalır, aynı kayıt iki listede
            # birden görünmez.
            filters.append(RepairRecordModel.status != ACTIVE_REPAIR_STATUS)
        elif active_only and not status:
            # Only open repairs are listed on the "Arızalı Ekipman" page, unless
            # a specific status is requested (archive tab, summary cards).
            filters.append(RepairRecordModel.status == ACTIVE_REPAIR_STATUS)
        if repair_type_id is not None:
            filters.append(RepairRecordModel.repair_type_id == repair_type_id)
        if garage_service_id is not None:
            filters.append(
                RepairRecordModel.garage_service_id == garage_service_id
            )
        if territory_id is not None:
            filters.append(AllMachineModel.territory_id == territory_id)
        if type_id is not None:
            filters.append(AllMachineModel.type_id == type_id)
        if company_id is not None:
            filters.append(AllMachineModel.company_id == company_id)
        if date_from is not None:
            filters.append(RepairRecordModel.entry_date >= date_from)
        if date_to is not None:
            filters.append(RepairRecordModel.entry_date <= date_to)
        # Per-column (table header) filters — case-insensitive, partial match.
        if identification_no and identification_no.strip():
            filters.append(
                AllMachineModel.identification_no.ilike(
                    f"%{identification_no.strip()}%"
                )
            )
        if plate_no and plate_no.strip():
            filters.append(
                AllMachineModel.plate_no.ilike(f"%{plate_no.strip()}%")
            )
        if fault_location and fault_location.strip():
            filters.append(
                RepairRecordModel.fault_location.ilike(
                    f"%{fault_location.strip()}%"
                )
            )
        if notes and notes.strip():
            filters.append(
                RepairRecordModel.notes.ilike(f"%{notes.strip()}%")
            )
        if exit_date_from is not None:
            filters.append(
                RepairRecordModel.estimated_exit_date >= exit_date_from
            )
        if exit_date_to is not None:
            filters.append(RepairRecordModel.estimated_exit_date <= exit_date_to)

        # "Hurda" (scrapped) machines stay in the database but are never listed.
        filters.append(exclude_scrap_machines())

        if filters:
            query = query.where(*filters)

        if archive:
            # Arşivde en son kapanan kayıt üstte: gerçek çıkış tarihi, yoksa
            # giriş tarihi. (Tamamlanmamış/iptal kayıtlarda çıkış boş olabilir.)
            query = query.order_by(
                RepairRecordModel.exit_date.desc().nullslast(),
                RepairRecordModel.entry_date.desc(),
                RepairRecordModel.id.desc(),
            )
        else:
            # Active repairs first, then newest entry date.
            query = query.order_by(
                case((RepairRecordModel.status == "tamirde", 0), else_=1),
                RepairRecordModel.entry_date.desc(),
                RepairRecordModel.id.desc(),
            )
        result = await self.db.execute(query)
        items = [self._row_to_item(row) for row in result.all()]
        documents = await self._documents_for([item["id"] for item in items])
        for item in items:
            item["documents"] = documents.get(item["id"], [])

        if overdue is True:
            items = [item for item in items if item["is_overdue"]]
        if due_soon is True:
            items = [
                item
                for item in items
                if item["status"] == "tamirde"
                and item["days_remaining"] is not None
                and 0 <= item["days_remaining"] <= 3
            ]
        # ``sort_by=remaining`` (dashboard card): gecikenler → az kalanlar →
        # tahmini çıkış tarihi girilmemiş olanlar. Sıralama burada, yani
        # filtreden **sonra** yapılır; `fetch_paginated` dilimi bu sırayı korur.
        return sort_repair_items(items, sort_by=sort_by, sort_order=sort_order)

    async def fetch_paginated(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        search: Optional[str] = None,
        status: Optional[str] = None,
        repair_type_id: Optional[int] = None,
        garage_service_id: Optional[int] = None,
        territory_id: Optional[int] = None,
        type_id: Optional[int] = None,
        company_id: Optional[int] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        overdue: Optional[bool] = None,
        due_soon: Optional[bool] = None,
        identification_no: Optional[str] = None,
        plate_no: Optional[str] = None,
        fault_location: Optional[str] = None,
        notes: Optional[str] = None,
        exit_date_from: Optional[date] = None,
        exit_date_to: Optional[date] = None,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
        archive: bool = False,
    ) -> dict[str, Any]:
        if limit < 1:
            limit = 100
        if limit > 100:
            limit = 100
        if offset < 0:
            offset = 0

        items = await self._fetch_items(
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
            archive=archive,
        )
        return {
            "total": len(items),
            "limit": limit,
            "offset": offset,
            "items": items[offset : offset + limit],
        }

    async def get_summary(self) -> dict[str, Any]:
        # The summary keeps the finished repairs for its historical counters
        # (total / today / average), even though the list itself only shows
        # open repairs.
        items = await self._fetch_items(active_only=False)
        today = date.today()

        counts = {code: 0 for code in REPAIR_STATUS_ORDER}
        for item in items:
            counts[item["status"]] = counts.get(item["status"], 0) + 1

        completed_durations = [
            item["duration_days"]
            for item in items
            if item["status"] == "tamamlandi"
            and item["duration_days"] is not None
        ]

        type_result = await self.db.execute(
            select(RepairTypeModel).order_by(RepairTypeModel.name.asc())
        )
        type_rows = list(type_result.scalars().all())
        by_type = build_type_breakdown(
            items, [(repair_type.id, repair_type.name) for repair_type in type_rows]
        )

        garage_result = await self.db.execute(
            select(GarageServiceModel.id, GarageServiceModel.name).order_by(
                GarageServiceModel.name.asc()
            )
        )
        garage_services = [(row.id, row.name) for row in garage_result.all()]

        total_machines = (
            await self.db.scalar(
                select(func.count())
                .select_from(AllMachineModel)
                .where(exclude_scrap_machines())
            )
        ) or 0
        broken_machines = len(
            {item["machine_id"] for item in items if item["status"] == "tamirde"}
        )
        active_machines = count_available_equipment(total_machines, broken_machines)

        return {
            # ``total`` mirrors the list (open repairs only), so the card and
            # the table always agree.
            "total": counts["tamirde"],
            "active": counts["tamirde"],
            "active_ratio": compute_active_ratio(active_machines, total_machines),
            "total_machines": total_machines,
            "active_machines": active_machines,
            "broken_machines": broken_machines,
            "opened_today": sum(1 for item in items if item["entry_date"] == today),
            "completed_today": sum(
                1
                for item in items
                if item["status"] == "tamamlandi" and item["exit_date"] == today
            ),
            "by_garage_service": build_garage_breakdown(items, garage_services),
            "completed": counts["tamamlandi"],
            "cancelled": counts["iptal"],
            "overdue": sum(1 for item in items if item["is_overdue"]),
            "due_soon": sum(
                1
                for item in items
                if item["status"] == "tamirde"
                and item["days_remaining"] is not None
                and 0 <= item["days_remaining"] <= 3
            ),
            "completed_this_month": sum(
                1
                for item in items
                if item["status"] == "tamamlandi"
                and item["exit_date"] is not None
                and item["exit_date"].year == today.year
                and item["exit_date"].month == today.month
            ),
            "average_repair_days": (
                round(sum(completed_durations) / len(completed_durations), 1)
                if completed_durations
                else None
            ),
            "by_status": [
                {**REPAIR_STATUS_DEFINITIONS[code], "count": counts[code]}
                for code in REPAIR_STATUS_ORDER
            ],
            "by_type": by_type,
            "top_machines": build_top_machines(items),
            # Arşiv sekmesindeki "Haftalık | Aylık arıza sayısı" kartı. Kayıtlar
            # bu noktada zaten bellekte olduğu için ek sorgu gerekmez.
            "trend": {
                "weekly": build_fault_trend(items, "weekly"),
                "monthly": build_fault_trend(items, "monthly"),
            },
        }

    async def get_machine_options(
        self, *, search: Optional[str] = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        if limit < 1:
            limit = 20
        if limit > 50:
            limit = 50

        active_machine_ids = select(RepairRecordModel.machine_id).where(
            RepairRecordModel.status == ACTIVE_REPAIR_STATUS
        )
        latest = latest_meter_log_subquery()
        query = (
            select(
                AllMachineModel,
                CarStatusModel.name.label("status_name"),
                latest.c.last_km,
                latest.c.last_engine_hours,
                latest.c.last_log_date,
            )
            .outerjoin(CarStatusModel, AllMachineModel.status_id == CarStatusModel.id)
            .outerjoin(
                latest,
                and_(
                    latest.c.machine_id == AllMachineModel.id,
                    latest.c.row_number == 1,
                ),
            )
            .where(
                AllMachineModel.id.not_in(active_machine_ids),
                # Scrapped machines can not be taken into repair again.
                exclude_scrap_machines(),
            )
        )
        if search:
            pattern = f"%{search.strip()}%"
            query = query.where(
                or_(
                    AllMachineModel.identification_no.ilike(pattern),
                    AllMachineModel.plate_no.ilike(pattern),
                    AllMachineModel.vin_no.ilike(pattern),
                )
            )

        result = await self.db.execute(
            query.order_by(AllMachineModel.identification_no.asc()).limit(limit)
        )
        return [
            {
                "id": machine.id,
                "identification_no": machine.identification_no,
                "plate_no": machine.plate_no,
                "vin_no": machine.vin_no,
                "status_id": machine.status_id,
                "status_name": status_name,
                "last_km": float(last_km) if last_km is not None else None,
                "last_engine_hours": (
                    float(last_engine_hours)
                    if last_engine_hours is not None
                    else None
                ),
                "last_log_date": last_log_date,
            }
            for (
                machine,
                status_name,
                last_km,
                last_engine_hours,
                last_log_date,
            ) in result.all()
        ]

    async def get_estimate(self, repair_type_id: int) -> dict[str, Any]:
        repair_type = await self._get_repair_type(repair_type_id)

        async def durations_for(query_filter) -> list[int]:
            result = await self.db.execute(
                select(
                    RepairRecordModel.entry_date,
                    RepairRecordModel.exit_date,
                )
                .where(
                    RepairRecordModel.status == "tamamlandi",
                    RepairRecordModel.exit_date.is_not(None),
                    query_filter,
                )
                .order_by(RepairRecordModel.entry_date.desc())
                .limit(20)
            )
            return [
                max((exit_date - entry_date).days, 0)
                for entry_date, exit_date in result.all()
            ]

        type_durations = await durations_for(
            RepairRecordModel.repair_type_id == repair_type_id
        )
        if type_durations:
            durations = type_durations
            based_on = "repair_type"
        else:
            durations = await durations_for(RepairRecordModel.id.is_not(None))
            based_on = "all_repairs" if durations else "default"

        average_days = (
            round(sum(durations) / len(durations), 1) if durations else 7.0
        )
        return {
            "repair_type_id": repair_type.id,
            "repair_type_name": repair_type.name,
            "sample_size": len(durations),
            "average_days": average_days,
            "suggested_exit_date": suggest_exit_date(average_days),
            "based_on": based_on,
        }

    async def get_repair_types(self) -> list[RepairTypeModel]:
        result = await self.db.execute(
            select(RepairTypeModel).order_by(RepairTypeModel.name.asc())
        )
        return list(result.scalars().all())

    async def get_history(self, machine_id: int) -> list[dict[str, Any]]:
        await self._get_machine(machine_id)
        result = await self.db.execute(
            self._base_select()
            .where(RepairRecordModel.machine_id == machine_id)
            .order_by(
                RepairRecordModel.entry_date.desc(),
                RepairRecordModel.id.desc(),
            )
        )
        rows = result.all()
        records = [self._row_to_item(row) for row in rows]
        repair_ids = [record["id"] for record in records]
        logs = await self._logs_for_records(repair_ids)
        documents = await self._documents_for(repair_ids)
        for record in records:
            record["logs"] = logs.get(record["id"], [])
            record["documents"] = documents.get(record["id"], [])
        return records

    async def get_detail(self, repair_id: int) -> dict[str, Any]:
        result = await self.db.execute(
            self._base_select().where(RepairRecordModel.id == repair_id)
        )
        row = result.first()
        if row is None:
            raise HTTPException(status_code=404, detail="Tamir kaydı bulunamadı")

        logs = await self._logs_for_records([repair_id])
        documents = await self._documents_for([repair_id])
        return self._row_to_item(
            row,
            logs.get(repair_id, []),
            documents.get(repair_id, []),
        )

    # ---------- WRITE ----------

    async def create_repair(
        self,
        data: RepairCreateSchema,
        created_by_id: Optional[int],
    ) -> dict[str, Any]:
        machine = await self._get_machine(data.machine_id)
        await self._ensure_no_active_repair(data.machine_id)
        repair_type = await self._get_repair_type(data.repair_type_id)
        garage_service = (
            await self._get_garage_service(data.garage_service_id)
            if data.garage_service_id is not None
            else None
        )
        repair_status = await self._get_repair_status()

        previous_status_id = (
            machine.status_id if machine.status_id != repair_status.id else None
        )
        record = RepairRecordModel(
            machine_id=data.machine_id,
            repair_type_id=data.repair_type_id,
            garage_service_id=(
                garage_service.id if garage_service is not None else None
            ),
            fault_location=data.fault_location,
            notes=data.notes,
            entry_date=data.entry_date,
            estimated_exit_date=data.estimated_exit_date,
            status="tamirde",
            previous_machine_status_id=previous_status_id,
            created_by_id=created_by_id,
        )

        try:
            self.db.add(record)
            await self.db.flush()
            repair_id = record.id
            self._add_log(
                repair_id,
                "created",
                build_created_message(
                    repair_type.name,
                    data.fault_location,
                    garage_service.name if garage_service is not None else None,
                ),
                created_by_id,
            )
            machine.status_id = repair_status.id
            await self.db.commit()
        except IntegrityError:
            await self.db.rollback()
            raise HTTPException(
                status_code=409,
                detail="Bu makinenin aktif bir tamir kaydı zaten var",
            )
        except Exception:
            await self.db.rollback()
            raise

        return await self.get_detail(repair_id)

    async def quick_open_repair(
        self,
        machine_id: int,
        created_by_id: Optional[int],
    ) -> dict[str, Any]:
        """Open a repair from the machine status modal without extra input.

        The machine is switched to ``Tamirde`` and an open repair is created with
        the catch-all type and today's entry date. Dates, type and notes are
        edited later on the Repair page. If an open repair already exists, it is
        returned unchanged so the operation is idempotent.
        """
        machine = await self._get_machine(machine_id)
        repair_status = await self._get_repair_status()

        result = await self.db.execute(
            select(RepairRecordModel.id)
            .where(
                RepairRecordModel.machine_id == machine_id,
                RepairRecordModel.status == "tamirde",
            )
            .limit(1)
        )
        existing_id = result.scalar_one_or_none()
        if existing_id is not None:
            if machine.status_id != repair_status.id:
                machine.status_id = repair_status.id
                try:
                    await self.db.commit()
                except Exception:
                    await self.db.rollback()
                    raise
            return await self.get_detail(existing_id)

        repair_type = await self._get_quick_open_repair_type()
        previous_status_id = (
            machine.status_id if machine.status_id != repair_status.id else None
        )
        record = RepairRecordModel(
            machine_id=machine_id,
            repair_type_id=repair_type.id,
            entry_date=date.today(),
            status="tamirde",
            previous_machine_status_id=previous_status_id,
            created_by_id=created_by_id,
        )

        try:
            self.db.add(record)
            await self.db.flush()
            repair_id = record.id
            self._add_log(
                repair_id,
                "created",
                build_quick_open_message(),
                created_by_id,
            )
            machine.status_id = repair_status.id
            await self.db.commit()
        except IntegrityError:
            await self.db.rollback()
            result = await self.db.execute(
                select(RepairRecordModel.id)
                .where(
                    RepairRecordModel.machine_id == machine_id,
                    RepairRecordModel.status == "tamirde",
                )
                .limit(1)
            )
            existing_id = result.scalar_one_or_none()
            if existing_id is not None:
                return await self.get_detail(existing_id)
            raise HTTPException(
                status_code=409,
                detail="Bu makinenin aktif bir tamir kaydı zaten var",
            )
        except Exception:
            await self.db.rollback()
            raise

        return await self.get_detail(repair_id)

    async def update_repair(
        self,
        repair_id: int,
        data: RepairUpdateSchema,
        updated_by_id: Optional[int],
    ) -> dict[str, Any]:
        record = await self._get_record(repair_id)
        if record.status != "tamirde":
            raise HTTPException(
                status_code=400,
                detail="Yalnızca aktif tamir kayıtları düzenlenebilir",
            )

        payload = data.model_dump(exclude_unset=True)
        if not payload:
            raise HTTPException(
                status_code=400,
                detail="Güncellenecek alan belirtilmedi",
            )
        if "repair_type_id" in payload and payload["repair_type_id"] is None:
            raise HTTPException(status_code=400, detail="Tamir tipi boş olamaz")
        if "entry_date" in payload and payload["entry_date"] is None:
            raise HTTPException(status_code=400, detail="Giriş tarihi boş olamaz")
        if (
            "garage_service_id" in payload
            and payload["garage_service_id"] is not None
        ):
            await self._get_garage_service(payload["garage_service_id"])

        new_entry = payload.get("entry_date", record.entry_date)
        new_estimated = (
            payload["estimated_exit_date"]
            if "estimated_exit_date" in payload
            else record.estimated_exit_date
        )
        if new_estimated is not None and new_estimated < new_entry:
            raise HTTPException(
                status_code=400,
                detail="Tahmini çıkış tarihi giriş tarihinden önce olamaz",
            )
        if record.exit_date is not None and record.exit_date < new_entry:
            raise HTTPException(
                status_code=400,
                detail="Giriş tarihi çıkış tarihinden sonra olamaz",
            )

        changed_labels = []
        label_map = {
            "repair_type_id": "tamir tipi",
            "fault_location": "arıza yeri",
            "notes": "notlar",
            "entry_date": "giriş tarihi",
            "estimated_exit_date": "tahmini çıkış tarihi",
        }

        if (
            "repair_type_id" in payload
            and payload["repair_type_id"] != record.repair_type_id
        ):
            new_type = await self._get_repair_type(payload["repair_type_id"])
            changed_labels.append(f"tamir tipi ({new_type.name})")
        if (
            "garage_service_id" in payload
            and payload["garage_service_id"] != record.garage_service_id
        ):
            if payload["garage_service_id"] is None:
                changed_labels.append("garaj servisi (kaldırıldı)")
            else:
                new_service = await self._get_garage_service(
                    payload["garage_service_id"]
                )
                changed_labels.append(f"garaj servisi ({new_service.name})")
        for field, label in label_map.items():
            if field == "repair_type_id":
                continue
            if field in payload and payload[field] != getattr(record, field):
                changed_labels.append(label)

        if not changed_labels:
            return await self.get_detail(repair_id)

        for field, value in payload.items():
            setattr(record, field, value)

        self._add_log(
            repair_id,
            "updated",
            build_updated_message(changed_labels),
            updated_by_id,
        )

        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise

        return await self.get_detail(repair_id)

    async def close_repair(
        self,
        repair_id: int,
        data: RepairCloseSchema,
        updated_by_id: Optional[int],
    ) -> dict[str, Any]:
        record = await self._get_record(repair_id)
        if record.status != "tamirde":
            raise HTTPException(
                status_code=400,
                detail="Yalnızca aktif tamir kaydı tamamlanabilir",
            )
        if data.exit_date < record.entry_date:
            raise HTTPException(
                status_code=400,
                detail="Çıkış tarihi giriş tarihinden önce olamaz",
            )

        record.status = "tamamlandi"
        record.exit_date = data.exit_date
        await self._restore_machine_status(record)

        message = f"Tamir tamamlandı. Çıkış tarihi: {format_date_tr(data.exit_date)}."
        if data.notes:
            message += f" Not: {data.notes}"
        self._add_log(repair_id, "closed", message, updated_by_id)

        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise

        return await self.get_detail(repair_id)

    async def cancel_repair(
        self,
        repair_id: int,
        data: RepairCancelSchema,
        updated_by_id: Optional[int],
    ) -> dict[str, Any]:
        record = await self._get_record(repair_id)
        if record.status != "tamirde":
            raise HTTPException(
                status_code=400,
                detail="Yalnızca aktif tamir kaydı iptal edilebilir",
            )

        record.status = "iptal"
        await self._restore_machine_status(record)
        self._add_log(
            repair_id,
            "cancelled",
            f"Tamir iptal edildi. Neden: {data.reason}",
            updated_by_id,
        )

        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise

        return await self.get_detail(repair_id)

    async def reopen_repair(
        self,
        repair_id: int,
        data: RepairReopenSchema,
        updated_by_id: Optional[int],
    ) -> dict[str, Any]:
        record = await self._get_record(repair_id)
        if record.status == "tamirde":
            raise HTTPException(
                status_code=400,
                detail="Tamir kaydı zaten aktif",
            )

        await self._ensure_no_active_repair(record.machine_id, exclude_id=repair_id)
        machine = await self._get_machine(record.machine_id)
        repair_status = await self._get_repair_status()

        if machine.status_id != repair_status.id:
            record.previous_machine_status_id = machine.status_id
        record.status = "tamirde"
        record.exit_date = None
        machine.status_id = repair_status.id

        message = "Tamir kaydı yeniden açıldı."
        if data.notes:
            message += f" Not: {data.notes}"
        self._add_log(repair_id, "reopened", message, updated_by_id)

        try:
            await self.db.commit()
        except IntegrityError:
            await self.db.rollback()
            raise HTTPException(
                status_code=409,
                detail="Bu makinenin aktif bir tamir kaydı zaten var",
            )
        except Exception:
            await self.db.rollback()
            raise

        return await self.get_detail(repair_id)

    async def add_note(
        self,
        repair_id: int,
        data: RepairNoteCreateSchema,
        created_by_id: Optional[int],
    ) -> dict[str, Any]:
        await self._get_record(repair_id)
        self._add_log(
            repair_id,
            "note_added",
            f"Not eklendi: {data.note}",
            created_by_id,
        )

        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise

        return await self.get_detail(repair_id)

    async def update_archive_note(
        self,
        repair_id: int,
        data: RepairNoteUpdateSchema,
        updated_by_id: Optional[int],
    ) -> dict[str, Any]:
        """Arşivdeki (kapanmış) bir kaydın notunu düzeltir.

        Yalnızca ``notes`` alanı değişir; açık tamirler buradan düzenlenemez
        (onlar ``update_repair`` kullanır). Uç nokta ayrıca tek bir yönetici
        hesabıyla sınırlıdır → ``require_archive_note_permission``.
        """

        record = await self._get_record(repair_id)
        if record.status == ACTIVE_REPAIR_STATUS:
            raise HTTPException(
                status_code=400,
                detail="Yalnızca arşiv kayıtlarının notu düzenlenebilir",
            )

        if data.note == record.notes:
            return await self.get_detail(repair_id)

        record.notes = data.note
        self._add_log(
            repair_id,
            "updated",
            "Arşiv notu düzeltildi.",
            updated_by_id,
        )

        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise

        return await self.get_detail(repair_id)

    # ---------- DOCUMENTS ----------

    async def add_document(
        self,
        repair_id: int,
        *,
        file_name: Optional[str],
        content_type: Optional[str],
        data: bytes,
        user_id: Optional[int],
    ) -> dict[str, Any]:
        """Attach one PDF paper to the repair and return the refreshed record."""

        record = await self._get_record(repair_id)

        try:
            info = validate_document(
                file_name,
                content_type,
                data,
                max_bytes=MAX_REPAIR_DOCUMENT_BYTES,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        document = RepairDocumentModel(
            repair_id=record.id,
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
        return await self.get_detail(record.id)

    async def get_document(
        self, repair_id: int, document_id: int
    ) -> RepairDocumentModel:
        document = await self.db.get(RepairDocumentModel, document_id)
        if document is None or document.repair_id != repair_id:
            raise HTTPException(status_code=404, detail="Evrak bulunamadı")
        return document

    async def delete_document(
        self, repair_id: int, document_id: int
    ) -> dict[str, Any]:
        document = await self.get_document(repair_id, document_id)
        await self.db.delete(document)
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        return await self.get_detail(repair_id)
