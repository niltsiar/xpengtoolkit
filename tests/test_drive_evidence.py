#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The parked/moving verdict, and what counts as evidence of driving.

    python3 tests/test_drive_evidence.py
    python3 -m unittest discover -s tests -v

Why this exists. Issue #3 (capture of 2026-10-21): during a drive the
integration sent 45 minutes of passive queries and received only 309-byte
stubs, while the speed sensor and GPS tracker read `interval.drive.*` and the
classifier read `instant.drive.*`. The capture carried neither field, so it
could not say which one had decided the car was parked.

These tests pin the classifier's rules (they moved here from the coordinator,
unchanged, so they can be tested without Home Assistant) and the separate
question the escalation policy asks: was the car moving the last time it
reported? `parked is None` is not evidence of parking, and a positive
`interval` speed is evidence of driving even when the instant drive block is
missing - that same mismatch is what the capture could not resolve.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import logging
import pathlib
import sys
import unittest
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402
import _real_component as rc  # noqa: E402

COMPONENT = _component.component_dir()
_MODULE_PATH = _component.module_path("drive_evidence.py")
_spec = importlib.util.spec_from_file_location("drive_evidence_under_test", _MODULE_PATH)
assert _spec and _spec.loader
evidence = importlib.util.module_from_spec(_spec)
sys.modules["drive_evidence_under_test"] = evidence
_spec.loader.exec_module(evidence)


def _state(drive=None, *, interval=None):
    content = {"instant": {}}
    if drive is not None:
        content["instant"]["drive"] = drive
    if interval is not None:
        content["interval"] = {"drive": interval}
    return {"msg_content": content}


class TheVerdictRulesAreUnchanged(unittest.TestCase):
    """The rules that were inside XPengDataCoordinator.vehicle_parked."""

    def test_no_state_at_all_is_no_evidence(self):
        self.assertIsNone(evidence.view(None)["parked"])

    def test_a_missing_or_empty_drive_block_is_no_evidence(self):
        for state in (_state(), _state({})):
            self.assertIsNone(evidence.view(state)["parked"])

    def test_any_speed_above_zero_is_moving(self):
        self.assertFalse(evidence.view(_state({"speed": 20}))["parked"])
        self.assertFalse(evidence.view(_state({"speed": 0.5}))["parked"])
        self.assertFalse(evidence.view(_state({"speed": "20"}))["parked"])

    def test_speed_zero_falls_through_to_the_shift(self):
        self.assertTrue(evidence.view(_state({"speed": 0, "shift_state": "P"}))["parked"])
        self.assertFalse(evidence.view(_state({"speed": 0, "shift_state": "D"}))["parked"])

    def test_shift_strings(self):
        for shift, parked in (("P", True), ("p", True), (" P ", True),
                              ("D", False), ("R", False), ("N", False)):
            self.assertIs(
                evidence.view(_state({"shift_state": shift}))["parked"], parked, shift
            )

    def test_shift_codes(self):
        for shift, parked in ((3, True), (4, True), (5, False), (2, False)):
            self.assertIs(
                evidence.view(_state({"shift_state": shift}))["parked"], parked, shift
            )

    def test_a_missing_shift_is_no_evidence_not_parking(self):
        self.assertIsNone(evidence.view(_state({"speed": 0}))["parked"])

    def test_an_unreadable_shift_is_no_evidence(self):
        self.assertIsNone(evidence.view(_state({"shift_state": None}))["parked"])

    def test_an_unreadable_speed_still_falls_through(self):
        view = evidence.view(_state({"speed": "n/a", "shift_state": "P"}))
        self.assertTrue(view["parked"])

    def test_the_reason_is_recorded(self):
        self.assertIn("speed", evidence.view(_state({"speed": 20}))["reason"])
        self.assertIn("shift_state", evidence.view(_state({"shift_state": "P"}))["reason"])
        self.assertIn("no instant.drive", evidence.view(_state())["reason"])


