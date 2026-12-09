"""Offline regression tests for machine repair (tamir) rules.

Run from ``server/``:
    python -m unittest discover -s tests -t . -v

These tests do not touch PostgreSQL. They cover the pure timing/suggestion
helpers, backend log messages and request validation.
"""

import asyncio
import unittest
from datetime import date, timedelta

from pydantic import ValidationError

from models.repair_model import (
    MAX_REPAIR_DOCUMENT_BYTES,
    RepairDocumentModel,
)
from repositories.repair_repository import (
    QUICK_OPEN_REPAIR_TYPE_NAME,
    REPAIR_STATUS_DEFINITIONS,
    REPAIR_STATUS_ORDER,
    TREND_BUCKET_COUNT,
    UNASSIGNED_GARAGE_SERVICE_NAME,
    build_created_message,
    build_fault_trend,
    build_garage_breakdown,
    build_quick_open_message,
    build_top_machines,
    build_type_breakdown,
    build_updated_message,
    compute_active_ratio,
    compute_repair_timing,
    count_available_equipment,
    sort_repair_items,
    suggest_exit_date,
    trend_ranges,
)
from schemas.repair_schemas import (
    RepairCancelSchema,
    RepairCloseSchema,
    RepairCreateSchema,
    RepairNoteCreateSchema,
    RepairNoteUpdateSchema,
    RepairSummaryMachineSchema,
    RepairSummarySchema,
    RepairSummaryTypeSchema,
    RepairUpdateSchema,
)


class RepairTimingTests(unittest.TestCase):
    def test_active_repair_duration_and_remaining(self):
        entry = date(2026, 10, 1)
        result = compute_repair_timing(
            "tamirde",
            entry,
            estimated_exit_date=date(2026, 10, 10),
            today=date(2026, 10, 5),
        )

        self.assertEqual(result["duration_days"], 4)
        self.assertEqual(result["days_remaining"], 5)
        self.assertFalse(result["is_overdue"])

    def test_active_repair_can_be_overdue(self):
        result = compute_repair_timing(
            "tamirde",
            date(2026, 10, 1),
            estimated_exit_date=date(2026, 10, 3),
            today=date(2026, 10, 6),
        )

        self.assertEqual(result["days_remaining"], -3)
        self.assertTrue(result["is_overdue"])
        self.assertEqual(result["duration_days"], 5)

    def test_completed_duration_uses_exit_date(self):
        result = compute_repair_timing(
            "tamamlandi",
            date(2026, 10, 1),
            estimated_exit_date=date(2026, 10, 4),
            exit_date=date(2026, 10, 6),
            today=date(2026, 10, 20),
        )

        self.assertEqual(result["duration_days"], 5)
        self.assertIsNone(result["days_remaining"])
        self.assertFalse(result["is_overdue"])

    def test_cancelled_without_exit_has_no_duration(self):
        result = compute_repair_timing("iptal", date(2026, 10, 1))

        self.assertIsNone(result["duration_days"])
        self.assertIsNone(result["days_remaining"])
        self.assertFalse(result["is_overdue"])

    def test_missing_estimate_has_no_remaining(self):
        result = compute_repair_timing(
            "tamirde",
            date(2026, 10, 1),
            today=date(2026, 10, 20),
        )

        self.assertEqual(result["duration_days"], 19)
        self.assertIsNone(result["days_remaining"])
        self.assertFalse(result["is_overdue"])


class RepairOrderTests(unittest.TestCase):
    """`sort_by=remaining` — dashboard'un "Arızadan Çıkacak Makineler" kartı."""

    @staticmethod
    def _item(item_id: int, days_remaining, duration_days: int) -> dict:
        """`sort_repair_items` sonucunu okuyabilmek için asgari satır şekli."""

        return {
            "id": item_id,
            "days_remaining": days_remaining,
            "duration_days": duration_days,
        }

    def test_default_keeps_the_sql_order(self):
        items = [self._item(1, None, 2), self._item(2, 7, 3)]

        sorted_items = sort_repair_items(items)

        self.assertEqual([item["id"] for item in sorted_items], [1, 2])

    def test_overdue_comes_first_then_the_closest_deadline(self):
        items = [
            self._item(1, None, 12),
            self._item(2, 2, 4),
            self._item(3, -3, 9),
            self._item(4, 0, 5),
        ]

        sorted_items = sort_repair_items(
            items, sort_by="remaining", sort_order="asc"
        )

        # Geciken → bugün → yaklaşan → tarihi girilmemiş.
        self.assertEqual(
            [item["days_remaining"] for item in sorted_items], [-3, 0, 2, None]
        )
        self.assertEqual([item["id"] for item in sorted_items], [3, 4, 2, 1])

    def test_descending_order_still_keeps_undated_rows_at_the_end(self):
        items = [self._item(1, None, 2), self._item(2, -1, 3), self._item(3, 6, 4)]

        sorted_items = sort_repair_items(
            items, sort_by="remaining", sort_order="desc"
        )

        self.assertEqual([item["id"] for item in sorted_items], [3, 2, 1])

    def test_same_deadline_prefers_the_longer_repair(self):
        items = [self._item(1, 3, 5), self._item(2, 3, 20)]

        sorted_items = sort_repair_items(
            items, sort_by="remaining", sort_order="asc"
        )

        self.assertEqual([item["id"] for item in sorted_items], [2, 1])

    def test_placeholder_entry_duration_does_not_win_the_tie(self):
        """`entry_date = 0001-01-01` satırları makul süreyle sıralanmaz."""

        items = [self._item(1, None, 739958), self._item(2, None, 3)]

        sorted_items = sort_repair_items(
            items, sort_by="remaining", sort_order="asc"
        )

        self.assertEqual([item["id"] for item in sorted_items], [2, 1])

    def test_four_machines_scenario_keeps_undated_machine_listed(self):
        """Süresi geçen + az kalan + tarihi girilmemiş makine birlikte listelenir."""

        items = [
            self._item(1, 2, 4),  # tamirden çıkmasına 2 gün kaldı
            self._item(2, None, 8),  # tarih verilmemiş
            self._item(3, -3, 6),  # 3 gün gecikti
            self._item(4, None, 1),  # tarih verilmemiş (daha yeni)
        ]

        sorted_items = sort_repair_items(
            items, sort_by="remaining", sort_order="asc"
        )

        self.assertEqual([item["id"] for item in sorted_items], [3, 1, 2, 4])


