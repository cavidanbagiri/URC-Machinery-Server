# schemas/repair_schemas.py
"""Pydantic schemas for the machine repair (tamir) module."""

from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

RepairStatusCode = Literal["tamirde", "tamamlandi", "iptal"]

# List sorting. ``remaining`` orders the repairs by their estimated exit date:
# the most overdue first, then the closest deadline; records without an
# estimated exit date always stay at the end (both directions). The dashboard's
# "Arızadan Çıkacak Makineler" card uses it to pick the most urgent five.
RepairSortField = Literal["remaining"]
RepairSortOrder = Literal["asc", "desc"]


def _clean_optional_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    return value or None


# =========================================================
# WRITE
# =========================================================

class RepairCreateSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    machine_id: int = Field(..., gt=0)
    repair_type_id: int = Field(..., gt=0)

    # Enforced as required by the repair form; optional here so quick-open
    # repairs and older clients keep working.
    garage_service_id: Optional[int] = Field(None, gt=0)

    fault_location: Optional[str] = Field(None, max_length=255)
    notes: Optional[str] = Field(None, max_length=4000)

    entry_date: date = Field(default_factory=date.today)
    estimated_exit_date: Optional[date] = None

    @field_validator("fault_location", "notes")
    @classmethod
    def normalize_text(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional_text(value)

    @model_validator(mode="after")
    def validate_dates(self):
        if (
            self.estimated_exit_date is not None
            and self.estimated_exit_date < self.entry_date
        ):
            raise ValueError("Tahmini çıkış tarihi giriş tarihinden önce olamaz")
        return self


class RepairUpdateSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repair_type_id: Optional[int] = Field(None, gt=0)
    garage_service_id: Optional[int] = Field(None, gt=0)
    fault_location: Optional[str] = Field(None, max_length=255)
    notes: Optional[str] = Field(None, max_length=4000)
    entry_date: Optional[date] = None
    estimated_exit_date: Optional[date] = None

    @field_validator("fault_location", "notes")
    @classmethod
    def normalize_text(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional_text(value)

    @model_validator(mode="after")
    def validate_dates(self):
        if (
            self.entry_date is not None
            and self.estimated_exit_date is not None
            and self.estimated_exit_date < self.entry_date
        ):
            raise ValueError("Tahmini çıkış tarihi giriş tarihinden önce olamaz")
        return self


class RepairCloseSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exit_date: date
    notes: Optional[str] = Field(None, max_length=2000)

    @field_validator("notes")
    @classmethod
    def normalize_text(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional_text(value)


class RepairCancelSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("İptal nedeni zorunludur")
        return value


class RepairReopenSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notes: Optional[str] = Field(None, max_length=2000)

    @field_validator("notes")
    @classmethod
    def normalize_text(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional_text(value)


class RepairNoteCreateSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(..., min_length=1, max_length=2000)

    @field_validator("note")
    @classmethod
    def validate_note(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Not metni zorunludur")
        return value


class RepairNoteUpdateSchema(BaseModel):
    """Arşivdeki yanlış notu düzeltmek için kullanılır.

    Yalnızca ``note`` alanı kabul edilir (``extra="forbid"``), böylece bu uç
    nokta üzerinden tamir kaydının başka bir alanı değiştirilemez. Boş metin
    notu temizler: yanlış yazılmış bir not tamamen kaldırılabilir.
    """

    model_config = ConfigDict(extra="forbid")

    note: Optional[str] = Field(None, max_length=4000)

    @field_validator("note")
    @classmethod
    def normalize_note(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional_text(value)


# =========================================================
# READ
# =========================================================

class RepairStatusSchema(BaseModel):
    code: str
    name: str
    color: str


class RepairTypeItemSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


class RepairLogSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    repair_id: int
    event_type: str
    message: str
    created_by_id: Optional[int] = None
    created_by_name: Optional[str] = None
    created_at: Optional[datetime] = None


class RepairDocumentSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    repair_id: int
    file_name: str
    content_type: str = "application/pdf"
    file_size: int = 0

    uploaded_by_id: Optional[int] = None
    uploaded_by_name: Optional[str] = None
    created_at: Optional[datetime] = None


class RepairFetchItemSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    machine_id: int
    repair_type_id: int
    repair_type_name: Optional[str] = None
    garage_service_id: Optional[int] = None
    garage_service_name: Optional[str] = None

    identification_no: Optional[str] = None
    plate_no: Optional[str] = None
    vin_no: Optional[str] = None

    territory_id: Optional[int] = None
    type_id: Optional[int] = None
    company_id: Optional[int] = None
    territory_name: Optional[str] = None
    type_name: Optional[str] = None
    company_name: Optional[str] = None
    car_mark_name: Optional[str] = None
    car_model_name: Optional[str] = None

    fault_location: Optional[str] = None
    notes: Optional[str] = None
    entry_date: date
    estimated_exit_date: Optional[date] = None
    exit_date: Optional[date] = None
    status: RepairStatusCode
    status_detail: RepairStatusSchema

    previous_machine_status_id: Optional[int] = None
    previous_machine_status_name: Optional[str] = None

    duration_days: Optional[int] = None
    days_remaining: Optional[int] = None
    is_overdue: bool = False

    created_by_id: Optional[int] = None
    created_by_name: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    logs: list[RepairLogSchema] = Field(default_factory=list)
    documents: list[RepairDocumentSchema] = Field(default_factory=list)


class PaginatedRepairSchema(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[RepairFetchItemSchema]


class RepairSummaryStatusSchema(BaseModel):
    code: RepairStatusCode
    name: str
    color: str
    count: int


class RepairSummaryTypeSchema(BaseModel):
    repair_type_id: int
    name: str
    count: int
    active_count: int
    # Arşiv sekmesinin "Tamir Tipine Göre İstatistik" paneli: kapanmış
    # (tamamlandı / iptal edildi) kayıtlar ve tipin ortalama tamir süresi.
    completed_count: int = 0
    cancelled_count: int = 0
    archived_count: int = 0
    average_repair_days: Optional[float] = None


class RepairSummaryGarageSchema(BaseModel):
    garage_service_id: Optional[int] = None
    name: str
    count: int
    active_count: int


class RepairSummaryMachineSchema(BaseModel):
    """Arşiv panelindeki "en çok arıza yapan makineler" satırı.

    ``total`` bütün tamir kayıtlarını (açık + kapanmış) sayar; ``active_count``,
    ``completed_count`` ve ``cancelled_count`` bu toplamın dağılımıdır.
    ``average_repair_days`` yalnızca tamamlanan kayıtların ortalamasıdır.
    """

    machine_id: int
    identification_no: Optional[str] = None
    plate_no: Optional[str] = None
    type_name: Optional[str] = None
    car_mark_name: Optional[str] = None
    car_model_name: Optional[str] = None

    total: int = 0
    active_count: int = 0
    completed_count: int = 0
    cancelled_count: int = 0
    archived_count: int = 0
    average_repair_days: Optional[float] = None
    last_entry_date: Optional[date] = None


TrendDirection = Literal["up", "down", "flat", "new"]


class RepairTrendBucketSchema(BaseModel):
    """Tek dönem (bir hafta veya bir ay) arıza sayısı.

    ``previous_count`` / ``change_percent`` / ``direction`` alanları bir önceki
    döneme göre karşılaştırmayı taşır; kart bunları ok (▲/▼) ve yüzde olarak
    gösterir. ``direction == "new"`` önceki dönemde hiç kayıt olmadığı anlamına
    gelir (0'a bölme yapılmaz, ``change_percent`` ``None`` kalır).
    """

    key: str
    start: date
    end: date
    count: int = 0
    previous_count: Optional[int] = None
    change_percent: Optional[float] = None
    direction: TrendDirection = "flat"
    is_current: bool = False


class RepairTrendSeriesSchema(BaseModel):
    """Son 4 hafta veya son 4 ay (``buckets`` en eskiden yeniye sıralı)."""

    period: Literal["weekly", "monthly"]
    buckets: list[RepairTrendBucketSchema] = Field(default_factory=list)
    total: int = 0
    current_count: int = 0
    previous_count: Optional[int] = None
    change_percent: Optional[float] = None
    direction: TrendDirection = "flat"


class RepairTrendSchema(BaseModel):
    weekly: RepairTrendSeriesSchema
    monthly: RepairTrendSeriesSchema


class RepairSummarySchema(BaseModel):
    total: int
    active: int
    active_ratio: float = 0.0
    total_machines: int = 0
    active_machines: int = 0
    broken_machines: int = 0
    opened_today: int = 0
    completed_today: int = 0
    completed: int
    cancelled: int
    overdue: int
    due_soon: int
    completed_this_month: int
    average_repair_days: Optional[float] = None
    by_status: list[RepairSummaryStatusSchema]
    by_type: list[RepairSummaryTypeSchema]
    by_garage_service: list[RepairSummaryGarageSchema] = Field(default_factory=list)
    # Arşiv sekmesindeki "En Çok Arıza Yapan 5 Makine" paneli.
    top_machines: list[RepairSummaryMachineSchema] = Field(default_factory=list)
    # Arşiv sekmesindeki "Haftalık | Aylık arıza sayısı" bar kartı. Eski bir
    # istemci/yanıt için boş bırakılabilir (kart bu durumda boş durum gösterir).
    trend: Optional[RepairTrendSchema] = None


class RepairMachineOptionSchema(BaseModel):
    id: int
    identification_no: Optional[str] = None
    plate_no: Optional[str] = None
    vin_no: Optional[str] = None
    status_id: Optional[int] = None
    status_name: Optional[str] = None

    # Newest KM / engine-hour reading of the machine.  The new-repair form
    # shows this snapshot under the selected machine.
    last_km: Optional[float] = None
    last_engine_hours: Optional[float] = None
    last_log_date: Optional[date] = None


class RepairEstimateSchema(BaseModel):
    repair_type_id: int
    repair_type_name: str
    sample_size: int
    average_days: float
    suggested_exit_date: date
    based_on: Literal["repair_type", "all_repairs", "default"]