class WhatCountsAsMotionEvidence(unittest.TestCase):
    """The question the escalation policy asks: was it moving when it stopped?"""

    def test_moving_when_the_instant_speed_says_so(self):
        self.assertTrue(evidence.view(_state({"speed": 30}))["moving"])

    def test_moving_when_the_shift_says_so(self):
        self.assertTrue(evidence.view(_state({"shift_state": "D"}))["moving"])

    def test_not_moving_when_parked(self):
        view = evidence.view(_state({"speed": 0, "shift_state": "P"}))
        self.assertFalse(view["moving"])

    def test_no_evidence_is_not_motion(self):
        self.assertFalse(evidence.view(_state())["moving"])

    def test_interval_speed_is_evidence_even_without_an_instant_drive_block(self):
        """The issue #3 shape: classifier has nothing, the car's speed field says 30."""
        view = evidence.view(_state(interval={"speed": 30}))
        self.assertIsNone(view["parked"])
        self.assertTrue(view["moving"])

    def test_interval_speed_of_zero_is_not_motion(self):
        view = evidence.view(_state(interval={"speed": 0}))
        self.assertFalse(view["moving"])

    def test_a_string_interval_speed_is_read(self):
        self.assertTrue(evidence.view(_state(interval={"speed": "30.5"}))["moving"])

    def test_motion_wins_over_a_contradictory_parked_verdict(self):
        view = evidence.view(_state({"shift_state": "P"}, interval={"speed": 12}))
        self.assertTrue(view["parked"])
        self.assertTrue(view["moving"])


class GpsIsReportedByPresenceOnly(unittest.TestCase):
    def test_coordinates_come_from_the_interval_block(self):
        view = evidence.view(_state(interval={"latitude": -32.0, "longitude": 152.0}))
        self.assertEqual(view["gps"], (-32.0, 152.0))

    def test_half_a_position_is_not_a_position(self):
        self.assertIsNone(evidence.view(_state(interval={"latitude": -32.0}))["gps"])

    def test_no_interval_block_means_no_position(self):
        self.assertIsNone(evidence.view(_state({"speed": 30}))["gps"])


class GpsFixValidity(unittest.TestCase):
    """`coordValid` says whether the coordinates are current - honour it."""

    def test_validity_encodings(self):
        cases = ((1, True), ("1", True), ("true", True), ("valid", True),
                 (0, False), ("0", False), ("false", False), ("", False))
        for value, expected in cases:
            with self.subTest(value=value):
                frame = _state(interval={"coordValid": value})
                self.assertIs(evidence.coord_valid(frame), expected)

    def test_a_missing_or_unreadable_flag_is_unknown(self):
        self.assertIsNone(evidence.coord_valid(_state(interval={"speed": 5})))
        self.assertIsNone(evidence.coord_valid(_state(interval={"coordValid": "maybe"})))
        self.assertIsNone(evidence.coord_valid(None))

    def test_the_view_carries_the_flag(self):
        self.assertIs(
            evidence.view(_state(interval={"coordValid": 0}))["coord_valid"], False
        )

    def test_zero_is_not_a_position(self):
        self.assertIsNone(
            evidence.position(_state(interval={"latitude": 0, "longitude": 0}))
        )
        self.assertEqual(
            evidence.position(_state(interval={"latitude": -32.1, "longitude": 152.5})),
            (-32.1, 152.5),
        )


