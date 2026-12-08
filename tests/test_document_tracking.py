"""Offline regression tests for the Evrak Takip Tablosu.

Run from ``server/``:
    python -m unittest discover -s tests -t . -v

These tests do not touch PostgreSQL. They check the date payload contract and
that the model, schema and repository constants stay in sync.
"""

import unittest
from datetime import date
from types import SimpleNamespace

from pydantic import ValidationError
from sqlalchemy import Date

from models.document_tracking_model import (
    DOCUMENT_DATE_FIELDS,
    MachineDocumentTrackingModel,
)
from repositories.document_tracking_repository import (
    DEFAULT_SOON_DAYS,
    EXPIRING_DOCUMENT_FIELDS,
    build_expiry_item,
    is_hidden_identification_no,
)
from schemas.document_tracking_schemas import (
    DocumentExpiryFieldSchema,
    DocumentExpiryMachineSchema,
    DocumentExpirySummarySchema,
    DocumentTrackingItemSchema,
    DocumentTrackingUpdateSchema,
)


def full_payload(value="2027-05-20"):
    return {field: value for field in DOCUMENT_DATE_FIELDS}


class DocumentTrackingSchemaTests(unittest.TestCase):
    def test_all_document_dates_are_optional(self):
        parsed = DocumentTrackingUpdateSchema()

        for field in DOCUMENT_DATE_FIELDS:
            self.assertIsNone(getattr(parsed, field))

    def test_all_document_dates_are_parsed(self):
        parsed = DocumentTrackingUpdateSchema(**full_payload())

        for field in DOCUMENT_DATE_FIELDS:
            self.assertEqual(getattr(parsed, field), date(2027, 5, 20))

    def test_null_clears_a_date(self):
        parsed = DocumentTrackingUpdateSchema(leasing_date=None)

        self.assertIsNone(parsed.leasing_date)

    def test_invalid_date_is_rejected(self):
        with self.assertRaises(ValidationError):
            DocumentTrackingUpdateSchema(leasing_date="20-05-2027")

    def test_unknown_fields_are_rejected(self):
        with self.assertRaises(ValidationError):
            DocumentTrackingUpdateSchema(machine_id=10)

    def test_schema_fields_match_the_model_constant(self):
        self.assertEqual(
            set(DOCUMENT_DATE_FIELDS),
            set(DocumentTrackingUpdateSchema.model_fields),
        )

    def test_model_has_exactly_the_documented_date_columns(self):
        columns = MachineDocumentTrackingModel.__table__.columns

        self.assertEqual(len(DOCUMENT_DATE_FIELDS), 9)
        for field in DOCUMENT_DATE_FIELDS:
            self.assertIn(field, columns)
            self.assertIsInstance(columns[field].type, Date)

    def test_kasko_date_is_a_nullable_date_column(self):
        column = MachineDocumentTrackingModel.__table__.columns["kasko_date"]

        self.assertIsInstance(column.type, Date)
        self.assertTrue(column.nullable)
        self.assertIsNone(DocumentTrackingUpdateSchema().kasko_date)
        self.assertEqual(
            DocumentTrackingUpdateSchema(kasko_date="2027-05-20").kasko_date,
            date(2027, 5, 20),
        )

    def test_kasko_follows_the_traffic_insurance_column(self):
        fields = list(DOCUMENT_DATE_FIELDS)
        position = fields.index("compulsory_traffic_insurance_date")

        self.assertEqual(fields[position + 1], "kasko_date")

    def test_item_schema_keeps_machine_and_lookup_labels(self):
        item = DocumentTrackingItemSchema(
            machine_id=12,
            identification_no="TRK-012",
            plate_no="90 AB 123",
            territory_name="Merkez Şantiye",
            type_name="Ekskavatör",
            car_mark_name="CAT",
            car_model_name="320D",
            **full_payload(),
        )

        self.assertEqual(item.machine_id, 12)
        self.assertEqual(item.identification_no, "TRK-012")
        self.assertEqual(item.territory_name, "Merkez Şantiye")
        self.assertEqual(
            item.full_technical_inspection_date, date(2027, 5, 20)
        )


