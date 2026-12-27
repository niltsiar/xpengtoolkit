#!/usr/bin/env python3
"""Backfill from a Data Act ZIP: parsing, mapping, dedupe and provenance.

    python3 tests/test_cardata_import.py

The ZIP is synthetic but uses the real export's column names and units, so this
exercises the vendored parser end to end rather than mocking its output. The
rules pinned here are the ones a re-import or an overlapping ZIP would violate:
nothing after local recording starts, and a live rebuild never deletes it.
"""
from __future__ import annotations

import csv
import importlib.util
import io
import os
import pathlib
import sqlite3
import struct
import sys
import tempfile
import time
import tracemalloc
import types
import unittest
import zipfile
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG = _component.component_dir()
VIN = "L1NNSGHA3SB800783"
START = int(datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc).timestamp())


def _package() -> types.ModuleType:
    package = types.ModuleType("xpengtest")
    package.__path__ = []  # type: ignore[attr-defined]
    sys.modules["xpengtest"] = package
    for name in ("energy_guard", "cardata_store", "cardata_derive", "cardata_analytics"):
        spec = importlib.util.spec_from_file_location(
            f"xpengtest.{name}", PKG / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"xpengtest.{name}"] = module
        spec.loader.exec_module(module)
        setattr(package, name, module)
    export_dir = PKG / "cardata_export"
    spec = importlib.util.spec_from_file_location(
        "xpengtest.cardata_export",
        export_dir / "__init__.py",
        submodule_search_locations=[str(export_dir)],
    )
    export = importlib.util.module_from_spec(spec)
    sys.modules["xpengtest.cardata_export"] = export
    spec.loader.exec_module(export)
    setattr(package, "cardata_export", export)
    spec = importlib.util.spec_from_file_location(
        "xpengtest.cardata_evconduit", PKG / "cardata_evconduit.py"
    )
    evconduit = importlib.util.module_from_spec(spec)
    sys.modules["xpengtest.cardata_evconduit"] = evconduit
    spec.loader.exec_module(evconduit)
    setattr(package, "cardata_evconduit", evconduit)
    spec = importlib.util.spec_from_file_location(
        "xpengtest.cardata_gps", PKG / "cardata_gps.py"
    )
    gps_module = importlib.util.module_from_spec(spec)
    sys.modules["xpengtest.cardata_gps"] = gps_module
    spec.loader.exec_module(gps_module)
    setattr(package, "cardata_gps", gps_module)
    spec = importlib.util.spec_from_file_location(
        "xpengtest.cardata_importer", PKG / "cardata_importer.py"
    )
    importer = importlib.util.module_from_spec(spec)
    sys.modules["xpengtest.cardata_importer"] = importer
    spec.loader.exec_module(importer)
    setattr(package, "cardata_importer", importer)
    return package


package = _package()
store = package.cardata_store
importer = package.cardata_importer

POWER_HEADER = [
    "timer", "vin", "vmodel", "bms_battvolt", "bms_battcurr", "ldcu_chrgpwr",
    "ldcu_bms_soc_disp", "bms_batttempmax_gb", "bms_batttempmin_gb",
    "ldcu_dstbatdisp_dynamic",
]
OPERATION_HEADER = [
    "timer", "vin", "esp_vehspd", "cdcu_totalodometer", "ldcu_currentgearlev",
    "esp_vehlongaccel", "esp_vehlateralaccel", "eps_steeringangle",
]
STATUS_HEADER = [
    "timer", "vin", "ldcu_tpmsprfl", "ldcu_tpmsprfr", "ldcu_tpmsprrl",
    "ldcu_tpmsprrr",
]


def export_zip(second_car: str | None = None) -> bytes:
    """One 90-minute charge and one 20-minute drive, at the real 1 Hz.

    ``second_car`` charges and drives at the same times, one second later.
    """
    power = io.StringIO()
    writer = csv.writer(power)
    writer.writerow(POWER_HEADER)
    for offset in range(0, 5400, 5):  # charge 10:00-11:30 at 7 kW
        soc = 40 + 10 * offset / 5400
        writer.writerow([START + offset, VIN, "F30", 400, -18, 7.0,
                         round(soc, 1), 25, 24, 300])
    for offset in range(0, 1200, 5):  # drive 12:00-12:20, 15 A out of the pack
        writer.writerow([START + 7200 + offset, VIN, "F30", 400, 15, 0.0,
                         50, 25, 24, 250])
    if second_car:
        for offset in range(0, 5400, 5):
            writer.writerow([START + offset + 1, second_car, "F30", 400, -36, 14.0,
                             round(20 + 20 * offset / 5400, 1), 25, 24, 100])
        for offset in range(0, 1200, 5):
            writer.writerow([START + 7200 + offset + 1, second_car, "F30", 400, 60,
                             0.0, 40, 25, 24, 150])

    operation = io.StringIO()
    writer = csv.writer(operation)
    writer.writerow(OPERATION_HEADER)
    for offset in range(0, 1200, 5):
        writer.writerow([START + 7200 + offset, VIN, 50,
                         1000 + offset * 50 / 3600, 1, 1.5, -0.8, 30])
    if second_car:
        for offset in range(0, 1200, 5):
            writer.writerow([START + 7200 + offset + 1, second_car, 90,
                             9000 + offset * 90 / 3600, 1, 1.5, -0.8, 30])

    status = io.StringIO()
    writer = csv.writer(status)
    writer.writerow(STATUS_HEADER)
    for offset in range(0, 5400, 60):
        if second_car:
            writer.writerow([START + offset, second_car, 200, 201, 202, 203])
        writer.writerow([START + offset, VIN, 250, 251, 252, 253])

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("export_20261101_driving_power_energy_di.csv", power.getvalue())
        archive.writestr("export_20261101_driving_operation_di.csv", operation.getvalue())
        archive.writestr("export_20261101_driving_status_di.csv", status.getvalue())
    return buffer.getvalue()


class ImportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store_path = f"{self.tmp.name}/cardata.db"
        self.zip_path = f"{self.tmp.name}/export.zip"
        with open(self.zip_path, "wb") as handle:
            handle.write(export_zip())

    def tearDown(self):
        self.tmp.cleanup()

    def _rows(self):
        with store.opened(self.store_path) as conn:
            return (
                store.trips_between(conn, VIN, 0, 2**40),
                store.charges_between(conn, VIN, 0, 2**40),
            )

    def test_a_zip_becomes_trips_and_charges(self):
        result = importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        self.assertIsNone(result["error"])
        self.assertEqual(result["trips"], 1)
        self.assertEqual(result["charges"], 1)
        self.assertGreater(result["archive"], 100)
        trips, charges = self._rows()
        self.assertEqual(trips[0]["origin"], "export")
        self.assertAlmostEqual(trips[0]["max_long_accel"], 1.5, places=2)
        self.assertAlmostEqual(trips[0]["max_lateral_accel"], 0.8, places=2)
        self.assertEqual(trips[0]["max_steer_angle"], 30.0)
        self.assertAlmostEqual(charges[0]["pack_volt_min"], 400.0, places=0)
        self.assertGreater(charges[0]["energy_input_kwh"], 10.0)
        self.assertAlmostEqual(trips[0]["distance_km"], 16.6, places=1)
        self.assertAlmostEqual(trips[0]["energy_kwh"], 2.0, places=1)
        self.assertEqual(trips[0]["started_at"], START + 7200)
        self.assertEqual(charges[0]["origin"], "export")
        self.assertAlmostEqual(charges[0]["energy_kwh"], 10.8, places=1)
        self.assertEqual(charges[0]["is_dc"], 0)

    def test_an_export_of_two_cars_gives_only_the_rows_of_this_car(self):
        other = "L1NNSGHA0SB000000"
        stored = {}
        for second_car in (None, other):
            path = f"{self.tmp.name}/{second_car}.zip"
            with open(path, "wb") as handle:
                handle.write(export_zip(second_car))
            db = f"{self.tmp.name}/{second_car}.db"
            result = importer.import_zip(path, store_path=db, vin=VIN, tz=timezone.utc)
            self.assertIsNone(result["error"])
            with store.opened(db) as conn:
                samples = conn.execute(
                    "SELECT ts, dataset, data FROM export_samples ORDER BY dataset, ts"
                ).fetchall()
                stored[second_car] = (
                    store.trips_between(conn, VIN, 0, 2**40),
                    store.charges_between(conn, VIN, 0, 2**40),
                    [tuple(row) for row in samples],
                )
        self.assertEqual(stored[other], stored[None])

    def test_an_export_of_two_other_cars_is_refused(self):
        with open(self.zip_path, "wb") as handle:
            handle.write(export_zip("L1NNSGHA0SB000000"))
        result = importer.import_zip(
            self.zip_path, store_path=self.store_path, vin="L1NNSGHA0SB999999",
            tz=timezone.utc,
        )
        self.assertIn("2 cars", result["error"])
        with store.opened(self.store_path) as conn:
            for table in ("trips", "charges", "export_samples"):
                count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                self.assertEqual(count, 0, table)
            self.assertIn("2 cars", store.imports_recent(conn)[0]["error"])

    def test_an_export_of_one_other_car_is_refused(self):
        result = importer.import_zip(
            self.zip_path, store_path=self.store_path, vin="L1NNSGHA0SB999999",
            tz=timezone.utc,
        )
        self.assertIn("another car", result["error"])

    def test_an_export_with_a_masked_vin_is_taken_as_this_car(self):
        for masked in ("L1N****A3SB800783", "L1NXXXXA3SB800783", "L1NNSGHA3SB******", "DEMO"):
            self.assertTrue(package.cardata_export.parse.own_rows({masked}, VIN)(masked), masked)

    def test_an_import_unpacks_each_file_once(self):
        opened = []
        real_open = zipfile.ZipFile.open

        def counted(archive, member, *args, **kwargs):
            opened.append(getattr(member, "filename", member))
            return real_open(archive, member, *args, **kwargs)

        with mock.patch.object(zipfile.ZipFile, "open", counted):
            result = importer.import_zip(
                self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
            )
        self.assertIsNone(result["error"])
        self.assertEqual(len(opened), 3)
        self.assertEqual(len(set(opened)), 3)

    def test_rows_without_a_vin_do_not_take_the_energy_of_a_drive(self):
        with zipfile.ZipFile(self.zip_path) as archive:
            members = {name: archive.read(name).decode() for name in archive.namelist()}
        drive = [START + 7200 + offset for offset in range(300, 1200, 100)]
        with zipfile.ZipFile(self.zip_path, "w") as archive:
            for name, text in members.items():
                if "operation" in name:
                    for ts in drive:
                        text = text.replace(f"{ts},{VIN}", f"{ts},")
                archive.writestr(name, text)
        importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        trips, _ = self._rows()
        whole = next(trip for trip in trips if trip["started_at"] == START + 7200)
        self.assertAlmostEqual(whole["energy_kwh"], 2.0, places=1)

    def test_a_charge_keeps_its_curve(self):
        importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        _, charges = self._rows()
        with store.opened(self.store_path) as conn:
            curve = store.charge_points(conn, charges[0]["id"])
        self.assertGreater(len(curve), 2)
        self.assertTrue(all(point["power_kw"] is not None for point in curve))

    def test_day_rollups_include_the_backfill(self):
        importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        with store.opened(self.store_path) as conn:
            daily = store.daily_between(conn, VIN, "2026-11-01", "2026-11-01")
            self.assertGreater(store.export_sample_count(conn, VIN), 100)
        self.assertEqual(len(daily), 1)
        self.assertEqual(daily[0]["trips"], 1)
        self.assertEqual(daily[0]["charges"], 1)

    def test_reimporting_the_same_zip_is_idempotent(self):
        first = importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        second = importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        trips, charges = self._rows()
        self.assertEqual(len(trips), 1)
        self.assertEqual(len(charges), 1)
        self.assertIsNone(first.get("duplicate_of"))
        self.assertIsNotNone(second.get("duplicate_of"))
        with store.opened(self.store_path) as conn:
            self.assertEqual(len(store.imports_recent(conn)), 1)

    def test_the_imported_through_marker_moves_forward(self):
        importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        with store.opened(self.store_path) as conn:
            marker = store.imported_through(conn, VIN)
        self.assertIsNotNone(marker)
        self.assertGreaterEqual(marker, START + 7200)

    def test_trips_after_the_first_live_sample_are_skipped(self):
        result = importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN,
            tz=timezone.utc, live_since=START + 100,
        )
        self.assertEqual(result["trips"], 0)
        # A measured charge is better than the app's state of charge, even if
        # it overlaps live recording, so it is imported and supersedes.
        self.assertEqual(result["charges"], 1)

    def test_a_measured_export_charge_replaces_a_live_estimate(self):
        importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN,
            tz=timezone.utc, live_since=START + 100,
        )
        _, exports = self._rows()
        self.assertEqual(len(exports), 1)
        export = exports[0]
        with store.opened(self.store_path) as conn:
            live = dict(export)
            live.update(
                id="charge:" + VIN + ":" + str(export["started_at"]),
                started_at=export["started_at"] - 60,
                ended_at=export["ended_at"] + 30,
                energy_kwh=1.0,
                origin="live",
            )
            store.replace_charges(conn, VIN, 0, 2**40, [live], {})
            self.assertTrue(
                store.charge_superseded_by_export(live, [export])
            )
            kept, replaced = store.settle_export_charges(
                conn, VIN, [export], tolerance=120
            )
            self.assertEqual((len(kept), replaced), (1, 1))
            store.upsert_export_charges(conn, kept)
            self.assertIsNone(store.charge(conn, VIN, live["id"]))
            self.assertIsNotNone(store.charge(conn, VIN, export["id"]))

    def test_a_partial_export_does_not_supersede_a_longer_live_charge(self):
        with store.opened(self.store_path) as conn:
            live = {
                "started_at": START, "ended_at": START + 10800,
                "origin": "live",
            }
            export = {
                "started_at": START, "ended_at": START + 5400,
                "origin": "export",
            }
            self.assertFalse(store.charge_superseded_by_export(live, [export]))

    # The export's charge runs from START to START + 5395 and holds 10.8 kWh.

    def _live_charge(self, start, end, **fields):
        row = {
            key: None for key in (
                "soc_start", "soc_end", "range_start_km", "range_end_km",
                "peak_power_kw", "avg_power_kw", "odometer_km", "cost", "currency",
                "start_lat", "start_lon",
            )
        }
        row.update(
            id=f"charge:{VIN}:{start}", vin=VIN, started_at=start, ended_at=end,
            energy_kwh=9.0, duration_s=end - start, is_dc=0, estimated=0, **fields,
        )
        with store.opened(self.store_path) as conn:
            store.replace_charges(conn, VIN, 0, 2**40, [row], {})

    def _import(self, comment=b""):
        """Import the ZIP; another comment makes it another file."""
        with zipfile.ZipFile(self.zip_path, "a") as archive:
            archive.comment = comment
        return importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc,
            live_since=START - 86400,
        )

    def test_a_saved_cost_moves_to_the_measured_charge(self):
        self._live_charge(START - 60, START + 5430, cost=25.0, currency="EUR")
        self._import()
        for comment in (b"first", b"the next rolling export"):
            _, charges = self._rows()
            self.assertEqual(
                [(c["origin"], c["cost"], c["currency"]) for c in charges],
                [("export", 25.0, "EUR")],
            )
            self.assertEqual(self._import(comment)["charges"], 1)

    def test_a_polled_live_charge_that_starts_early_is_replaced(self):
        """Its start is the last parked sample, up to 15 minutes before the cable."""
        self._live_charge(START - 880, START + 5400)
        self._import()
        self.assertEqual([c["origin"] for c in self._rows()[1]], ["export"])

    def test_a_live_charge_the_export_covers_in_part_stays_alone(self):
        self._live_charge(START, START + 10800)
        result = self._import()
        self.assertEqual((result["charges"], result["skipped"]), (0, 2))
        self.assertEqual([c["origin"] for c in self._rows()[1]], ["live"])

    def test_two_measured_sessions_replace_the_live_one_that_joined_them(self):
        self._import()
        _, (first,) = self._rows()
        with store.opened(self.store_path) as conn:
            conn.execute("DELETE FROM charges")
        self._live_charge(START, START + 8040, cost=30.0, currency="EUR")
        rows = [
            dict(first, id=f"export:{at}", started_at=at, ended_at=at + 3600,
                 energy_kwh=energy, cost=None, currency=None)
            for at, energy in ((START, 5.0), (START + 4440, 10.0))
        ]
        with store.opened(self.store_path) as conn:
            kept, replaced = store.settle_export_charges(
                conn, VIN, rows, tolerance=120
            )
        self.assertEqual(replaced, 1)
        self.assertEqual([row["cost"] for row in kept], [10.0, 20.0])

    def test_an_export_cut_inside_a_charge_does_not_add_a_second_one(self):
        self._import()
        _, (full,) = self._rows()
        for start, end in ((START + 2700, START + 5395), (START, START + 2700)):
            cut = dict(full, id=f"export:{start}", started_at=start, ended_at=end)
            with self.subTest(start=start - START), store.opened(self.store_path) as conn:
                kept, _ = store.settle_export_charges(conn, VIN, [cut], tolerance=120)
                self.assertEqual(kept, [])
                # The other order: the cut one is stored, the whole one arrives.
                conn.execute("DELETE FROM charges")
                store.upsert_export_charges(conn, [cut])
                kept, _ = store.settle_export_charges(conn, VIN, [full], tolerance=120)
                store.upsert_export_charges(conn, kept)
            self.assertEqual([c["id"] for c in self._rows()[1]], [full["id"]])

    def test_a_live_rebuild_does_not_delete_backfilled_rows(self):
        importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        with store.opened(self.store_path) as conn:
            store.replace_trips(conn, VIN, 0, 2**40, [])
            store.replace_charges(conn, VIN, 0, 2**40, [])
        trips, charges = self._rows()
        self.assertEqual(len(trips), 1)
        self.assertEqual(len(charges), 1)

    def test_a_broken_file_is_recorded_not_raised(self):
        bad = f"{self.tmp.name}/bad.zip"
        with open(bad, "wb") as handle:
            handle.write(b"not a zip")
        result = importer.import_zip(
            bad, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )
        self.assertIsNotNone(result["error"])
        with store.opened(self.store_path) as conn:
            history = store.imports_recent(conn)
        self.assertEqual(len(history), 1)
        self.assertIsNotNone(history[0]["error"])

    def _error_of(self, data):
        with open(self.zip_path, "wb") as handle:
            handle.write(data)
        return importer.import_zip(
            self.zip_path, store_path=self.store_path, vin=VIN, tz=timezone.utc
        )["error"]

    def test_a_zip_that_unpacks_to_too_much_is_refused(self):
        with mock.patch.object(importer, "MAX_UNPACKED_BYTES", 10_000):
            self.assertIn("unpacks to", self._error_of(export_zip()))
        self.assertEqual(self._rows(), ([], []))

    def test_a_member_longer_than_its_header_says_is_refused(self):
        data = export_zip()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            sizes = [info.file_size for info in archive.infolist()]
        for size in sizes:
            data = data.replace(struct.pack("<L", size), struct.pack("<L", 2000))
        self.assertIn("CRC", self._error_of(data))
        self.assertEqual(self._rows(), ([], []))

    def test_a_line_without_end_does_not_fill_the_memory(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("export_driving_power_energy_di.csv", b"1" * (32 << 20))
        tracemalloc.start()
        try:
            error = self._error_of(buffer.getvalue())
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertIn("field larger", error)
        self.assertLess(peak, 16 << 20)

    def test_the_archive_rows_are_streamed(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for part, vin in enumerate((VIN, "DAMAGED")):
                archive.writestr(
                    f"export_driving_status_{part}.csv", f"timer,vin\n{START},{vin}\n"
                )
        damaged = buffer.getvalue().replace(b"DAMAGED", b"damaged")
        with zipfile.ZipFile(io.BytesIO(damaged)) as archive:
            rows = package.cardata_export.iter_archive_samples(archive)
            self.assertEqual(next(rows)[:2], ("status", START))
            with self.assertRaises(zipfile.BadZipFile):
                next(rows)


class ExportDateTest(unittest.TestCase):
    def test_daily_and_monthly_names(self):
        self.assertEqual(
            importer.export_date("2026-11-10-1418-47b04a03.zip", timezone.utc).isoformat(),
            "2026-11-10",
        )
        self.assertEqual(
            importer.export_date("2026-10.zip", timezone.utc).isoformat(),
            "2026-10-31",
        )
        self.assertIsNone(importer.export_date("archive.zip", timezone.utc))


class CoverageTest(unittest.TestCase):
    def test_a_window_with_most_days_archived_is_covered(self):
        from datetime import date

        with tempfile.TemporaryDirectory() as tmp:
            store_path = f"{tmp}/cardata.db"
            with store.opened(store_path) as conn:
                for offset in range(25):
                    ts = int(
                        datetime(2026, 11, 1, 12, tzinfo=timezone.utc).timestamp()
                    ) - offset * 86400
                    store.insert_export_samples(
                        conn, [(VIN, ts, "power", "{}")]
                    )
            runner = importer.CardataImporter(
                store_path=store_path, vin=VIN, directory=tmp, tz=timezone.utc
            )
            with store.opened(store_path) as conn:
                self.assertTrue(runner._window_covered(conn, date(2026, 11, 1)))
            with store.opened(store_path) as conn:
                self.assertFalse(runner._window_covered(conn, date(2026, 12, 20)))


class WatcherTest(unittest.TestCase):
    def test_a_zip_dropped_in_the_folder_is_imported(self):
        import shutil
        import time

        with tempfile.TemporaryDirectory() as tmp:
            store_path = f"{tmp}/cardata.db"
            watch = f"{tmp}/incoming"
            os.makedirs(watch)
            source = f"{tmp}/export.zip"
            with open(source, "wb") as handle:
                handle.write(export_zip())
            runner = importer.CardataImporter(
                store_path=store_path, vin=VIN, directory=watch, tz=timezone.utc
            )
            runner.start()
            try:
                shutil.copy(source, os.path.join(watch, "export.zip"))
                runner.request_scan()
                # The move to imported/ comes after the trips are written.
                imported = os.path.join(watch, "imported", "export.zip")
                deadline = time.time() + 10
                while time.time() < deadline and not os.path.isfile(imported):
                    time.sleep(0.2)
                self.assertTrue(os.path.isfile(imported))
                with store.opened(store_path) as conn:
                    trips = store.trips_between(conn, VIN, 0, 2**40)
                self.assertEqual(len(trips), 1)
                stats = runner.stats
                self.assertEqual(stats["imports"], 1)
                self.assertEqual(len(stats["history"]), 1)
            finally:
                runner.stop()


class InterruptedImportTest(unittest.TestCase):
    """A dated export whose archive part stops after its first rows are stored."""

    NAME = "2026-11-30-1418-47b04a03.zip"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def _folder(self, name):
        """A new store and watched folder, with a month of 30 drives in it."""
        root = f"{self.tmp}/{name}"
        os.makedirs(f"{root}/in")
        power, operation = io.StringIO(), io.StringIO()
        power_rows, operation_rows = csv.writer(power), csv.writer(operation)
        power_rows.writerow(POWER_HEADER)
        operation_rows.writerow(OPERATION_HEADER)
        for day in range(30):
            for offset in range(0, 1200, 10):
                ts = START + day * 86400 + offset
                power_rows.writerow([ts, VIN, "F30", 400, 15, 0.0, 50, 25, 24, 250])
                operation_rows.writerow([ts, VIN, 50, 1000 + day * 20 + offset / 72,
                                         1, 1.5, -0.8, 30])
            for minute in range(60, 120):  # parked, only for the archive
                power_rows.writerow([START + day * 86400 + minute * 60, VIN, "F30",
                                     400, 0, 0.0, 50, 25, 24, 250])
        path = f"{root}/in/{self.NAME}"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("export_20261130_driving_power_energy_di.csv", power.getvalue())
            archive.writestr("export_20261130_driving_operation_di.csv", operation.getvalue())
        return root, path

    def _scan(self, root):
        """What one start of Home Assistant does with the folder."""
        runner = importer.CardataImporter(
            store_path=f"{root}/cardata.db", vin=VIN, directory=f"{root}/in", tz=timezone.utc
        )
        runner._queue_next()
        if not runner._queue.empty():
            runner._process(runner._queue.get())
        return runner

    def _content(self, root):
        with store.opened(f"{root}/cardata.db") as conn:
            return {
                "archive": store.export_sample_count(conn, VIN),
                "days": conn.execute("SELECT COUNT(*) FROM daily").fetchone()[0],
                "history": [(row["filename"], row["error"])
                            for row in store.imports_recent(conn)],
            }

    def _stop_in_the_archive(self, root, error):
        real, calls = store.insert_export_samples, []

        def insert(conn, rows):
            calls.append(rows)
            if len(calls) == 2:
                raise error
            return real(conn, rows)

        with mock.patch.object(store, "insert_export_samples", insert):
            return self._scan(root)

    def test_it_is_imported_again_after_a_restart(self):
        whole, _ = self._folder("whole")
        self._scan(whole)
        root, path = self._folder("stopped")
        with self.assertRaises(KeyboardInterrupt):
            self._stop_in_the_archive(root, KeyboardInterrupt())
        self.assertTrue(os.path.isfile(path))

        self._scan(root)

        self.assertEqual(self._content(root), self._content(whole))
        self.assertTrue(os.path.isfile(f"{root}/in/imported/{self.NAME}"))

    def test_a_new_download_of_a_failed_export_is_imported(self):
        whole, _ = self._folder("whole")
        self._scan(whole)
        root, path = self._folder("failed")
        self._stop_in_the_archive(root, sqlite3.OperationalError("disk I/O error"))
        failed = f"{root}/in/failed/{self.NAME}"
        self.assertTrue(os.path.isfile(failed))
        again = "2026-12-01-0900-5c1d2e3f.zip"
        os.replace(failed, f"{root}/in/{again}")

        self._scan(root)

        self.assertTrue(os.path.isfile(f"{root}/in/imported/{again}"))
        for part in ("archive", "days"):
            self.assertEqual(self._content(root)[part], self._content(whole)[part])

    def test_a_finished_import_still_covers_the_same_window(self):
        root, path = self._folder("whole")
        self._scan(root)
        os.replace(f"{root}/in/imported/{self.NAME}", path)

        self._scan(root)

        self.assertTrue(os.path.isfile(f"{root}/in/covered/{self.NAME}"))


class SharedFolderTest(unittest.TestCase):
    """Two cars watch one folder, which is the default for each entry."""

    OTHER = "L1NNSGHA0SB000000"

    def _import(self, data, prepare=lambda watch: None):
        import time

        tmp = self.enterContext(tempfile.TemporaryDirectory())
        watch = f"{tmp}/incoming"
        os.makedirs(watch)
        prepare(watch)
        with open(f"{watch}/export.zip", "wb") as handle:
            handle.write(data)
        runners = [
            importer.CardataImporter(
                store_path=f"{tmp}/{vin}.db", vin=vin, directory=watch, tz=timezone.utc
            )
            for vin in (VIN, self.OTHER)
        ]
        for runner in runners:
            runner.start()
        try:
            deadline = time.time() + 20
            while time.time() < deadline and os.path.isfile(f"{watch}/export.zip"):
                time.sleep(0.1)
        finally:
            for runner in runners:
                runner.stop()
        trips = []
        for runner in runners:
            with store.opened(runner.store_path) as conn:
                trips.append(len(store.trips_between(conn, runner.vin, 0, 2**40)))
        return trips, os.listdir(f"{watch}/imported")

    def test_each_car_gets_its_rows_of_one_export(self):
        self.assertEqual(self._import(export_zip(self.OTHER)), ([1, 1], ["export.zip"]))

    def test_an_export_of_one_car_reaches_that_car_only(self):
        self.assertEqual(self._import(export_zip()), ([1, 0], ["export.zip"]))

    def test_a_file_that_cannot_be_moved_is_not_read_without_a_pause(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/export.zip"
            with open(path, "wb") as handle:
                handle.write(export_zip())
            runner = importer.CardataImporter(
                store_path=f"{tmp}/cardata.db", vin=VIN, directory=tmp, tz=timezone.utc
            )
            with mock.patch.object(importer.shutil, "move", side_effect=OSError("read-only")):
                self.assertTrue(runner._process(path))
            self.assertFalse(runner._scan_requested)


class AFreshBrokenFileTest(unittest.TestCase):
    """A just-written ZIP that fails may still be arriving, so it stays in place."""

    #: The corrupt byte sits 200 bytes after this text: here in the power member,
    #: which the session parse reads.
    CORRUPT_AFTER = b"timer,vin"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store_path = f"{self.tmp.name}/cardata.db"
        self.watch = f"{self.tmp.name}/incoming"
        os.makedirs(self.watch)
        data = bytearray(export_zip())
        # One flipped byte in a stored member: still a zip, but its CRC fails.
        data[data.index(self.CORRUPT_AFTER) + 200] ^= 0x01
        self.path = os.path.join(self.watch, "export.zip")
        with open(self.path, "wb") as handle:
            handle.write(bytes(data))
        self.runner = importer.CardataImporter(
            store_path=self.store_path, vin=VIN, directory=self.watch, tz=timezone.utc
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _parses(self):
        with store.opened(self.store_path) as conn:
            return len(store.imports_recent(conn))

    def test_it_is_not_parsed_again_until_it_changes(self):
        self.runner._process(self.path)
        self.runner._process(self.path)
        self.assertEqual(self._parses(), 1)
        self.assertTrue(os.path.isfile(self.path))

        stat = os.stat(self.path)
        os.utime(self.path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        self.runner._process(self.path)
        self.assertEqual(self._parses(), 2)

    def test_it_goes_to_failed_unparsed_when_the_grace_ends_unchanged(self):
        from unittest import mock

        self.runner._process(self.path)
        with mock.patch.object(importer, "PARTIAL_FILE_GRACE_SECONDS", 0):
            self.runner._process(self.path)
        self.assertEqual(self._parses(), 1)
        self.assertTrue(os.path.isfile(os.path.join(self.watch, "failed", "export.zip")))


class AFreshFileWithABrokenArchivePartTest(AFreshBrokenFileTest):
    """Sessions import, the archive pass fails: the file is held the same way."""

    CORRUPT_AFTER = b"timer,vin,ldcu"


class DefaultFolderTest(unittest.TestCase):
    """``/share`` outside a mount is the container's own layer: not backed up."""

    def _start(self, *, default, mounted=()):
        """Start with *mounted* (paths under the temp dir) as mount points."""
        from unittest import mock

        tmp = self.enterContext(tempfile.TemporaryDirectory())
        mounts = {f"{tmp}/{path}" for path in mounted}
        os.makedirs(f"{tmp}/db")
        runner = importer.CardataImporter(
            store_path=f"{tmp}/db/cardata.db", vin=VIN,
            directory=f"{tmp}/share/xpeng-data", tz=timezone.utc,
            directory_is_default=default,
        )
        with mock.patch.object(importer.os.path, "ismount", side_effect=mounts.__contains__):
            runner.start()
        runner.stop()
        return tmp, runner.directory

    def test_the_default_folder_moves_beside_the_database_without_a_mount(self):
        tmp, directory = self._start(default=True)
        self.assertEqual(directory, f"{tmp}/db/imports")

    def test_the_default_folder_is_used_on_a_mounted_share(self):
        tmp, directory = self._start(default=True, mounted=("share",))
        self.assertEqual(directory, f"{tmp}/share/xpeng-data")

    def test_the_default_folder_is_used_when_it_is_a_mount_itself(self):
        tmp, directory = self._start(default=True, mounted=("share/xpeng-data",))
        self.assertEqual(directory, f"{tmp}/share/xpeng-data")

    def test_a_folder_the_owner_set_waits_for_its_share(self):
        from unittest import mock

        tmp = self.enterContext(tempfile.TemporaryDirectory())
        os.makedirs(f"{tmp}/db")
        # A file where the mount point belongs: the folder cannot be made yet.
        with open(f"{tmp}/share", "w", encoding="utf-8"):
            pass
        watch = f"{tmp}/share/exports"
        runner = importer.CardataImporter(
            store_path=f"{tmp}/db/cardata.db", vin=VIN, directory=watch,
            tz=timezone.utc,
        )
        with mock.patch.object(importer, "DIRECTORY_RETRY_SECONDS", 0.05):
            with self.assertLogs(importer._LOGGER, "WARNING") as logs:
                runner.start()
                time.sleep(0.3)
            self.addCleanup(runner.stop)
            self.assertEqual(len(logs.output), 1)
            self.assertEqual(runner.directory, watch)
            self.assertFalse(os.path.exists(f"{tmp}/db/imports"))
            self.assertIn(watch, runner.stats["last_error"])
            os.unlink(f"{tmp}/share")
            deadline = time.time() + 10
            while not os.path.isdir(f"{watch}/imported") and time.time() < deadline:
                time.sleep(0.05)
            while runner.stats["last_error"] and time.time() < deadline:
                time.sleep(0.05)
        self.assertTrue(os.path.isdir(f"{watch}/imported"))
        self.assertIsNone(runner.stats["last_error"])

    def test_a_folder_the_owner_set_is_kept(self):
        tmp, directory = self._start(default=False)
        self.assertEqual(directory, f"{tmp}/share/xpeng-data")


class UploadLeftoversTest(unittest.TestCase):
    def test_start_removes_stale_upload_files_and_keeps_a_live_one(self):
        import time

        with tempfile.TemporaryDirectory() as tmp:
            uploads = os.path.join(tmp, "incoming", ".uploads")
            os.makedirs(uploads)
            stale = os.path.join(uploads, "1-1.part")
            live = os.path.join(uploads, "1-2.part")
            for path in (stale, live):
                with open(path, "wb") as handle:
                    handle.write(b"PK")
            old = time.time() - 2 * importer.PARTIAL_FILE_GRACE_SECONDS
            os.utime(stale, (old, old))
            runner = importer.CardataImporter(
                store_path=f"{tmp}/cardata.db", vin=VIN,
                directory=os.path.join(tmp, "incoming"), tz=timezone.utc,
            )
            runner.start()
            runner.stop()
            self.assertEqual(os.listdir(uploads), ["1-2.part"])

    @unittest.skipIf(os.geteuid() == 0, "root ignores mode bits")
    def test_start_makes_an_unwritable_uploads_folder_usable(self):
        # Upstream 0.7.x created .uploads with mode 0o001.
        with tempfile.TemporaryDirectory() as tmp:
            uploads = os.path.join(tmp, "incoming", ".uploads")
            os.makedirs(uploads)
            os.chmod(uploads, 0o001)
            runner = importer.CardataImporter(
                store_path=f"{tmp}/cardata.db", vin=VIN,
                directory=os.path.join(tmp, "incoming"), tz=timezone.utc,
            )
            try:
                runner.start()
                runner.stop()
                with open(os.path.join(uploads, "1-1.part"), "wb") as handle:
                    handle.write(b"PK")
            finally:
                os.chmod(uploads, 0o700)


class MigrationTest(unittest.TestCase):
    def test_a_version_one_database_gains_provenance_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/old.db"
            conn = sqlite3.connect(path)
            conn.executescript(
                """
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO meta VALUES ('schema_version', '1');
                CREATE TABLE trips (
                    id TEXT PRIMARY KEY, vin TEXT NOT NULL, started_at INTEGER NOT NULL,
                    ended_at INTEGER NOT NULL, distance_km REAL NOT NULL DEFAULT 0,
                    duration_s INTEGER NOT NULL DEFAULT 0, moving_s INTEGER NOT NULL DEFAULT 0,
                    energy_kwh REAL, soc_start REAL, soc_end REAL, odometer_start REAL,
                    odometer_end REAL, max_speed_kmh REAL, avg_speed_kmh REAL,
                    start_lat REAL, start_lon REAL, end_lat REAL, end_lon REAL,
                    points INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE charges (
                    id TEXT PRIMARY KEY, vin TEXT NOT NULL, started_at INTEGER NOT NULL,
                    ended_at INTEGER NOT NULL, energy_kwh REAL NOT NULL DEFAULT 0,
                    soc_start REAL, soc_end REAL, range_start_km REAL, range_end_km REAL,
                    peak_power_kw REAL, avg_power_kw REAL, duration_s INTEGER NOT NULL DEFAULT 0,
                    is_dc INTEGER NOT NULL DEFAULT 0, odometer_km REAL, cost REAL,
                    currency TEXT, start_lat REAL, start_lon REAL,
                    estimated INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            conn.execute(
                "INSERT INTO trips(id, vin, started_at, ended_at) VALUES('t', ?, 1, 2)",
                (VIN,),
            )
            conn.commit()
            conn.close()
            with store.opened(path) as conn:
                trip = conn.execute("SELECT origin, regen_kwh FROM trips").fetchone()
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(charges)")}
                version = conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()["value"]
                trip_columns = {
                    row["name"] for row in conn.execute("PRAGMA table_info(trips)")
                }
        self.assertEqual(trip["origin"], "live")
        self.assertIsNone(trip["regen_kwh"])
        self.assertIn("origin", columns)
        self.assertIn("pack_volt_min", columns)
        self.assertIn("track_source", trip_columns)
        self.assertEqual(version, str(store.SCHEMA_VERSION))


if __name__ == "__main__":
    unittest.main(verbosity=2)