class AnUnusableFixIsNotPublished(unittest.TestCase):
    """The G9 report: a car showing its old position as if it were current."""

    previous = _state(interval={"latitude": -32.07, "longitude": 152.48, "speed": 0})

    def test_an_invalid_frame_keeps_the_last_valid_position(self):
        frame = _state(
            interval={"coordValid": 0, "latitude": -33.0, "longitude": 151.0, "speed": 42}
        )
        repaired = evidence.with_previous_fix(frame, self.previous)
        drive = repaired["msg_content"]["interval"]["drive"]
        self.assertEqual((drive["latitude"], drive["longitude"]), (-32.07, 152.48))
        # The rest of the frame is untouched: only the position is held.
        self.assertEqual(drive["speed"], 42)

    def test_with_no_previous_fix_the_coordinates_are_dropped(self):
        frame = _state(interval={"coordValid": 0, "latitude": -33.0, "longitude": 151.0})
        repaired = evidence.with_previous_fix(frame, None)
        drive = repaired["msg_content"]["interval"]["drive"]
        self.assertNotIn("latitude", drive)
        self.assertNotIn("longitude", drive)

    def test_a_valid_frame_passes_through_untouched(self):
        frame = _state(interval={"coordValid": 1, "latitude": -33.0, "longitude": 151.0})
        self.assertIs(evidence.with_previous_fix(frame, self.previous), frame)

    def test_a_frame_that_never_mentions_validity_is_left_alone(self):
        frame = _state(interval={"latitude": -33.0, "longitude": 151.0})
        self.assertIs(evidence.with_previous_fix(frame, self.previous), frame)

    def test_zero_coordinates_carry_the_previous_fix(self):
        frame = _state(interval={"latitude": 0, "longitude": 0})
        repaired = evidence.with_previous_fix(frame, self.previous)
        drive = repaired["msg_content"]["interval"]["drive"]
        self.assertEqual((drive["latitude"], drive["longitude"]), (-32.07, 152.48))

    def test_a_frame_without_an_interval_block_is_left_alone(self):
        frame = {"msg_content": {"instant": {"drive": {"speed": 0}}}}
        self.assertIs(evidence.with_previous_fix(frame, self.previous), frame)


class TheFixTracker(unittest.TestCase):
    """Age is the whole point: a held position must not look fresh."""

    def test_a_valid_fix_records_position_and_time(self):
        tracker = evidence.FixTracker()
        tracker.observe(
            _state(interval={"coordValid": 1, "latitude": -32.1, "longitude": 152.5}),
            now=1000.0,
        )
        self.assertEqual(tracker.position, (-32.1, 152.5))
        self.assertIs(tracker.coord_valid, True)
        self.assertEqual(tracker.age_seconds(1060.0), 60.0)

    def test_an_invalid_frame_does_not_make_the_fix_younger(self):
        tracker = evidence.FixTracker()
        tracker.observe(
            _state(interval={"coordValid": 1, "latitude": -32.1, "longitude": 152.5}),
            now=1000.0,
        )
        tracker.observe(
            _state(interval={"coordValid": 0, "latitude": -32.1, "longitude": 152.5}),
            now=2000.0,
        )
        self.assertIs(tracker.coord_valid, False)
        self.assertEqual(tracker.age_seconds(2000.0), 1000.0)

    def test_a_restored_position_with_no_timestamp_has_no_age(self):
        tracker = evidence.FixTracker()
        tracker.observe(_state(interval={"latitude": -32.1, "longitude": 152.5}))
        self.assertEqual(tracker.position, (-32.1, 152.5))
        self.assertIsNone(tracker.age_seconds(2000.0))

    def test_a_frame_without_a_position_leaves_the_held_fix_alone(self):
        tracker = evidence.FixTracker()
        tracker.observe(
            _state(interval={"latitude": -32.1, "longitude": 152.5}), now=1000.0
        )
        tracker.observe(_state(interval={"speed": 72}), now=1001.0)
        self.assertEqual(tracker.position, (-32.1, 152.5))
        self.assertEqual(tracker.age_seconds(1100.0), 100.0)