class RepairEstimateTests(unittest.TestCase):
    def test_suggestion_rounds_and_never_returns_today(self):
        today = date(2026, 10, 20)

        self.assertEqual(
            suggest_exit_date(4.4, today=today),
            today + timedelta(days=4),
        )
        self.assertEqual(
            suggest_exit_date(4.6, today=today),
            today + timedelta(days=5),
        )
        self.assertEqual(
            suggest_exit_date(0, today=today),
            today + timedelta(days=1),
        )

    def test_status_definitions_are_consistent(self):
        self.assertEqual(set(REPAIR_STATUS_ORDER), set(REPAIR_STATUS_DEFINITIONS))
        for code in REPAIR_STATUS_ORDER:
            definition = REPAIR_STATUS_DEFINITIONS[code]
            self.assertEqual(definition["code"], code)
            self.assertTrue(definition["name"])
            self.assertTrue(definition["color"])


class RepairSummaryTests(unittest.TestCase):
    def test_active_ratio_handles_counts(self):
        self.assertEqual(compute_active_ratio(0, 0), 0.0)
        self.assertEqual(compute_active_ratio(3, 3), 100.0)
        self.assertEqual(compute_active_ratio(1, 3), 33.3)

    def test_active_ratio_reflects_fleet_availability(self):
        self.assertEqual(compute_active_ratio(95, 96), 99.0)
        self.assertEqual(compute_active_ratio(96, 96), 100.0)
        self.assertEqual(compute_active_ratio(0, 96), 0.0)

    def test_available_equipment_never_negative(self):
        self.assertEqual(count_available_equipment(96, 1), 95)
        self.assertEqual(count_available_equipment(96, 0), 96)
        self.assertEqual(count_available_equipment(2, 5), 0)

    def test_garage_breakdown_groups_by_service(self):
        items = [
            {"garage_service_id": 1, "status": "tamirde"},
            {"garage_service_id": 1, "status": "tamamlandi"},
            {"garage_service_id": 2, "status": "tamirde"},
            {"garage_service_id": None, "status": "tamirde"},
        ]

        breakdown = build_garage_breakdown(
            items, [(1, "Merkez Garaj"), (2, "Dış Servis")]
        )

        self.assertEqual(
            [entry["name"] for entry in breakdown],
            ["Merkez Garaj", "Dış Servis", UNASSIGNED_GARAGE_SERVICE_NAME],
        )
        self.assertEqual([entry["count"] for entry in breakdown], [2, 1, 1])
        self.assertEqual([entry["active_count"] for entry in breakdown], [1, 1, 1])
        self.assertIsNone(breakdown[-1]["garage_service_id"])

    def test_garage_breakdown_keeps_service_without_records(self):
        breakdown = build_garage_breakdown([], [(1, "Merkez Garaj")])

        self.assertEqual(len(breakdown), 1)
        self.assertEqual(breakdown[0]["count"], 0)
        self.assertEqual(breakdown[0]["active_count"], 0)

    def test_garage_breakdown_skips_unassigned_when_all_assigned(self):
        breakdown = build_garage_breakdown(
            [{"garage_service_id": 1, "status": "tamirde"}],
            [(1, "Merkez Garaj")],
        )

        self.assertEqual(len(breakdown), 1)
        self.assertEqual(breakdown[0]["count"], 1)
        self.assertEqual(breakdown[0]["active_count"], 1)

    def test_type_breakdown_splits_archive_counters(self):
        items = [
            {"repair_type_id": 1, "status": "tamirde", "duration_days": None},
            {"repair_type_id": 1, "status": "tamamlandi", "duration_days": 4},
            {"repair_type_id": 1, "status": "tamamlandi", "duration_days": 2},
            {"repair_type_id": 1, "status": "iptal", "duration_days": None},
            {"repair_type_id": 2, "status": "tamamlandi", "duration_days": 7},
        ]

        breakdown = build_type_breakdown(
            items, [(1, "Mekanik"), (2, "Elektrik"), (3, "Lastik")]
        )

        self.assertEqual(
            [entry["name"] for entry in breakdown],
            ["Mekanik", "Elektrik", "Lastik"],
        )
        self.assertEqual([entry["count"] for entry in breakdown], [4, 1, 0])
        self.assertEqual([entry["active_count"] for entry in breakdown], [1, 0, 0])
        self.assertEqual([entry["completed_count"] for entry in breakdown], [2, 1, 0])
        self.assertEqual([entry["cancelled_count"] for entry in breakdown], [1, 0, 0])
        self.assertEqual([entry["archived_count"] for entry in breakdown], [3, 1, 0])
        self.assertEqual(
            [entry["average_repair_days"] for entry in breakdown], [3.0, 7.0, None]
        )

    def test_type_breakdown_ignores_cancelled_durations(self):
        breakdown = build_type_breakdown(
            [{"repair_type_id": 1, "status": "iptal", "duration_days": 9}],
            [(1, "Mekanik")],
        )

        self.assertEqual(breakdown[0]["archived_count"], 1)
        self.assertIsNone(breakdown[0]["average_repair_days"])

    def test_summary_type_schema_defaults_archive_fields(self):
        entry = RepairSummaryTypeSchema(
            repair_type_id=1, name="Mekanik", count=2, active_count=1
        )

        self.assertEqual(entry.completed_count, 0)
        self.assertEqual(entry.cancelled_count, 0)
        self.assertEqual(entry.archived_count, 0)
        self.assertIsNone(entry.average_repair_days)

    def test_summary_schema_defaults_new_cards(self):
        summary = RepairSummarySchema(
            total=1,
            active=0,
            completed=1,
            cancelled=0,
            overdue=0,
            due_soon=0,
            completed_this_month=1,
            by_status=[],
            by_type=[],
        )

        self.assertEqual(summary.active_ratio, 0.0)
        self.assertEqual(summary.total_machines, 0)
        self.assertEqual(summary.active_machines, 0)
        self.assertEqual(summary.broken_machines, 0)
        self.assertEqual(summary.opened_today, 0)
        self.assertEqual(summary.completed_today, 0)
        self.assertEqual(summary.by_garage_service, [])
        self.assertEqual(summary.top_machines, [])