class DocumentExpirySummaryTests(unittest.TestCase):
    """Dashboard "Evrak Süreleri" kartı: tür bazlı süre özeti.

    Kart altı evrak türünü izler — Zorunlu Trafik Sigortası, Muayene
    (Тех.осмотр), Kısmi Teknik Muayene (ЧТО), Tam Teknik Muayene (ПТО), Metan
    Gazı Kontrolü ve Kaldırma Ekipmanları Sigortası (ОПО) — ve her tür için
    **süresi geçen** ve **yakında dolacak** makine sayısını gösterir.
    """

    def test_watched_fields_keep_the_card_order(self):
        self.assertEqual(
            EXPIRING_DOCUMENT_FIELDS,
            (
                "compulsory_traffic_insurance_date",
                "inspection_end_date",
                "partial_technical_inspection_date",
                "full_technical_inspection_date",
                "equipment_control_date",
                "hazardous_production_facility_date",
            ),
        )

    def test_watched_fields_are_known_document_dates(self):
        for field in EXPIRING_DOCUMENT_FIELDS:
            with self.subTest(field=field):
                self.assertIn(field, DOCUMENT_DATE_FIELDS)

    def test_kasko_licence_and_leasing_are_not_watched(self):
        # Kart yalnızca istenen altı türü izler.
        for field in (
            "kasko_date",
            "passenger_transport_license_date",
            "leasing_date",
        ):
            with self.subTest(field=field):
                self.assertNotIn(field, EXPIRING_DOCUMENT_FIELDS)

    def test_soon_threshold_matches_the_table_highlight(self):
        # Evrak Takip tablosu 30 gün içinde dolanı amber gösterir.
        self.assertEqual(DEFAULT_SOON_DAYS, 30)

    def test_build_expiry_item_splits_expired_and_soon(self):
        today = date(2026, 7, 12)
        rows = [
            make_row(1, "URC-1", date(2026, 5, 1)),
            make_row(2, "URC-2", date(2026, 7, 12)),
            make_row(3, "URC-3", date(2026, 8, 1)),
        ]

        item = build_expiry_item(
            "inspection_end_date", rows, today=today, limit=5
        )

        self.assertEqual(item["field"], "inspection_end_date")
        # 2026-05-01 geçmiş; bugün ve 2026-08-01 "yakında" sayılır.
        self.assertEqual(item["expired"], 1)
        self.assertEqual(item["soon"], 2)
        self.assertEqual(len(item["machines"]), 3)

    def test_build_expiry_item_reports_days_left(self):
        today = date(2026, 7, 12)
        rows = [
            make_row(1, "URC-1", date(2026, 7, 2)),
            make_row(2, "URC-2", date(2026, 8, 11)),
        ]

        item = build_expiry_item(
            "full_technical_inspection_date", rows, today=today, limit=5
        )

        self.assertEqual(item["machines"][0]["days_left"], -10)
        self.assertEqual(item["machines"][1]["days_left"], 30)

    def test_build_expiry_item_limits_the_machine_samples(self):
        today = date(2026, 7, 12)
        rows = [
            make_row(index, f"URC-{index}", date(2026, 1, index))
            for index in range(1, 5)
        ]

        item = build_expiry_item(
            "equipment_control_date", rows, today=today, limit=2
        )

        # Sayımlar tüm satırları kapsar, örnek liste kısadır.
        self.assertEqual(item["expired"], 4)
        self.assertEqual(len(item["machines"]), 2)

    def test_build_expiry_item_skips_hidden_machines(self):
        today = date(2026, 7, 12)
        rows = [
            make_row(1, "URC-1", date(2026, 6, 1)),
            make_row(2, "COM-7", date(2026, 6, 2)),
            make_row(3, "IJ 3", date(2026, 6, 3)),
        ]

        item = build_expiry_item(
            "hazardous_production_facility_date", rows, today=today, limit=5
        )

        self.assertEqual(item["expired"], 1)
        self.assertEqual(
            [machine["machine_id"] for machine in item["machines"]], [1]
        )

    def test_hidden_prefixes_match_the_table_view_rule(self):
        # Tablo görünümüyle aynı kural: "COM-12" gizlenir, "COMBI-1" gizlenmez.
        for value in ("COM-12", "IJ 7", "JD8", " com-3 "):
            with self.subTest(value=value):
                self.assertTrue(is_hidden_identification_no(value))

        for value in (None, "", "COMBI-1", "IJX-2", "URC-1"):
            with self.subTest(value=value):
                self.assertFalse(is_hidden_identification_no(value))

    def test_router_exposes_the_summary_parameters(self):
        from inspect import signature

        from routers.document_tracking_router import fetch_expiring_summary

        params = signature(fetch_expiring_summary).parameters
        for name in ("soon_days", "limit_per_field"):
            with self.subTest(param=name):
                self.assertIn(name, params)

    def test_summary_schema_round_trip(self):
        summary = DocumentExpirySummarySchema(
            today=date(2026, 7, 12),
            soon_days=30,
            total_expired=2,
            total_soon=3,
            items=[
                DocumentExpiryFieldSchema(
                    field="inspection_end_date",
                    expired=2,
                    soon=3,
                    tracked=12,
                    machines=[
                        DocumentExpiryMachineSchema(
                            machine_id=5,
                            identification_no="URC-5",
                            due_date=date(2026, 6, 1),
                            days_left=-41,
                        )
                    ],
                )
            ],
        )

        self.assertEqual(summary.items[0].field, "inspection_end_date")
        self.assertEqual(summary.items[0].machines[0].days_left, -41)
        self.assertEqual(summary.items[0].tracked, 12)
        self.assertEqual(
            summary.total_expired + summary.total_soon,
            summary.items[0].expired + summary.items[0].soon,
        )

    def test_tracked_defaults_to_zero(self):
        # `tracked` eski yanıt/istemcileri bozmasın diye varsayılan 0'dır.
        item = DocumentExpiryFieldSchema(
            field="kasko_date", expired=0, soon=0, machines=[]
        )

        self.assertEqual(item.tracked, 0)


def make_row(machine_id, identification_no, due_date):
    """`expiry_summary` sorgusunun döndürdüğü satırın hafif karşılığı."""

    return SimpleNamespace(
        id=machine_id,
        identification_no=identification_no,
        plate_no=None,
        territory_name="SRU",
        due_date=due_date,
    )


if __name__ == "__main__":
    unittest.main()