class TheRestFallbackSaysTheCarMoved(unittest.TestCase):
    """Issue #3, 2026-10-23: REST odometer +67 km while the push fan-out wedged.

    The fallback merge is the only source that can say "the car is moving" when
    the state topic is silent, and the watchdog's bounded motion escalation is
    what turns that into one force-upload instead of 426 minutes (or a 12 h
    wait) of frozen telemetry.
    """

    NOW = 1795280294.0

    @staticmethod
    def _held(odometer=62234):
        return {"msg_content": {"instant": {"odometer": {"total_mileage": odometer}}}}

    @classmethod
    def _awake_widget(cls, odometer, age_seconds=60):
        """A widget whose ``timer`` (epoch milliseconds) is ``age_seconds`` old."""
        return {
            "odometer": {"total_mileage": odometer},
            "timer": int((cls.NOW - age_seconds) * 1000),
        }

    def test_an_odometer_ahead_of_the_held_state_is_evidence(self):
        is_moving, reason = evidence.rest_motion_evidence(
            self._awake_widget(62301), self._held(62234), now=self.NOW
        )
        self.assertTrue(is_moving)
        self.assertIn("67", reason)

    def test_the_timer_is_read_as_milliseconds(self):
        self.assertEqual(
            evidence.widget_timer_age({"timer": 1795280234000}, 1795280294.0), 60.0
        )
        # Read as seconds, this stamp would lie in the far future and look awake.
        widget = self._awake_widget(62301, age_seconds=600)
        self.assertEqual(
            evidence.rest_motion_evidence(widget, self._held(), now=self.NOW),
            (False, None),
        )

    def test_a_rise_with_a_timer_under_six_minutes_old_is_arming_evidence(self):
        limit = evidence.WIDGET_AWAKE_MAX_AGE_SECONDS
        self.assertEqual(limit, 360)
        for age in (0, 60, limit):
            with self.subTest(age=age):
                self.assertTrue(
                    evidence.rest_motion_evidence(
                        self._awake_widget(62301, age), self._held(), now=self.NOW
                    )[0]
                )

    def test_a_rise_with_a_timer_older_than_six_minutes_is_merge_only(self):
        stale = self._awake_widget(62301, age_seconds=361)
        no_timer = {"odometer": {"total_mileage": 62301}}
        for widget in (stale, no_timer):
            with self.subTest(widget=widget):
                with self.assertLogs(level="DEBUG") as logs:
                    result = evidence.rest_motion_evidence(
                        widget, self._held(), now=self.NOW
                    )
                self.assertEqual(result, (False, None))
                self.assertIn("car asleep", "\n".join(logs.output))

    def test_a_rise_on_a_sleeping_car_warns_once_per_ten_minutes(self):
        evidence._asleep_logged_at = 0.0
        widget = {"odometer": {"total_mileage": 62301}}
        levels = []
        for offset in (0, 60, 700):
            with self.assertLogs(level="DEBUG") as logs:
                evidence.rest_motion_evidence(
                    widget, self._held(), now=self.NOW + offset
                )
            levels.append(logs.records[0].levelname)
        self.assertEqual(levels, ["WARNING", "DEBUG", "WARNING"])

    def test_a_drive_state_needs_no_timer(self):
        self.assertTrue(
            evidence.rest_motion_evidence(
                {"drive": {"shift_state": 2}}, self._held(), now=self.NOW
            )[0]
        )

    def test_the_highest_odometer_known_is_the_baseline(self):
        widget = self._awake_widget(62301)
        self.assertFalse(
            evidence.rest_motion_evidence(
                widget, self._held(62234), max_odometer=62301, now=self.NOW
            )[0]
        )
        self.assertTrue(
            evidence.rest_motion_evidence(
                widget, None, max_odometer=62234, now=self.NOW
            )[0]
        )

    def test_an_equal_odometer_is_not_evidence(self):
        self.assertEqual(
            evidence.rest_motion_evidence(
                self._awake_widget(62234), self._held(62234), now=self.NOW
            ),
            (False, None),
        )

    def test_rounding_noise_is_not_evidence(self):
        self.assertFalse(
            evidence.rest_motion_evidence(
                self._awake_widget(62233.6), self._held(62234), now=self.NOW
            )[0]
        )

    def test_a_gear_that_is_not_park_is_evidence(self):
        for shift in (0, 1, 2, "D", "R", "N"):  # N, D, R ints and strings
            with self.subTest(shift=shift):
                is_moving, reason = evidence.rest_motion_evidence(
                    {"drive": {"shift_state": shift}}, self._held()
                )
                self.assertTrue(is_moving)
                self.assertIn("not P", reason)

    def test_park_is_not_evidence(self):
        for shift in (3, 4, "P", "p"):
            with self.subTest(shift=shift):
                self.assertEqual(
                    evidence.rest_motion_evidence(
                        {"drive": {"shift_state": shift}}, self._held()
                    ),
                    (False, None),
                )

    def test_vehicle_mode_driving_is_evidence(self):
        is_moving, reason = evidence.rest_motion_evidence(
            {"ext": {"vehicleMode": 2}}, self._held()
        )
        self.assertTrue(is_moving)
        self.assertIn("Driving", reason)

    def test_standby_is_not_evidence(self):
        """1 is Standby: the car is awake but parked, so the budget still applies."""
        self.assertEqual(
            evidence.rest_motion_evidence(
                {"ext": {"vehicleMode": 1}}, self._held()
            ),
            (False, None),
        )

    def test_missing_or_unreadable_snapshots_are_no_evidence(self):
        for widget in ({}, None, {"drive": {"shift_state": None}}, {"ext": {}}):
            with self.subTest(widget=widget):
                self.assertFalse(evidence.rest_motion_evidence(widget, self._held())[0])
        self.assertFalse(
            evidence.rest_motion_evidence(
                {"odometer": {"total_mileage": 62301}}, None
            )[0]
        )