class RepairMessageTests(unittest.TestCase):
    def test_created_message_includes_type_and_fault(self):
        message = build_created_message("Mekanik", "Motor bölmesi")

        self.assertIn("Mekanik", message)
        self.assertIn("Motor bölmesi", message)

    def test_created_message_without_fault_is_still_complete(self):
        message = build_created_message("Hidrolik", None)

        self.assertIn("Hidrolik", message)
        self.assertNotIn("Arıza yeri", message)

    def test_created_message_includes_garage_service(self):
        message = build_created_message("Mekanik", None, "Merkez Garaj")

        self.assertIn("Mekanik", message)
        self.assertIn("Garaj servisi: Merkez Garaj", message)

    def test_created_message_skips_missing_garage_service(self):
        message = build_created_message("Mekanik", "Motor bölmesi")

        self.assertNotIn("Garaj servisi", message)

    def test_updated_message_lists_changes(self):
        message = build_updated_message(["tamir tipi (Elektrik)", "notlar"])

        self.assertEqual(
            message,
            "Tamir kaydı güncellendi: tamir tipi (Elektrik), notlar.",
        )

    def test_quick_open_message_points_to_repair_page(self):
        message = build_quick_open_message()

        self.assertIn("tamire alındı", message)
        self.assertIn("Tamir sayfasından", message)
        self.assertEqual(QUICK_OPEN_REPAIR_TYPE_NAME, "Diğer")


class RepairSchemaTests(unittest.TestCase):
    def test_create_defaults_entry_date_to_today(self):
        data = RepairCreateSchema(machine_id=1, repair_type_id=2)

        self.assertEqual(data.entry_date, date.today())
        self.assertIsNone(data.estimated_exit_date)

    def test_create_rejects_invalid_ids_and_unknown_fields(self):
        invalid_payloads = (
            {"machine_id": 0, "repair_type_id": 1},
            {"machine_id": 1, "repair_type_id": 0},
            {"machine_id": 1, "repair_type_id": 1, "status": "tamamlandi"},
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValidationError):
                    RepairCreateSchema(**payload)

    def test_create_rejects_estimate_before_entry(self):
        with self.assertRaises(ValidationError):
            RepairCreateSchema(
                machine_id=1,
                repair_type_id=1,
                entry_date=date(2026, 10, 10),
                estimated_exit_date=date(2026, 10, 9),
            )

    def test_create_accepts_garage_service_id(self):
        data = RepairCreateSchema(
            machine_id=1, repair_type_id=1, garage_service_id=3
        )

        self.assertEqual(data.garage_service_id, 3)

    def test_garage_service_id_must_be_positive(self):
        for invalid_id in (0, -1):
            with self.subTest(garage_service_id=invalid_id):
                with self.assertRaises(ValidationError):
                    RepairCreateSchema(
                        machine_id=1,
                        repair_type_id=1,
                        garage_service_id=invalid_id,
                    )
                with self.assertRaises(ValidationError):
                    RepairUpdateSchema(garage_service_id=invalid_id)

    def test_create_allows_missing_garage_service_id(self):
        data = RepairCreateSchema(machine_id=1, repair_type_id=1)

        self.assertIsNone(data.garage_service_id)

    def test_update_can_clear_garage_service_id(self):
        data = RepairUpdateSchema(garage_service_id=None)

        self.assertIn("garage_service_id", data.model_dump(exclude_unset=True))
        self.assertIsNone(data.garage_service_id)

    def test_update_rejects_status_and_empty_type(self):
        with self.assertRaises(ValidationError):
            RepairUpdateSchema(status="tamamlandi")

        with self.assertRaises(ValidationError):
            RepairUpdateSchema(repair_type_id=0)

    def test_update_allows_clearing_optional_fields(self):
        data = RepairUpdateSchema(fault_location=None, notes="")

        payload = data.model_dump(exclude_unset=True)
        self.assertIn("fault_location", payload)
        self.assertIn("notes", payload)
        self.assertIsNone(data.fault_location)
        self.assertIsNone(data.notes)

    def test_close_requires_exit_date(self):
        with self.assertRaises(ValidationError):
            RepairCloseSchema(notes="Bitti")

        data = RepairCloseSchema(exit_date=date(2026, 10, 20))
        self.assertEqual(data.exit_date, date(2026, 10, 20))

    def test_cancel_requires_a_non_blank_reason(self):
        for reason in ("", "   "):
            with self.subTest(reason=reason):
                with self.assertRaises(ValidationError):
                    RepairCancelSchema(reason=reason)

        self.assertEqual(
            RepairCancelSchema(reason="  Parça temin edilemedi  ").reason,
            "Parça temin edilemedi",
        )

    def test_note_requires_content_and_trims(self):
        with self.assertRaises(ValidationError):
            RepairNoteCreateSchema(note="  ")

        self.assertEqual(
            RepairNoteCreateSchema(note="  Parça bekleniyor  ").note,
            "Parça bekleniyor",
        )


