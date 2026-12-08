# schemas/document_tracking_schemas.py
"""Pydantic schemas for the document tracking table."""

from datetime import date, datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict


class DocumentTrackingUpdateSchema(BaseModel):
    """Full row update. Every date may be cleared by sending ``null``."""

    model_config = ConfigDict(extra="forbid")

    compulsory_traffic_insurance_date: Optional[date] = None
    kasko_date: Optional[date] = None
    inspection_end_date: Optional[date] = None
    passenger_transport_license_date: Optional[date] = None
    partial_technical_inspection_date: Optional[date] = None
    full_technical_inspection_date: Optional[date] = None
    hazardous_production_facility_date: Optional[date] = None
    leasing_date: Optional[date] = None
    equipment_control_date: Optional[date] = None


class DocumentTrackingItemSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    machine_id: int
    identification_no: Optional[str] = None
    plate_no: Optional[str] = None

    territory_id: Optional[int] = None
    type_id: Optional[int] = None
    car_mark_id: Optional[int] = None
    car_model_id: Optional[int] = None

    territory_name: Optional[str] = None
    type_name: Optional[str] = None
    car_mark_name: Optional[str] = None
    car_model_name: Optional[str] = None

    compulsory_traffic_insurance_date: Optional[date] = None
    kasko_date: Optional[date] = None
    inspection_end_date: Optional[date] = None
    passenger_transport_license_date: Optional[date] = None
    partial_technical_inspection_date: Optional[date] = None
    full_technical_inspection_date: Optional[date] = None
    hazardous_production_facility_date: Optional[date] = None
    leasing_date: Optional[date] = None
    equipment_control_date: Optional[date] = None

    updated_by_id: Optional[int] = None
    updated_by_name: Optional[str] = None
    updated_at: Optional[datetime] = None


class PaginatedDocumentTrackingSchema(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[DocumentTrackingItemSchema]


class DocumentExpiryMachineSchema(BaseModel):
    """Kartın tooltip'inde gösterilen, süresi dolan/dolacak makine."""

    machine_id: int
    identification_no: Optional[str] = None
    plate_no: Optional[str] = None
    territory_name: Optional[str] = None
    due_date: date
    #: Negatif değer tarihin geçtiğini (kaç gün geciktiğini) gösterir.
    days_left: int


class DocumentExpiryFieldSchema(BaseModel):
    """Tek bir evrak türü: süresi geçen + yakında dolacak makine sayıları."""

    #: `machine_document_tracking` tarih kolonu
    #: (frontend etiketi `DOCUMENT_DATE_LABELS` içinden çözer).
    field: str
    #: Tarihi bugünden önce olan makine sayısı.
    expired: int
    #: Tarihi önümüzdeki `soon_days` gün içinde dolan makine sayısı.
    soon: int
    #: Bu tür için tarihi **girilmiş** makine sayısı. `0` ise kart "Tarih
    #: girilmedi" yazar; aksi hâlde "Tümü güncel" ile karışmaz.
    tracked: int = 0
    machines: list[DocumentExpiryMachineSchema]


class DocumentExpirySummarySchema(BaseModel):
    """Dashboard "Evrak Süreleri" kartının yanıtı."""

    today: date
    soon_days: int
    total_expired: int
    total_soon: int
    items: list[DocumentExpiryFieldSchema]


__all__ = [
    "DocumentExpiryFieldSchema",
    "DocumentExpiryMachineSchema",
    "DocumentExpirySummarySchema",
    "DocumentTrackingItemSchema",
    "DocumentTrackingUpdateSchema",
    "PaginatedDocumentTrackingSchema",
]