def _stop_state(**sections):
    state = _state({"shift_state": 1, "speed": 0})
    state["msg_content"]["instant"].update(sections)
    return state


class StopHintsAreDiagnosticOnly(unittest.TestCase):
    def test_stop_hints_are_reported_without_changing_the_verdict(self):
        """A stop in D: the passenger door opens and the car unlocks."""
        state = _stop_state(
            door={"door_lock_source": 0, "passenger_door_ajar_st": 1},
            seat={"driver_seat_state": 1, "psngr_seat_occupancy_status": 2},
            power={"car_igon_state": 2},
        )
        view = evidence.view(state)
        self.assertIs(view["parked"], False)
        self.assertEqual(
            view["stop_hints"],
            {
                "door_lock_source": 0,
                "driver_seat_state": 1,
                "psngr_seat_occupancy_status": 2,
                "car_igon_state": 2,
            },
        )

    def test_absent_and_unsupported_hints_read_as_none(self):
        state = _stop_state(
            door={"door_lock_source": -1}, seat={"driver_seat_state": -1.0}
        )
        self.assertEqual(
            evidence.view(state)["stop_hints"],
            {name: None for name in evidence.STOP_HINT_FIELDS},
        )

    def test_a_state_without_any_block_has_empty_hints(self):
        self.assertEqual(
            set(evidence.view(None)["stop_hints"]), set(evidence.STOP_HINT_FIELDS)
        )

    def test_the_drive_evidence_log_line_carries_the_hints(self):
        tree = ast.parse((COMPONENT / "__init__.py").read_text(encoding="utf-8"))
        node = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_log_drive_evidence"
        )
        logger = logging.getLogger("drive_evidence_log_test")
        namespace = {"_LOGGER": logger, "Any": Any}
        exec(compile(ast.Module([node], []), "__init__.py", "exec"), namespace)
        view = evidence.view(
            _stop_state(door={"door_lock_source": 0}, power={"car_igon_state": 2})
        )
        with self.assertLogs(logger, level="DEBUG") as logs:
            namespace["_log_drive_evidence"](view, view, None)
        self.assertIn("stop_hints=", logs.output[0])
        self.assertIn("'door_lock_source': 0", logs.output[0])
        self.assertIn("'car_igon_state': 2", logs.output[0])