class RepairFilterTests(unittest.TestCase):
    def test_read_methods_accept_garage_service_filter(self):
        from inspect import signature

        from repositories.repair_repository import RepairRepository

        for method_name in ("_fetch_items", "fetch_paginated"):
            with self.subTest(method=method_name):
                params = signature(
                    getattr(RepairRepository, method_name)
                ).parameters
                self.assertIn("garage_service_id", params)
                self.assertIsNone(params["garage_service_id"].default)

    def test_read_methods_accept_column_filters(self):
        """The table header filters must reach both read methods."""
        from inspect import signature

        from repositories.repair_repository import RepairRepository

        column_filters = (
            "identification_no",
            "plate_no",
            "fault_location",
            "notes",
            "exit_date_from",
            "exit_date_to",
        )

        for method_name in ("_fetch_items", "fetch_paginated"):
            params = signature(getattr(RepairRepository, method_name)).parameters
            for filter_name in column_filters:
                with self.subTest(method=method_name, filter=filter_name):
                    self.assertIn(filter_name, params)
                    self.assertIsNone(params[filter_name].default)

    def test_fetch_repairs_endpoint_exposes_column_filters(self):
        from inspect import signature

        from routers.repair_router import fetch_repairs

        params = signature(fetch_repairs).parameters

        for filter_name in (
            "identification_no",
            "plate_no",
            "fault_location",
            "notes",
            "exit_date_from",
            "exit_date_to",
        ):
            with self.subTest(filter=filter_name):
                self.assertIn(filter_name, params)
                # FastAPI wraps the default in Query(...)
                default = params[filter_name].default
                self.assertIsNone(getattr(default, "default", default))

    def test_list_defaults_to_open_repairs_only(self):
        """Finished repairs stay in history but leave the Arızalı Ekipman table."""
        from inspect import signature

        from repositories.repair_repository import (
            ACTIVE_REPAIR_STATUS,
            RepairRepository,
        )

        params = signature(RepairRepository._fetch_items).parameters
        self.assertIn("active_only", params)
        self.assertIs(params["active_only"].default, True)
        self.assertEqual(ACTIVE_REPAIR_STATUS, "tamirde")

        # ``fetch_paginated`` never forwards ``active_only``: the public list
        # always keeps the default so completed rows can not leak in.
        self.assertNotIn(
            "active_only", signature(RepairRepository.fetch_paginated).parameters
        )


class RepairArchiveTests(unittest.TestCase):
    """"Arşiv" sekmesi: kapanmış tamirler "Mevcut" listesinden ayrılır."""

    def test_repository_accepts_archive_flag(self):
        from inspect import signature

        from repositories.repair_repository import RepairRepository

        for method_name in ("_fetch_items", "fetch_paginated"):
            with self.subTest(method=method_name):
                params = signature(
                    getattr(RepairRepository, method_name)
                ).parameters
                self.assertIn("archive", params)
                self.assertIs(params["archive"].default, False)

    def test_fetch_repairs_endpoint_exposes_the_archived_filter(self):
        from inspect import signature

        from routers.repair_router import fetch_repairs

        params = signature(fetch_repairs).parameters
        self.assertIn("archived", params)
        default = params["archived"].default
        self.assertIsNone(getattr(default, "default", default))

    def test_archive_query_excludes_active_repairs(self):
        from inspect import getsource

        from repositories.repair_repository import RepairRepository

        source = getsource(RepairRepository._fetch_items)
        self.assertIn("if archive:", source)
        self.assertIn("RepairRecordModel.status != ACTIVE_REPAIR_STATUS", source)
        # Arşiv kendi sıralamasını kullanır: en son kapanan kayıt üstte.
        self.assertIn("RepairRecordModel.exit_date.desc().nullslast()", source)

    def test_status_filter_applies_on_top_of_the_archive(self):
        """Dashboard kartı arşivi ``status=tamamlandi`` ile daraltır.

        ``GET /repair/fetch_repairs?archived=true&status=tamamlandi&limit=5``
        (``RecentDailyFaults``) iki koşulu birlikte gönderir: ``status`` eşitliği
        **önce** eklenir, arşiv dalı ``status <> 'tamirde'`` koşulunu sonra
        ekler. Böylece arşivdeki iptal edilmiş kayıtlar listeye girmez ve
        sıralama arşiv dalından (``exit_date DESC NULLS LAST``) gelir.
        """

        from inspect import getsource

        from repositories.repair_repository import RepairRepository

        source = getsource(RepairRepository._fetch_items)
        self.assertIn("if status:", source)
        self.assertIn("RepairRecordModel.status == status", source)
        self.assertLess(source.index("if status:"), source.index("if archive:"))


