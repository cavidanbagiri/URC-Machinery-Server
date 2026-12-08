# schemas/fuel_log_schemas.py
"""Pydantic schemas for the diesel distribution records."""

from datetime import date, datetime
from typing import Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

#: Free-text provider length, mirrored by the model column.  The page no longer
#: asks for it: the backend stores the signed-in user's name when it is empty.
MAX_GIVEN_BY_LENGTH = 150
#: Free-text note length kept for API compatibility (the UI column was replaced
#: by the calculated average consumption).
MAX_NOTE_LENGTH = 1000


def _clean_optional_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    return value or None


def normalize_given_by(value: Optional[str]) -> Optional[str]:
    """Collapse repeated whitespace; a blank provider becomes ``None``.

    ``None`` tells the router to fall back to the signed-in user's name, so the
    append-only row always has a provider even though the table no longer has a
    *Yakıtı veren* input.
    """

    value = " ".join((value or "").split())
    return value or None


# =========================================================
# WRITE
# =========================================================

class FuelLogCreateSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    machine_id: int = Field(..., gt=0)
    fuel_date: date
    liters: float = Field(..., gt=0, le=1_000_000)
    #: Optional since the table no longer asks who handed the fuel over; the
    #: router fills the signed-in user's name when it is omitted.
    given_by: Optional[str] = Field(None, max_length=MAX_GIVEN_BY_LENGTH)
    note: Optional[str] = Field(None, max_length=MAX_NOTE_LENGTH)

    @field_validator("given_by")
    @classmethod
    def validate_given_by(cls, value: Optional[str]) -> Optional[str]:
        return normalize_given_by(value)

    @field_validator("note")
    @classmethod
    def normalize_note(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional_text(value)


class RentalFuelLogCreateSchema(BaseModel):
    """Diesel handed to a *rented* machine (Kiralık sekmesi).

    Rented equipment has no fleet ID, so the row points at the rental
    agreement (``machine_rentals.id``) instead of ``all_machines``.  The rest of
    the payload is identical to :class:`FuelLogCreateSchema`.

    ``km`` / ``engine_hours`` are the counter readings **at the moment the
    diesel was handed over**.  They are optional because a rental may expose
    only one counter and older rows have neither.
    """

    model_config = ConfigDict(extra="forbid")

    rental_id: int = Field(..., gt=0)
    fuel_date: date
    liters: float = Field(..., gt=0, le=1_000_000)
    km: Optional[float] = Field(None, ge=0, le=100_000_000)
    engine_hours: Optional[float] = Field(None, ge=0, le=1_000_000)
    given_by: Optional[str] = Field(None, max_length=MAX_GIVEN_BY_LENGTH)
    note: Optional[str] = Field(None, max_length=MAX_NOTE_LENGTH)

    @field_validator("given_by")
    @classmethod
    def validate_given_by(cls, value: Optional[str]) -> Optional[str]:
        return normalize_given_by(value)

    @field_validator("note")
    @classmethod
    def normalize_note(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional_text(value)


def _ensure_not_future_fuel_date(value: Optional[date]) -> Optional[date]:
    """A correction may move a row to an earlier day, never to the future.

    The page already refuses future dates on insert; the correction dialog has
    to enforce the same rule on the server because the row's date is now
    editable (the classic mistake is entering the 24th's diesel on the 25th and
    fixing the date afterwards).
    """

    if value is not None and value > date.today():
        raise ValueError("Gelecek bir tarih için kayıt güncellenemez")
    return value


class FuelLogUpdateSchema(BaseModel):
    """Correction of an existing machine diesel row.

    Only the values the user actually changes are sent; every field is
    optional and ``None`` means *leave it as it is*.  ``fuel_date`` is the
    important one: a row saved on the wrong day is moved to the right day
    instead of appending a second, compensating row.
    """

    model_config = ConfigDict(extra="forbid")

    fuel_date: Optional[date] = None
    liters: Optional[float] = Field(None, gt=0, le=1_000_000)
    note: Optional[str] = Field(None, max_length=MAX_NOTE_LENGTH)

    @field_validator("fuel_date")
    @classmethod
    def validate_fuel_date(cls, value: Optional[date]) -> Optional[date]:
        return _ensure_not_future_fuel_date(value)

    @field_validator("note")
    @classmethod
    def normalize_note(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional_text(value)

    @model_validator(mode="after")
    def require_a_change(self):
        if self.fuel_date is None and self.liters is None and self.note is None:
            raise ValueError("Güncellenecek en az bir alan gönderilmelidir")
        return self


class RentalFuelLogUpdateSchema(BaseModel):
    """Correction of an existing **Kiralık** diesel row.

    The counter readings entered with the diesel row are editable too, because
    a wrong date generally means a wrong KM / engine-hour value as well.
    ``None`` keeps the stored column untouched.
    """

    model_config = ConfigDict(extra="forbid")

    fuel_date: Optional[date] = None
    liters: Optional[float] = Field(None, gt=0, le=1_000_000)
    km: Optional[float] = Field(None, ge=0, le=100_000_000)
    engine_hours: Optional[float] = Field(None, ge=0, le=1_000_000)
    note: Optional[str] = Field(None, max_length=MAX_NOTE_LENGTH)

    @field_validator("fuel_date")
    @classmethod
    def validate_fuel_date(cls, value: Optional[date]) -> Optional[date]:
        return _ensure_not_future_fuel_date(value)

    @field_validator("note")
    @classmethod
    def normalize_note(cls, value: Optional[str]) -> Optional[str]:
        return _clean_optional_text(value)

    @model_validator(mode="after")
    def require_a_change(self):
        if (
            self.fuel_date is None
            and self.liters is None
            and self.km is None
            and self.engine_hours is None
            and self.note is None
        ):
            raise ValueError("Güncellenecek en az bir alan gönderilmelidir")
        return self


# =========================================================
# READ
# =========================================================

class FuelLogEntrySchema(BaseModel):
    id: int
    machine_id: int
    fuel_date: date
    liters: float
    given_by: str
    note: Optional[str] = None
    entered_by_id: Optional[int] = None
    entered_by_name: Optional[str] = None
    created_at: Optional[datetime] = None


class RentalFuelLogEntrySchema(BaseModel):
    """One appended row of the Kiralık ledger."""

    id: int
    rental_id: int
    fuel_date: date
    liters: float
    km: Optional[float] = None
    engine_hours: Optional[float] = None
    given_by: str
    note: Optional[str] = None
    entered_by_id: Optional[int] = None
    entered_by_name: Optional[str] = None
    created_at: Optional[datetime] = None


class FuelLogMachineSchema(BaseModel):
    machine_id: int

    identification_no: Optional[str] = None
    plate_no: Optional[str] = None
    vin_no: Optional[str] = None

    territory_name: Optional[str] = None
    type_name: Optional[str] = None
    subtype_name: Optional[str] = None
    car_mark_name: Optional[str] = None
    car_model_name: Optional[str] = None
    company_name: Optional[str] = None

    status_name: Optional[str] = None
    status_color: Optional[str] = None

    # Aggregates for the selected day, across every refuelling row.
    day_liters: float = 0
    day_entry_count: int = 0
    last_given_by: Optional[str] = None
    last_note: Optional[str] = None
    last_created_at: Optional[datetime] = None

    # Newest KM / engine-hour reading ("Güncel KM / Saat"), taken from
    # ``machine_meter_logs`` exactly like the **Güncel KM ve Motor Saatleri**
    # page and the repair/tire forms.
    last_km: Optional[float] = None
    last_engine_hours: Optional[float] = None
    last_log_date: Optional[date] = None

    # Counter the machine is tracked on ("km" or "hour"), mirrored from the
    # periodic maintenance setting.  ``consumption_unit`` is the counter the
    # average below was really calculated with.
    usage_unit: Optional[str] = None
    consumption_unit: Optional[str] = None
    #: Liters per 1 km / 1 engine hour, calculated by the backend.
    avg_consumption: Optional[float] = None
    consumption_liters: Optional[float] = None
    consumption_distance: Optional[float] = None
    consumption_start_date: Optional[date] = None
    consumption_end_date: Optional[date] = None


class FuelLogRentalMachineSchema(BaseModel):
    """One rental agreement on the **Kiralık** tab.

    ``status`` is derived from the rental dates **on the selected day**, so the
    badge always matches the ledger being viewed.
    """

    rental_id: int
    equipment_name: str
    company_name: str
    site_name: str
    start_date: date
    end_date: date

    status: str
    status_label: str

    #: Selected day aggregates (0 / None when no row was entered).
    day_liters: float = 0
    day_entry_count: int = 0
    last_given_by: Optional[str] = None
    last_note: Optional[str] = None
    last_created_at: Optional[datetime] = None

    #: Month (month start → selected day) and all-time totals of this rental.
    monthly_liters: float = 0
    total_liters: float = 0
    total_entry_count: int = 0

    #: Newest counter reading entered with a diesel row up to the selected day
    #: ("Güncel KM / Saat").  Each column is independent — a rental may track
    #: only KM or only engine hours — and ``last_meter_date`` is the day of the
    #: newest reading among the two.
    last_km: Optional[float] = None
    last_engine_hours: Optional[float] = None
    last_meter_date: Optional[date] = None


class FuelDistributionDaySchema(BaseModel):
    """One bar group of the dashboard's diesel chart (one calendar day).

    ``sru_liters`` / ``dcu_liters`` come from ``machine_fuel_logs`` joined with
    the machine's territory; ``sru_rental_liters`` / ``dcu_rental_liters`` are the
    diesel handed to **rented** equipment whose agreement's ``site_name`` matches
    SRU / DCU (``machine_rental_fuel_logs`` + ``machine_rentals``).
    ``other_rental_liters`` collects rentals of any other site, while
    ``rental_liters`` is their sum (kept for API compatibility).  Days without a
    row are returned with zeros so the chart always has one group per day.
    """

    fuel_date: date
    sru_liters: float = 0
    dcu_liters: float = 0
    sru_rental_liters: float = 0
    dcu_rental_liters: float = 0
    other_rental_liters: float = 0
    rental_liters: float = 0
    total_liters: float = 0


class FuelDistributionSchema(BaseModel):
    """Rolling window (default 7 days) of the dashboard diesel chart."""

    start_date: date
    end_date: date
    days: int

    #: Window totals of the plotted series, the rental breakdown and their sum.
    sru_total: float = 0
    dcu_total: float = 0
    sru_rental_total: float = 0
    dcu_rental_total: float = 0
    #: Rentals that belong to neither SRU nor DCU (kept in ``rental_total``).
    other_rental_total: float = 0
    rental_total: float = 0
    total: float = 0

    items: list[FuelDistributionDaySchema] = Field(default_factory=list)


class FuelLogOverviewSchema(BaseModel):
    fuel_date: date
    week_start: date
    month_start: date

    daily_total: float
    weekly_total: float
    monthly_total: float

    #: Previous calendar month (complete), shown as the first summary card.
    previous_month_start: date
    previous_month_end: date
    previous_month_total: float

    #: Current-month totals of the two main sites ("şantiye" = territory).
    sru_monthly_total: float
    dcu_monthly_total: float

    #: Kiralık sekmesi: diesel we gave to rented machines.  ``rental_total`` is
    #: the all-time total up to the selected day; the other two cover the
    #: selected day and the current month.  They always describe the whole
    #: rented fleet (search only filters the rows).
    rental_total: float = 0
    rental_daily_total: float = 0
    rental_monthly_total: float = 0

    machines: list[FuelLogMachineSchema] = Field(default_factory=list)
    rental_machines: list[FuelLogRentalMachineSchema] = Field(default_factory=list)