class TheIntegrationActuallyUsesIt(rc.CarCase):
    async def test_a_drive_moves_the_verdict_the_evidence_and_the_tracker(self):
        hass, data, client = await self.start()
        coordinator = data["coordinator"]
        tracker = importlib.import_module(
            "custom_components.xpeng.device_tracker").XPengDeviceTracker(coordinator)
        fix = {"latitude": 41.5, "longitude": -4.5, "coordValid": 1, "speed": 0}
        with self.assertLogs("custom_components.xpeng", "DEBUG") as logs:
            await self.push(client, **_state({"shift_state": 4}, interval=fix)["msg_content"])
            self.assertIs(coordinator.vehicle_parked, True)
            self.assertEqual(coordinator.last_motion_at, 0.0)
            coordinator.gps_fix.fixed_at -= 90
            # The car drives on without a current fix.
            lost = {"latitude": 1.0, "longitude": 2.0, "coordValid": 0, "speed": 40}
            await self.push(client, **_state({"shift_state": 1}, interval=lost)["msg_content"])
            self.later += 3600
            await rc.timer(hass, "_send_periodic_query")(None)
        self.assertIs(coordinator.vehicle_parked, False)
        self.assertGreater(coordinator.last_motion_at, 0.0)
        self.assertEqual((tracker.latitude, tracker.longitude), (41.5, -4.5))
        attributes = tracker.extra_state_attributes
        self.assertIs(attributes["coord_valid"], False)
        self.assertAlmostEqual(attributes["fix_age_s"], 3690, delta=5)
        text = "\n".join(logs.output)
        self.assertRegex(text, r"Drive evidence: parked=False .*coord_valid=False")
        self.assertIn("Periodic query: kind=", text)


class VehicleModeFollowsTheGear(unittest.TestCase):
    """``ext.vehicleMode`` comes only with a full state; the gear decides.

    2026-12-18 on a G6: two drives, shift_state P -> D -> P four times and GPS
    every 5 s, while Vehicle mode read "Standby" from 2026-12-12 throughout,
    because the drive partials carry ``instant.drive`` and no ``ext``.
    """

    @staticmethod
    def _state(mode=None, shift=None):
        instant = {}
        if mode is not None:
            instant["ext"] = {"vehicleMode": mode}
        if shift is not None:
            instant["drive"] = {"shift_state": shift}
        return {"msg_content": {"instant": instant}}

    def test_a_drive_merged_onto_a_standby_full_state_is_driving(self):
        for shift in ("D", "R", "N", 1, 2, 0):
            self.assertEqual(evidence.vehicle_mode(self._state(1, shift)), "Driving", shift)

    def test_back_in_p_after_a_held_driving_is_standby(self):
        for shift in ("P", 3, 4):
            self.assertEqual(evidence.vehicle_mode(self._state(2, shift)), "Standby", shift)

    def test_the_reported_mode_stands_when_the_gear_agrees_or_is_missing(self):
        self.assertEqual(evidence.vehicle_mode(self._state(0, "P")), "Parked")
        self.assertEqual(evidence.vehicle_mode(self._state(1, "P")), "Standby")
        self.assertEqual(evidence.vehicle_mode(self._state(2, "D")), "Driving")
        self.assertEqual(evidence.vehicle_mode(self._state(1)), "Standby")
        self.assertEqual(evidence.vehicle_mode(self._state(2)), "Driving")

    def test_nothing_readable_is_no_mode(self):
        self.assertIsNone(evidence.vehicle_mode(self._state()))
        self.assertIsNone(evidence.vehicle_mode(self._state(7, "P")))
        self.assertIsNone(evidence.vehicle_mode(self._state(None, "?")))
        self.assertIsNone(evidence.vehicle_mode(None))
        self.assertIsNone(evidence.vehicle_mode({}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