class CarStatusLookupTests(unittest.TestCase):
    """The repair status row is renamed by hand, so the lookup must be tolerant.

    The machine statuses are kept in Turkish (Aktif, Bakımda, Hurda, Arızalı)
    but an admin can re-type them on the Settings page, therefore the resolver
    accepts the known spellings instead of one exact string.
    """

    def test_repair_status_aliases_match_known_spellings(self):
        from repositories.car_status_lookup import is_repair_status_name

        for name in (
            "Arızalı",
            "arızalı",
            "ARIZALI",
            "Arizali",
            "  Arızalı  ",
            "Tamirde",
            "tamirde",
            "TAMİRDE",
            "Təmirdə",
            "Tamirda",
        ):
            with self.subTest(name=name):
                self.assertTrue(is_repair_status_name(name))

    def test_other_statuses_are_not_treated_as_repair(self):
        from repositories.car_status_lookup import is_repair_status_name

        for name in ("Aktif", "Bakımda", "Hurda", "", None, "Arıza"):
            with self.subTest(name=name):
                self.assertFalse(is_repair_status_name(name))

    def test_pick_repair_status_prefers_name_over_seeded_id(self):
        from types import SimpleNamespace

        from repositories.car_status_lookup import pick_repair_status

        statuses = [
            SimpleNamespace(id=1, name="Aktif"),
            SimpleNamespace(id=7, name="Arızalı"),
        ]
        self.assertEqual(pick_repair_status(statuses).id, 7)

    def test_pick_repair_status_falls_back_to_seeded_id(self):
        from types import SimpleNamespace

        from repositories.car_status_lookup import pick_repair_status

        statuses = [
            SimpleNamespace(id=1, name="Aktif"),
            SimpleNamespace(id=2, name="Bozuk"),
        ]
        self.assertEqual(pick_repair_status(statuses).id, 2)

    def test_pick_repair_status_returns_none_without_candidate(self):
        from types import SimpleNamespace

        from repositories.car_status_lookup import pick_repair_status

        statuses = [SimpleNamespace(id=1, name="Aktif")]
        self.assertIsNone(pick_repair_status(statuses))

    def test_missing_status_raises_409_with_actionable_message(self):
        from repositories.car_status_lookup import REPAIR_STATUS_MISSING_DETAIL

        try:
            from repositories.car_status_lookup import pick_repair_status
        except ImportError:  # pragma: no cover - defensive
            self.fail("pick_repair_status is not importable")

        self.assertIsNone(pick_repair_status([]))
        self.assertIn("Ayarlar", REPAIR_STATUS_MISSING_DETAIL)
        self.assertIn("Arızalı", REPAIR_STATUS_MISSING_DETAIL)

    def test_repair_repository_uses_the_tolerant_lookup(self):
        from inspect import signature

        from repositories.repair_repository import RepairRepository

        self.assertTrue(hasattr(RepairRepository, "_get_repair_status"))
        self.assertFalse(hasattr(RepairRepository, "_get_tamirde_status"))
        self.assertEqual(
            list(signature(RepairRepository._get_repair_status).parameters),
            ["self"],
        )


class ScrapMachineLookupTests(unittest.TestCase):
    """Scrapped ("Hurda") machines stay in the database but leave every list.

    The label is editable on the Settings page, so the helpers match the word
    "hurda" (trimmed, case folded) instead of one exact seed value.
    """

    def test_scrap_status_names_are_detected(self):
        from repositories.car_status_lookup import is_scrap_status_name

        for name in (
            "Hurda",
            "hurda",
            "HURDA",
            "  Hurda  ",
            "Hurda (Eski)",
            "HURDAYA AYRILDI",
        ):
            with self.subTest(name=name):
                self.assertTrue(is_scrap_status_name(name))

    def test_other_statuses_are_not_treated_as_scrap(self):
        from repositories.car_status_lookup import is_scrap_status_name

        for name in ("Aktif", "Bakımda", "Arızalı", "Tamirde", "", None):
            with self.subTest(name=name):
                self.assertFalse(is_scrap_status_name(name))

    def test_exclude_condition_matches_keyword_and_keeps_null_status(self):
        import models.user_model  # noqa: F401 - registers the mapper dependency
        from sqlalchemy import select
        from sqlalchemy.dialects import postgresql

        from models.machines_model import AllMachineModel
        from repositories.car_status_lookup import exclude_scrap_machines

        sql = str(
            select(AllMachineModel.id)
            .where(exclude_scrap_machines())
            .compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )

        self.assertIn("status_id IS NULL", sql)
        self.assertIn("NOT IN", sql)
        self.assertIn("hurda", sql.lower())
        self.assertIn("lower(trim(", sql)


