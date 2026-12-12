#!/usr/bin/env python3
"""The recorder end to end: coordinator frame -> queued -> SQLite row.

    python3 tests/test_cardata_recorder.py

No Home Assistant: the recorder only expects an object that runs executor jobs
and a coordinator that exposes ``data``/``last_data_timestamp`` and hands back a
listener. That is exactly the seam this test stands on, so the wiring - not the
SQL - is what is under test.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG = _component.component_dir()
VIN = "L1NNSGHA0SB000000"


def _package() -> types.ModuleType:
    package = types.ModuleType("xpengtest")
    package.__path__ = []  # type: ignore[attr-defined]
    sys.modules["xpengtest"] = package
    for name in ("cardata_store", "cardata_derive", "cardata_analytics"):
        spec = importlib.util.spec_from_file_location(
            f"xpengtest.{name}", PKG / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"xpengtest.{name}"] = module
        spec.loader.exec_module(module)
        setattr(package, name, module)
    spec = importlib.util.spec_from_file_location(
        "xpengtest.cardata_recorder", PKG / "cardata_recorder.py"
    )
    recorder_module = importlib.util.module_from_spec(spec)
    sys.modules["xpengtest.cardata_recorder"] = recorder_module
    spec.loader.exec_module(recorder_module)
    setattr(package, "cardata_recorder", recorder_module)
    return package


package = _package()
store = package.cardata_store
recorder_module = package.cardata_recorder


class FakeHass:
    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


class FakeCoordinator:
    def __init__(self):
        self.data = {}
        self.last_data_timestamp = None
        self._listeners = []

    def async_add_listener(self, callback):
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback)

    def push(self, data, *, age_seconds=0):
        self.data = data
        self.last_data_timestamp = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
        for callback in list(self._listeners):
            callback()


def frame(*, soc=60, odometer=12000.0, charging=False, power=0.0):
    return {
        "vin": VIN,
        "msg_content": {
            "instant": {
                "charge": {
                    "battery_soc": soc,
                    "charging_state": 2 if charging else 0,
                },
                "odometer": {"total_mileage": odometer},
            },
            "interval": {"charge": {"power": power}},
        },
    }


class RecorderTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = f"{self.tmp.name}/cardata.db"
        self.coordinator = FakeCoordinator()
        self.recorder = recorder_module.CardataRecorder(
            hass=FakeHass(),
            vin=VIN,
            coordinator=self.coordinator,
            store_path=self.path,
            capacity_kwh=87.5,
            timezone_obj=timezone.utc,
            rate=0.30,
            currency="AUD",
            name="G6",
        )
        await self.recorder.async_start()

    async def asyncTearDown(self):
        await self.recorder.async_stop()
        self.tmp.cleanup()

    def _rows(self):
        with store.opened(self.path) as conn:
            return store.samples_between(conn, VIN, 0, 2**40)

    async def test_each_activity_change_is_stored(self):
        self.coordinator.push(frame(soc=60))
        self.coordinator.push(frame(soc=60, charging=True, power=7.0))
        self.coordinator.push(frame(soc=61, charging=False))
        await self.recorder.async_stop()
        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["charging"] for row in rows], [0, 1, 0])

    async def test_repeated_frames_of_one_state_are_throttled(self):
        self.coordinator.push(frame(soc=60))
        self.coordinator.push(frame(soc=60))
        self.coordinator.push(frame(soc=60))
        await self.recorder.async_stop()
        self.assertEqual(len(self._rows()), 1)

    async def test_a_stale_frame_is_not_written(self):
        self.coordinator.push(frame(soc=70), age_seconds=2 * 24 * 3600)
        await self.recorder.async_stop()
        self.assertEqual(self._rows(), [])

    async def test_vehicle_identity_is_recorded(self):
        await self.recorder.async_stop()
        with store.opened(self.path) as conn:
            vehicle = store.get_vehicle(conn, VIN)
        self.assertEqual(vehicle["name"], "G6")
        self.assertEqual(vehicle["capacity_kwh"], 87.5)

    async def test_the_writer_flushes_what_is_still_queued(self):
        # No sleeping: the stop path must drain the queue itself.
        for soc in (60, 62, 64):
            self.coordinator.push(frame(soc=soc))
        await self.recorder.async_stop()
        self.assertEqual(len(self._rows()), 3)


def _sample(ts, *, speed=0.0, odometer=12000.0, soc=60.0, charging=False, power=0.0):
    return {
        "vin": VIN, "ts": ts, "soc": soc, "odometer_km": odometer,
        "speed_kmh": speed, "power_kw": power, "charging": 1 if charging else 0,
        "plugged": 1 if charging else 0, "shift": "D" if speed else "P",
        "source": "mqtt",
    }


class TheRebuildWindowEdge(unittest.TestCase):
    """The rolling rebuild window passes through every session three days later."""

    DRIVE_START = int(datetime(2026, 1, 5, 6, 0, tzinfo=timezone.utc).timestamp())
    CHARGE_START = DRIVE_START + 3600
    CHARGE_END = CHARGE_START + 2 * 3600

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = f"{self.tmp.name}/cardata.db"
        self.recorder = recorder_module.CardataRecorder(
            hass=FakeHass(), vin=VIN, coordinator=FakeCoordinator(),
            store_path=self.path, capacity_kwh=87.5, timezone_obj=timezone.utc,
        )

    def _insert(self, rows):
        with store.opened(self.path) as conn:
            store.insert_samples(conn, rows)

    def tearDown(self):
        self.tmp.cleanup()

    def _sessions(self):
        with store.opened(self.path) as conn:
            trips = store.trips_between(conn, VIN, 0, 2**40)
            charges = store.charges_between(conn, VIN, 0, 2**40)
            daily = store.daily_between(conn, VIN, "2026-01-05", "2026-01-05")
        return trips, charges, daily

    def test_a_drive_and_a_charge_stay_one_row_each_as_the_window_passes(self):
        # A 30 km drive at 30 s samples, then a 2 h 7 kW charge at 60 s samples.
        self._insert(
            [_sample(self.DRIVE_START + i * 30, speed=60.0, odometer=12000.0 + i * 0.5)
             for i in range(61)]
            + [_sample(self.CHARGE_START + i * 60, odometer=12030.0,
                       soc=16.0 + 16.0 * i / 120, charging=True, power=7.0)
               for i in range(121)]
        )
        window = recorder_module.REBUILD_DAYS * 86400
        self.recorder._rebuild(self.DRIVE_START - 600 + window)
        trips, charges, _daily = self._sessions()
        self.assertEqual(len(trips), 1)
        self.assertEqual(len(charges), 1)
        distance, energy = trips[0]["distance_km"], charges[0]["energy_kwh"]
        self.assertAlmostEqual(distance, 30.0)
        self.assertAlmostEqual(energy, 14.0, places=1)

        for start in range(self.DRIVE_START - 300, self.CHARGE_END + 900, 300):
            self.recorder._rebuild(start + window)
            trips, charges, daily = self._sessions()
            self.assertEqual(
                [(t["started_at"], t["distance_km"]) for t in trips],
                [(self.DRIVE_START, distance)], start,
            )
            self.assertEqual(
                [(c["started_at"], c["energy_kwh"]) for c in charges],
                [(self.CHARGE_START, energy)], start,
            )
            self.assertEqual(
                (daily[0]["trips"], daily[0]["charges"], daily[0]["distance_km"]),
                (1, 1, distance), start,
            )

    def test_a_charge_that_starts_inside_a_trip_keeps_the_trip_whole(self):
        # A short charging stop inside a drive, then a slow charge. The charge
        # runs across the trip's end, so the start moves back twice.
        self._insert(
            [_sample(self.DRIVE_START + i * 30, speed=60.0, odometer=12000.0 + i * 0.5)
             for i in range(41)]
            + [_sample(self.DRIVE_START + 1230 + i * 60, odometer=12020.0, soc=40.0 + i,
                       charging=True, power=50.0) for i in range(5)]
            + [_sample(self.DRIVE_START + 1530 + i * 30, speed=60.0,
                       odometer=12020.5 + i * 0.5, soc=44.0) for i in range(10)]
            + [_sample(self.DRIVE_START + 2500 + i * 700, odometer=12025.0, soc=45.0 + i,
                       charging=True, power=7.0) for i in range(10)]
        )
        window = recorder_module.REBUILD_DAYS * 86400
        for start in range(self.DRIVE_START - 300, self.DRIVE_START + 9200, 300):
            self.recorder._rebuild(start + window)
            trips, charges, _daily = self._sessions()
            self.assertEqual(
                [(t["started_at"], t["ended_at"]) for t in trips],
                [(self.DRIVE_START, self.DRIVE_START + 1800)], start,
            )
            self.assertEqual(
                [(c["started_at"], c["ended_at"]) for c in charges],
                [(self.DRIVE_START + 1230, self.DRIVE_START + 8800)], start,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
