# schemas/machines_schemas.py
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from services.storage_service import build_photo_url


# =========================================================
# TERRITORY
# =========================================================

class CreateTerritorySchema(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)


class FetchTerritorySchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


# =========================================================
# TYPE TRANSPORT
# =========================================================

class CreateTypeTransportSchema(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)


class FetchTypeTransportSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


# =========================================================
# SUB TYPE TRANSPORT
# =========================================================

class CreateSubTypeTransportSchema(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)


class FetchSubTypeTransportSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


# =========================================================
# CAR MARK
# =========================================================

class CreateCarMarkSchema(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)


class FetchCarMarkSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


# =========================================================
# CAR MODEL
# =========================================================

class CreateCarModelSchema(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)


class FetchCarModelSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


# =========================================================
# COMPANY
# =========================================================

class CreateCompanySchema(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)


class FetchCompanySchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


# schemas/machines_schemas.py (əlavə)

# =========================================================
# ALL MACHINE
# =========================================================

class CreateAllMachineSchema(BaseModel):
    identification_no: Optional[str] = Field(None, max_length=100)
    vin_no: Optional[str] = Field(None, max_length=100)
    plate_no: Optional[str] = Field(None, max_length=50)  # ← YENİ
    technical_character: Optional[str] = Field(None, max_length=500)
    production_year: Optional[datetime] = None
    weight: Optional[float] = None
    dimension: Optional[str] = Field(None, max_length=100)
    engine_power: Optional[str] = Field(None, max_length=100)
    engine_mark_model: Optional[str] = Field(None, max_length=255)
    engine_identity: Optional[str] = Field(None, max_length=255)


    territory_id: Optional[int] = None
    type_id: Optional[int] = None
    subtype_id: Optional[int] = None
    car_mark_id: Optional[int] = None
    car_model_id: Optional[int] = None
    company_id: Optional[int] = None
    status_id: int = Field(default=1, ge=1)        # ← BURADA OLmalıdır


class UpdateAllMachineSchema(CreateAllMachineSchema):
    """Update üçün eyni sahələr (hamısı optional)."""
    pass


class FetchMachinePhotoSchema(BaseModel):
    """A machine photo; ``url`` is derived from ``object_key`` (never stored)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    machine_id: int
    object_key: str
    url: str = ""
    original_filename: Optional[str] = None
    content_type: Optional[str] = None
    size_bytes: Optional[int] = None
    is_primary: bool = False
    uploaded_by_id: Optional[int] = None
    created_at: Optional[datetime] = None

    @model_validator(mode="after")
    def _fill_url(self):
        if not self.url and self.object_key:
            self.url = build_photo_url(self.object_key)
        return self


class FetchAllMachineSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    identification_no: Optional[str]
    vin_no: Optional[str]
    plate_no: Optional[str]                                      # ← YENİ
    technical_character: Optional[str]
    production_year: Optional[datetime]
    weight: Optional[float]
    dimension: Optional[str]
    engine_power: Optional[str]
    engine_mark_model: Optional[str]
    engine_identity: Optional[str]

    territory_id: Optional[int]
    type_id: Optional[int]
    subtype_id: Optional[int]
    car_mark_id: Optional[int]
    car_model_id: Optional[int]
    company_id: Optional[int]
    created_by_id: Optional[int]
    created_at: Optional[datetime]
    status_id: int

    photos: list[FetchMachinePhotoSchema] = Field(default_factory=list)


class PaginatedAllMachineSchema(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[FetchAllMachineSchema]


# schemas/machines_schemas.py (əlavə)

# =========================================================
# CAR STATUS
# =========================================================

class CreateCarStatusSchema(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)
    color: str = Field("gray", max_length=20)
    description: Optional[str] = Field(None, max_length=255)


class UpdateCarStatusSchema(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=50)
    color: Optional[str] = Field(None, max_length=20)
    description: Optional[str] = Field(None, max_length=255)


class FetchCarStatusSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    color: str
    description: Optional[str]



# schemas/machines_schemas.py (əlavə)

class StatusStatItemSchema(BaseModel):
    id: int
    name: str
    color: str
    count: int


class TerritoryMachineStatSchema(BaseModel):
    """Dashboard KPI: one territory (şantiye/proje) with its machine totals.

    ``fleet_count`` counts our own (non-scrap) machines, ``rental_count`` the
    rented equipment whose free-text ``site_name`` matches the territory,
    ``count`` is their sum.
    """

    id: int
    name: str
    fleet_count: int
    rental_count: int
    count: int


class StatusStatisticsSchema(BaseModel):
    total: int
    by_status: list[StatusStatItemSchema]
    #: All rented machines; ``0`` keeps old clients / responses working.
    rental_total: int = 0
    #: Fleet + rental split per territory, newest field (defaults to no rows).
    by_territory: list[TerritoryMachineStatSchema] = Field(default_factory=list)



class PivotTerritorySchema(BaseModel):
    id: int
    name: str


class PivotRowSchema(BaseModel):
    type_id: int
    type_name: str
    counts: dict[str, int]        # { "1": 11, "2": 0, ... }
    total: int


class PivotTableSchema(BaseModel):
    territories: list[PivotTerritorySchema]
    rows: list[PivotRowSchema]
    grand_totals: dict[str, int]  # { "1": 26, "2": 35, ... }
    grand_total: int


# =========================================================
# EKİPMAN TİPİ × ŞANTİYE (Dashboard son satırı)
# =========================================================

class SitePivotColumnSchema(BaseModel):
    """One fixed column of the two type × site tables (``sru`` → "Proje SRU")."""

    key: str
    name: str


class TypeSitePivotRowSchema(BaseModel):
    #: ``None`` = makinelerin tipi tanımlı değil ("Bilinmeyen tip" satırı).
    type_id: Optional[int] = None
    type_name: str
    counts: dict[str, int]        # { "sru": 2, "dcu": 2, "ofis": 0, "other": 0 }
    total: int


class TypeSitePivotSectionSchema(BaseModel):
    """One table: rows + per-column totals + grand total."""

    rows: list[TypeSitePivotRowSchema]
    grand_totals: dict[str, int]
    grand_total: int


class TypeSitePivotTableSchema(BaseModel):
    """Dashboard: kendi filo ve kiralık makineler için aynı sütunlu iki tablo."""

    columns: list[SitePivotColumnSchema]
    fleet: TypeSitePivotSectionSchema
    rental: TypeSitePivotSectionSchema


# =========================================================
# REPAIR TYPE (Settings lookup)
# =========================================================

class CreateRepairTypeSchema(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)


class FetchRepairTypeSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


# =========================================================
# GARAGE SERVICE (Settings lookup)
# =========================================================

class CreateGarageServiceSchema(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)


class FetchGarageServiceSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