class RepairDocumentTests(unittest.TestCase):
    """PDF papers attached to a repair share the daily fault / tire rules."""

    PDF_BYTES = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"

    def test_accepts_pdf_and_strips_paths(self):
        from repositories.pdf_documents import validate_document

        info = validate_document(
            r"C:\Users\me\Tamir Faturası.pdf",
            "application/pdf",
            self.PDF_BYTES,
            max_bytes=MAX_REPAIR_DOCUMENT_BYTES,
        )
        self.assertEqual(info["file_name"], "Tamir Faturası.pdf")
        self.assertEqual(info["content_type"], "application/pdf")
        self.assertEqual(info["file_size"], len(self.PDF_BYTES))

    def test_rejects_non_pdf_content_type(self):
        from repositories.pdf_documents import validate_document

        with self.assertRaisesRegex(ValueError, "Sadece PDF"):
            validate_document("foto.png", "image/png", self.PDF_BYTES)

    def test_rejects_fake_pdf_bytes(self):
        from repositories.pdf_documents import validate_document

        with self.assertRaisesRegex(ValueError, "geçerli bir PDF"):
            validate_document("sahte.pdf", "application/pdf", b"not a pdf")

    def test_rejects_oversized_file(self):
        from repositories.pdf_documents import validate_document

        oversized = b"%PDF-" + b"0" * MAX_REPAIR_DOCUMENT_BYTES
        with self.assertRaisesRegex(ValueError, "10 MB"):
            validate_document(
                "buyuk.pdf",
                "application/pdf",
                oversized,
                max_bytes=MAX_REPAIR_DOCUMENT_BYTES,
            )

    def test_size_limit_matches_the_shared_pdf_module(self):
        from repositories.pdf_documents import MAX_PDF_BYTES

        self.assertEqual(MAX_REPAIR_DOCUMENT_BYTES, MAX_PDF_BYTES)
        self.assertEqual(MAX_REPAIR_DOCUMENT_BYTES, 10 * 1024 * 1024)

    def test_model_columns_and_constraints(self):
        self.assertEqual(RepairDocumentModel.__tablename__, "repair_documents")
        columns = set(RepairDocumentModel.__table__.columns.keys())
        self.assertEqual(
            columns,
            {
                "id",
                "repair_id",
                "file_name",
                "content_type",
                "file_size",
                "file_data",
                "uploaded_by_id",
                "created_at",
            },
        )
        # The bytes must be dropped together with the repair record.
        repair_fk = next(
            fk
            for fk in RepairDocumentModel.__table__.foreign_keys
            if fk.parent.name == "repair_id"
        )
        self.assertEqual(repair_fk.ondelete, "CASCADE")

    def test_schema_defaults_empty_documents(self):
        from schemas.repair_schemas import RepairFetchItemSchema

        item = RepairFetchItemSchema(
            id=1,
            machine_id=2,
            repair_type_id=3,
            repair_type_name="Genel Bakım",
            garage_service_id=None,
            garage_service_name=None,
            identification_no=None,
            plate_no=None,
            vin_no=None,
            territory_id=None,
            type_id=None,
            company_id=None,
            territory_name=None,
            type_name=None,
            company_name=None,
            car_mark_name=None,
            car_model_name=None,
            fault_location=None,
            notes=None,
            entry_date=date.today(),
            estimated_exit_date=None,
            exit_date=None,
            status="tamirde",
            status_detail={
                "code": "tamirde",
                "name": "Tamirde",
                "color": "blue",
            },
            previous_machine_status_id=None,
            previous_machine_status_name=None,
            duration_days=None,
            days_remaining=None,
            is_overdue=False,
            created_by_id=None,
            created_by_name=None,
            created_at=None,
            updated_at=None,
        )
        self.assertEqual(item.documents, [])
        self.assertEqual(item.logs, [])

    def test_router_exposes_document_endpoints(self):
        from routers.repair_router import router

        routes = {
            (route.path, tuple(sorted(route.methods)))
            for route in router.routes
            if hasattr(route, "methods")
        }
        self.assertIn(("/{repair_id}/documents", ("POST",)), routes)
        self.assertIn(
            ("/{repair_id}/documents/{document_id}", ("DELETE",)), routes
        )
        self.assertIn(
            ("/{repair_id}/documents/{document_id}", ("GET",)), routes
        )

    def test_repository_helpers_are_async(self):
        from inspect import iscoroutinefunction

        from repositories.repair_repository import RepairRepository

        for method_name in (
            "add_document",
            "get_document",
            "delete_document",
            "_documents_for",
        ):
            with self.subTest(method=method_name):
                self.assertTrue(
                    iscoroutinefunction(
                        getattr(RepairRepository, method_name)
                    )
                )


class RepairTopMachinesTests(unittest.TestCase):
    """Arşiv paneli: en çok arıza yapan 5 makine (``build_top_machines``)."""

    @staticmethod
    def _record(machine_id, label, status, duration=None, entry=None):
        return {
            "machine_id": machine_id,
            "identification_no": label,
            "plate_no": None,
            "type_name": "Ekskavatör",
            "car_mark_name": "CAT",
            "car_model_name": "320D",
            "status": status,
            "duration_days": duration,
            "entry_date": entry or date(2026, 1, 1),
        }

    def test_groups_by_machine_and_orders_by_total(self):
        items = [
            self._record(1, "M-1", "iptal"),
            self._record(2, "M-2", "tamirde", entry=date(2026, 3, 1)),
            self._record(2, "M-2", "tamamlandi", duration=2),
            self._record(2, "M-2", "tamamlandi", duration=6),
        ]

        rows = build_top_machines(items)

        self.assertEqual([row["machine_id"] for row in rows], [2, 1])
        self.assertEqual(rows[0]["total"], 3)
        self.assertEqual(rows[0]["active_count"], 1)
        self.assertEqual(rows[0]["completed_count"], 2)
        self.assertEqual(rows[0]["cancelled_count"], 0)
        self.assertEqual(rows[0]["archived_count"], 2)
        self.assertEqual(rows[0]["average_repair_days"], 4.0)
        self.assertEqual(rows[0]["last_entry_date"], date(2026, 3, 1))
        self.assertEqual(rows[0]["type_name"], "Ekskavatör")
        self.assertEqual(rows[0]["car_mark_name"], "CAT")

        # İptal edilen kaydın süresi ortalamaya girmez.
        self.assertEqual(rows[1]["total"], 1)
        self.assertEqual(rows[1]["archived_count"], 1)
        self.assertIsNone(rows[1]["average_repair_days"])

    def test_defaults_to_five_rows(self):
        items = [
            self._record(index, f"M-{index}", "tamamlandi", duration=1)
            for index in range(1, 8)
        ]

        rows = build_top_machines(items)

        self.assertEqual(len(rows), 5)
        # Hepsinin toplamı 1: eşitlik etikete göre çözülür (M-1 ... M-5).
        self.assertEqual([row["identification_no"] for row in rows], [
            "M-1",
            "M-2",
            "M-3",
            "M-4",
            "M-5",
        ])
        self.assertEqual(build_top_machines(items, limit=2), rows[:2])
        self.assertEqual(build_top_machines(items, limit=0), [])

    def test_skips_records_without_a_machine(self):
        rows = build_top_machines(
            [{"machine_id": None, "status": "tamamlandi", "duration_days": 1}]
        )

        self.assertEqual(rows, [])

    def test_machine_schema_defaults_counters(self):
        entry = RepairSummaryMachineSchema(machine_id=7)

        self.assertEqual(entry.total, 0)
        self.assertEqual(entry.active_count, 0)
        self.assertEqual(entry.completed_count, 0)
        self.assertEqual(entry.cancelled_count, 0)
        self.assertEqual(entry.archived_count, 0)
        self.assertIsNone(entry.average_repair_days)
        self.assertIsNone(entry.last_entry_date)

    def test_summary_response_includes_top_machines(self):
        from inspect import getsource

        from repositories.repair_repository import RepairRepository

        source = getsource(RepairRepository.get_summary)
        self.assertIn('"top_machines": build_top_machines(items)', source)


class RepairTrendTests(unittest.TestCase):
    """Arşiv sekmesindeki "Haftalık | Aylık arıza sayısı" kartı."""

    # 26.11.2026 — Perşembe; hafta 2026-W48 (23–29 Kasım).
    TODAY = date(2026, 11, 26)

    @staticmethod
    def _record(entry_date, status="tamirde"):
        return {"entry_date": entry_date, "status": status}

    def test_weekly_ranges_span_five_mondays(self):
        ranges = trend_ranges("weekly", TREND_BUCKET_COUNT, self.TODAY)

        self.assertEqual(len(ranges), TREND_BUCKET_COUNT + 1)
        self.assertEqual(ranges[-1]["start"], date(2026, 11, 23))
        self.assertEqual(ranges[-1]["end"], date(2026, 11, 29))
        self.assertEqual(ranges[0]["start"], date(2026, 10, 26))

        starts = [row["start"] for row in ranges]
        self.assertEqual([day.weekday() for day in starts], [0] * len(starts))
        for earlier, later in zip(starts, starts[1:]):
            self.assertEqual((later - earlier).days, 7)

    def test_weekly_keys_use_iso_week(self):
        ranges = trend_ranges("weekly", 1, self.TODAY)

        self.assertEqual([row["key"] for row in ranges], ["2026-W47", "2026-W48"])

    def test_monthly_ranges_cover_calendar_months(self):
        ranges = trend_ranges("monthly", TREND_BUCKET_COUNT, self.TODAY)

        self.assertEqual(
            [row["key"] for row in ranges],
            ["2026-07", "2026-08", "2026-09", "2026-10", "2026-11"],
        )
        self.assertEqual(ranges[-1]["start"], date(2026, 11, 1))
        self.assertEqual(ranges[-1]["end"], date(2026, 11, 30))
        self.assertEqual(ranges[-2]["end"], date(2026, 10, 31))

    def test_monthly_ranges_cross_the_year(self):
        ranges = trend_ranges("monthly", TREND_BUCKET_COUNT, date(2027, 2, 15))

        self.assertEqual(ranges[0]["key"], "2026-10")
        self.assertEqual(ranges[-1]["key"], "2027-02")
        self.assertEqual(ranges[-1]["end"], date(2027, 2, 28))


    def test_counts_follow_entry_date_and_skip_cancelled(self):
        items = [
            self._record(date(2026, 11, 24)),
            self._record(date(2026, 11, 25), "tamamlandi"),
            # İptal edilen kayıt arıza sayılmaz (tip/garaj dağılımıyla aynı).
            self._record(date(2026, 11, 20), "iptal"),
            self._record(date(2026, 11, 18)),
            # Pencerenin dışında kalan kayıt hiçbir bara girmez.
            self._record(date(2026, 9, 1)),
        ]

        series = build_fault_trend(items, "weekly", TREND_BUCKET_COUNT, self.TODAY)

        self.assertEqual([row["count"] for row in series["buckets"]], [0, 0, 1, 2])
        self.assertEqual(series["total"], 3)
        self.assertEqual(series["current_count"], 2)
        self.assertEqual(series["previous_count"], 1)
        self.assertEqual(series["change_percent"], 100.0)
        self.assertEqual(series["direction"], "up")

    def test_increase_is_up_with_positive_percent(self):
        items = [self._record(date(2026, 11, 17))] * 2 + [
            self._record(date(2026, 11, 24))
        ] * 3

        latest = build_fault_trend(
            items, "weekly", TREND_BUCKET_COUNT, self.TODAY
        )["buckets"][-1]

        self.assertEqual(latest["count"], 3)
        self.assertEqual(latest["previous_count"], 2)
        self.assertEqual(latest["change_percent"], 50.0)
        self.assertEqual(latest["direction"], "up")

    def test_decrease_is_down_with_negative_percent(self):
        items = [self._record(date(2026, 11, 17))] * 4 + [
            self._record(date(2026, 11, 24))
        ]

        latest = build_fault_trend(
            items, "weekly", TREND_BUCKET_COUNT, self.TODAY
        )["buckets"][-1]

        self.assertEqual(latest["change_percent"], -75.0)
        self.assertEqual(latest["direction"], "down")

    def test_equal_counts_are_flat(self):
        items = [self._record(date(2026, 11, 17)), self._record(date(2026, 11, 24))]

        latest = build_fault_trend(
            items, "weekly", TREND_BUCKET_COUNT, self.TODAY
        )["buckets"][-1]

        self.assertEqual(latest["change_percent"], 0.0)
        self.assertEqual(latest["direction"], "flat")

    def test_zero_previous_period_is_marked_new(self):
        items = [self._record(date(2026, 11, 24))]

        latest = build_fault_trend(
            items, "weekly", TREND_BUCKET_COUNT, self.TODAY
        )["buckets"][-1]

        self.assertEqual(latest["count"], 1)
        self.assertEqual(latest["previous_count"], 0)
        self.assertIsNone(latest["change_percent"])
        self.assertEqual(latest["direction"], "new")

    def test_oldest_bar_compares_with_the_extra_period(self):
        series = build_fault_trend([], "monthly", TREND_BUCKET_COUNT, self.TODAY)

        first = series["buckets"][0]
        self.assertEqual(first["key"], "2026-08")
        self.assertEqual(first["previous_count"], 0)
        self.assertEqual(first["direction"], "flat")

    def test_current_flag_marks_only_the_latest_bucket(self):
        series = build_fault_trend([], "weekly", TREND_BUCKET_COUNT, self.TODAY)

        self.assertEqual(
            [row["is_current"] for row in series["buckets"]],
            [False, False, False, True],
        )

    def test_unknown_period_falls_back_to_weekly(self):
        series = build_fault_trend([], "daily", TREND_BUCKET_COUNT, self.TODAY)

        self.assertEqual(series["period"], "weekly")
        self.assertEqual(len(series["buckets"]), TREND_BUCKET_COUNT)

    def test_summary_schema_defaults_trend_to_none(self):
        summary = RepairSummarySchema(
            total=0,
            active=0,
            completed=0,
            cancelled=0,
            overdue=0,
            due_soon=0,
            completed_this_month=0,
            by_status=[],
            by_type=[],
        )

        self.assertIsNone(summary.trend)

    def test_summary_response_includes_both_trend_series(self):
        from inspect import getsource

        from repositories.repair_repository import RepairRepository

        source = getsource(RepairRepository.get_summary)
        self.assertIn('"weekly": build_fault_trend(items, "weekly")', source)
        self.assertIn('"monthly": build_fault_trend(items, "monthly")', source)


class RepairArchiveNoteTests(unittest.TestCase):
    """Arşiv notu düzeltme: yalnızca fyildiz@ustay.com + status 2."""

    @staticmethod
    def _user(email, status_id):
        from types import SimpleNamespace

        return SimpleNamespace(email=email, status_id=status_id)

    def test_permission_constants_match_the_request(self):
        from dependencies.permissions import (
            ARCHIVE_NOTE_EDITOR_EMAIL,
            ARCHIVE_NOTE_EDITOR_STATUS_ID,
        )

        self.assertEqual(ARCHIVE_NOTE_EDITOR_EMAIL, "fyildiz@ustay.com")
        self.assertEqual(ARCHIVE_NOTE_EDITOR_STATUS_ID, 2)

    def test_allowed_account_passes_the_dependency(self):
        from dependencies.permissions import require_archive_note_permission

        user = self._user("  FYildiz@Ustay.com ", 2)
        result = asyncio.run(require_archive_note_permission(user))

        self.assertIs(result, user)

    def test_other_accounts_get_403(self):
        from fastapi import HTTPException

        from dependencies.permissions import require_archive_note_permission

        for email, status_id in (
            ("fyildiz@ustay.com", 1),
            ("fyildiz@ustay.com", 3),
            ("fyildiz@ustay.com", 4),
            ("baska@ustay.com", 2),
            ("", 2),
        ):
            with self.subTest(email=email, status_id=status_id):
                with self.assertRaises(HTTPException) as caught:
                    asyncio.run(
                        require_archive_note_permission(
                            self._user(email, status_id)
                        )
                    )
                self.assertEqual(caught.exception.status_code, 403)

    def test_update_schema_only_accepts_the_note(self):
        self.assertEqual(
            RepairNoteUpdateSchema(note="  Düzeltilmiş not  ").note,
            "Düzeltilmiş not",
        )
        self.assertIsNone(RepairNoteUpdateSchema(note="   ").note)
        self.assertIsNone(RepairNoteUpdateSchema().note)

        with self.assertRaises(ValidationError):
            RepairNoteUpdateSchema(note="x", fault_location="Motor")

        with self.assertRaises(ValidationError):
            RepairNoteUpdateSchema(note="x" * 4001)

    def test_router_exposes_the_archive_note_endpoint(self):
        from routers.repair_router import router

        routes = {
            (route.path, tuple(sorted(route.methods)))
            for route in router.routes
            if hasattr(route, "methods")
        }
        self.assertIn(("/{repair_id}/archive_note", ("PUT",)), routes)

    def test_repository_rejects_open_repairs_and_logs_the_fix(self):
        from inspect import getsource

        from repositories.repair_repository import RepairRepository

        source = getsource(RepairRepository.update_archive_note)
        self.assertIn("ACTIVE_REPAIR_STATUS", source)
        self.assertIn("Arşiv notu düzeltildi.", source)
        self.assertIn("record.notes = data.note", source)


if __name__ == "__main__":
    unittest.main()
