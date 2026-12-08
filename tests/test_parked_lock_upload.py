#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One force-upload a few minutes after the car locks, while it is still awake.

Only a full frame carries ``instant.ext``, and a parked car does not send one on
its own, so a state that arms on lock (X-Guard) reaches Home Assistant only with
the next full frame: measured on a G6 on firmware 5.12, 12 h later. These run the real setup closures against
a real coordinator, so the lock arrives the way each source delivers it: a
pushed frame, the REST widget merge and the reply to a lock command.

    python3 tests/test_parked_lock_upload.py
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib
import logging
import pathlib
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402
import test_command_state_merge as _csm  # noqa: E402,F401
import test_energy_guard as _eg  # noqa: E402
from test_startup_watchdog import (  # noqa: E402
    SOURCE,
    WatchdogHarness,
    polling_sensors,
    watchdog_policy,
)

_component.assert_is_default_target()

door_guard = importlib.import_module("custom_components.xpeng.door_guard")
vehicle_capabilities = importlib.import_module(
    "custom_components.xpeng.vehicle_capabilities"
)

FUNCTIONS = (
    "_driver_lock",
    "_awake_since_lock",
    "_cancel_lock_settle",
    "_on_parked_lock_update",
    "_parked_lock_upload",
    "_parked_lock_give_up",
)
POLICY_NAMES = (
    "LOCK_SETTLE_DELAY_SECONDS",
    "LOCK_SETTLE_ANSWER_MARGIN_SECONDS",
    "lock_settle_step",
)
LOCKED, UNLOCKED = 1, 0
UPLOAD = ("command", "TESTVIN", 19, {"cmd_type": 2}, 2)


def _frame(lock, *, parked=True):
    """A pushed state with the driver lock in this frame's own door block."""
    state = _eg._state(49, parked=parked)
    state["msg_content"]["instant"]["door"] = {"driver_door_lock_st": lock}
    state["has_door_data"] = True
    return state


def _ago(seconds):
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


class ParkedLockHarness(WatchdogHarness):
    def setUp(self):
        # The coordinator stamps accepted frames with the real clock.
        self.NOW = time.time()

    def car(self, *, restored=False, parked_scan_interval=3600, **kwargs):
        ns, calls, clock = self.build(extra=FUNCTIONS, **kwargs)
        self.clock = clock
        policy = watchdog_policy()
        coord = _eg._coordinator_with(_frame(UNLOCKED))
        coord.state_is_restored = restored
        coord.door_data_timestamp = None
        coord.command_policy = ns["coordinator"].command_policy
        coord.set_poll_status = lambda **kw: self.poll.update(kw)

        def notify(data):
            coord.data = data
            ns["_on_parked_lock_update"]()

        coord.async_set_updated_data = notify
        self.timers = []

        def call_later(hass, delay, action):
            timer = {"delay": delay, "due": self.clock["now"] + delay,
                     "action": action, "live": True}
            self.timers.append(timer)
            return lambda: timer.update(live=False)

        ns.update(
            coordinator=coord,
            async_call_later=call_later,
            lock_is_locked=door_guard.lock_is_locked,
            from_coordinator=vehicle_capabilities.from_coordinator,
            lock_settle={"locked": None, "stamp": None, "waiting": False, "cancel": None},
            parked_scan_interval=parked_scan_interval,
            **{name: getattr(policy, name) for name in POLICY_NAMES},
        )
        self.ns, self.calls = ns, calls
        return coord

    def locked(self, **kwargs):
        """A car that locked while parked, then sent one more state."""
        coord = self.car(**kwargs)
        coord.set_vehicle_data(_frame(UNLOCKED))
        coord.set_vehicle_data(_frame(LOCKED))
        coord.set_vehicle_data(_frame(LOCKED))
        return coord

    def live_timers(self):
        return [t for t in self.timers if t["live"]]

    async def elapse(self, seconds):
        """Move the clock, running each timer at its due time, as HA would."""
        end = self.clock["now"] + seconds
        while due := [t for t in self.live_timers() if t["due"] <= end]:
            timer = min(due, key=lambda t: t["due"])
            self.clock["now"] = max(self.clock["now"], timer["due"])
            timer["live"] = False
            await timer["action"](None)
        self.clock["now"] = end

    def uploads(self):
        return [c for c in self.calls if c[0] == "command"]

    def queries(self):
        return [c for c in self.calls if c[0] == "query"]

    async def refused(self, cause):
        """Run the due upload and check it was refused for ``cause``."""
        with self.assertLogs("xpeng.test", level="WARNING") as logs:
            await self.elapse(180)
        text = " ".join(r.getMessage() for r in logs.records)
        self.assertIn(f"reason=parked_lock cause={cause}", text)
        self.assertEqual(self.uploads(), [])

    async def skipped_quietly(self, seconds, cause):
        """Run ``seconds`` of timers: nothing is sent and nothing warns."""
        with self.assertLogs("xpeng.test", level="DEBUG") as logs:
            await self.elapse(seconds)
        self.assertIn(
            f"reason=parked_lock cause={cause}",
            " ".join(r.getMessage() for r in logs.records),
        )
        self.assertFalse([r for r in logs.records if r.levelno >= logging.WARNING])
        self.assertEqual(self.uploads(), [])


class TheLockIsSeenFromEverySource(ParkedLockHarness):
    async def test_a_pushed_lock_asks_for_a_full_state_once_after_three_minutes(self):
        self.locked()
        self.assertEqual(
            [t["delay"] for t in self.timers], [180], "a repeated lock is not a new lock"
        )
        await self.elapse(179)
        self.assertEqual(self.uploads(), [])
        await self.elapse(1)
        self.assertEqual(self.uploads(), [UPLOAD])
        self.assertEqual(self.ns["watchdog_state"]["counts"], {"parked_lock": 1})
        saves = [c[1] for c in self.calls if c[0] == "save"]
        self.assertEqual(saves[-1]["counts"], {"parked_lock": 1}, "the cap survives a reload")

    async def test_a_lock_from_the_widget_merge_asks_too(self):
        coord = self.car()
        coord.set_vehicle_data(_frame(UNLOCKED))
        # Partials keep arriving, but neither energy nor the door block has.
        coord.last_energy_data_timestamp = _ago(3600)
        coord.door_data_timestamp = _ago(4 * 3600)
        coord.observe_widget_soc = lambda widget: None  # the drain estimate
        coord.xos_version = coord.vehicle_image_url = coord.vehicle_type_code = None
        coord.set_rest_data(
            {
                "widget_state": {
                    "odometer": {"total_mileage": 62234},
                    "charge": {"battery_soc": 49},
                    "door": {"driver_door_lock_st": LOCKED},
                }
            }
        )
        self.assertEqual(len(self.live_timers()), 1)
        coord.set_vehicle_data(_frame(LOCKED))
        await self.elapse(180)
        self.assertEqual(self.uploads(), [UPLOAD])

    async def test_a_lock_command_reply_asks_too(self):
        coord = self.car()
        coord.set_vehicle_data(_frame(UNLOCKED))
        coord.hass = SimpleNamespace(bus=SimpleNamespace(async_fire=lambda *args: None))
        coord.command_feedback_count = 0
        coord.command_feedbacks = []
        coord.listener_log = []
        coord.record_command_feedback(
            {
                "service_type": 9,
                "msg_type": 1,
                "code": 200,
                "message": "ok",
                "content": {"code": 200, "driver_door_lock_st": LOCKED},
            }
        )
        self.assertEqual(len(self.live_timers()), 1)
        coord.set_vehicle_data(_frame(LOCKED))
        await self.elapse(180)
        self.assertEqual(self.uploads(), [UPLOAD])


class TheCarMustProveItIsAwake(ParkedLockHarness):
    """Only a state accepted after the lock proves the car is awake.

    The lock frame stamps the data clock itself, and a parked car's widget
    frames do not stamp it at all: on a G6 on firmware 5.12 only the answers to
    the passive queries did. So without proof the upload asks once, passively.
    """

    def widget_lock(self, coord):
        coord.last_energy_data_timestamp = _ago(3600)
        coord.door_data_timestamp = _ago(4 * 3600)
        coord.observe_widget_soc = lambda widget: None  # the drain estimate
        coord.xos_version = coord.vehicle_image_url = coord.vehicle_type_code = None
        coord.set_rest_data(
            {
                "widget_state": {
                    "odometer": {"total_mileage": 62234},
                    "charge": {"battery_soc": 49},
                    "door": {"driver_door_lock_st": LOCKED},
                }
            }
        )

    async def test_without_proof_it_asks_once_passively_and_does_not_upload(self):
        coord = self.car()
        coord.set_vehicle_data(_frame(UNLOCKED))
        coord.set_vehicle_data(_frame(LOCKED))
        await self.elapse(180)
        self.assertEqual(len(self.queries()), 1)
        self.assertEqual(self.uploads(), [])

    async def test_the_answer_forty_minutes_later_sends_the_upload(self):
        coord = self.car()
        coord.set_vehicle_data(_frame(UNLOCKED))
        self.widget_lock(coord)
        await self.elapse(180)
        await self.elapse(40 * 60)
        self.assertEqual(self.uploads(), [])
        coord.set_vehicle_data(_frame(LOCKED))
        await self.elapse(0)
        self.assertEqual(self.uploads(), [UPLOAD])
        self.assertEqual(len(self.queries()), 1)

    async def test_an_answer_that_lands_while_the_query_is_sent_counts(self):
        coord = self.car()
        coord.set_vehicle_data(_frame(UNLOCKED))
        coord.set_vehicle_data(_frame(LOCKED))
        self.ns["mqtt_client"].send_query = (
            lambda *args: coord.set_vehicle_data(_frame(LOCKED))
        )
        await self.elapse(180)
        self.assertEqual(self.uploads(), [UPLOAD])

    async def test_a_car_that_only_answers_with_stubs_is_left_asleep(self):
        coord = self.car()
        coord.set_vehicle_data(_frame(UNLOCKED))
        self.widget_lock(coord)
        await self.elapse(180)
        await self.elapse(3600 + 300 - 1)
        self.assertEqual(len(self.live_timers()), 1, "still waiting")
        await self.skipped_quietly(1, "asleep")
        self.assertEqual(self.live_timers(), [])
        coord.set_vehicle_data(_frame(LOCKED))
        await self.elapse(0)
        self.assertEqual(self.uploads(), [], "an answer after the window is too late")

    async def test_the_window_follows_the_parked_query_interval(self):
        coord = self.car(parked_scan_interval=1800)
        coord.set_vehicle_data(_frame(UNLOCKED))
        coord.set_vehicle_data(_frame(LOCKED))
        await self.elapse(180)
        await self.elapse(35 * 60 - 1)
        self.assertEqual(len(self.live_timers()), 1)
        await self.skipped_quietly(1, "asleep")

    async def test_a_disconnected_client_does_not_query_but_still_waits(self):
        coord = self.car(connected=False)
        coord.set_vehicle_data(_frame(UNLOCKED))
        coord.set_vehicle_data(_frame(LOCKED))
        await self.elapse(180)
        self.assertEqual(self.queries(), [])
        self.ns["mqtt_client"].connected = True
        await self.elapse(30 * 60)
        coord.set_vehicle_data(_frame(LOCKED))
        await self.elapse(0)
        self.assertEqual(self.uploads(), [UPLOAD])

    async def test_an_unlock_while_waiting_ends_the_wait(self):
        coord = self.car()
        coord.set_vehicle_data(_frame(UNLOCKED))
        coord.set_vehicle_data(_frame(LOCKED))
        await self.elapse(180)
        coord.set_vehicle_data(_frame(UNLOCKED))
        coord.set_vehicle_data(_frame(LOCKED))
        coord.set_vehicle_data(_frame(LOCKED))
        await self.elapse(0)
        self.assertEqual(self.uploads(), [], "the new lock waits its own delay")
        await self.elapse(180)
        self.assertEqual(self.uploads(), [UPLOAD])


class TheTriggerIsTheLockItself(ParkedLockHarness):
    async def test_shifting_into_p_with_the_doors_already_locked_does_not_trigger(self):
        coord = self.car()
        coord.set_vehicle_data(_frame(LOCKED, parked=False))
        coord.set_vehicle_data(_frame(LOCKED))
        self.assertEqual(self.timers, [])

    async def test_an_unreadable_lock_keeps_the_pending_upload(self):
        coord = self.car()
        coord.set_vehicle_data(_frame(UNLOCKED))
        coord.set_vehicle_data(_frame(LOCKED))
        coord.set_vehicle_data(_frame(2))
        self.assertEqual(len(self.live_timers()), 1)
        await self.elapse(180)
        self.assertEqual(self.uploads(), [UPLOAD])

    async def test_an_unlock_before_the_delay_cancels_it_and_a_new_lock_restarts_it(self):
        coord = self.locked()
        coord.set_vehicle_data(_frame(UNLOCKED))
        self.assertEqual(self.live_timers(), [])
        await self.elapse(180)
        self.assertEqual(self.uploads(), [])
        coord.set_vehicle_data(_frame(LOCKED))
        coord.set_vehicle_data(_frame(LOCKED))
        self.assertEqual(len(self.live_timers()), 1)
        await self.elapse(180)
        self.assertEqual(self.uploads(), [UPLOAD])

    async def test_a_model_without_x_guard_is_not_scheduled(self):
        coord = self.car()
        coord.vehicle_hardware = {"AVM": False}
        coord.set_vehicle_data(_frame(UNLOCKED))
        with self.assertLogs("xpeng.test", level="DEBUG") as logs:
            coord.set_vehicle_data(_frame(LOCKED))
        self.assertIn("no X-Guard", logs.output[0])
        self.assertFalse([r for r in logs.records if r.levelno >= logging.INFO])
        self.assertEqual(self.timers, [])

    async def test_the_lock_and_a_cancel_are_logged(self):
        coord = self.car()
        coord.set_vehicle_data(_frame(UNLOCKED))
        with self.assertLogs("xpeng.test", level="INFO") as logs:
            coord.set_vehicle_data(_frame(LOCKED))
            coord.set_vehicle_data(_frame(UNLOCKED))
        self.assertEqual(len(logs.records), 2)
        self.assertIn("parked_lock force upload due in 180s", logs.output[0])
        self.assertIn("cancelled", logs.output[1])
        coord.set_vehicle_data(_frame(LOCKED))
        coord.set_vehicle_data(_frame(LOCKED))
        await self.elapse(180)
        with self.assertNoLogs("xpeng.test", level="INFO"):
            coord.set_vehicle_data(_frame(UNLOCKED))

    async def test_a_car_that_drives_off_locked_is_not_asked(self):
        coord = self.locked()
        coord.set_vehicle_data(_frame(LOCKED, parked=False))
        await self.skipped_quietly(180, "not_parked")

    async def test_a_restored_cache_is_not_the_state_before_the_lock(self):
        coord = self.car(restored=True)
        # The REST poll notifies while the cache from disk is still all we hold.
        coord.async_set_updated_data(coord.last_full_data)
        coord.set_vehicle_data(_frame(LOCKED))
        await self.elapse(180)
        self.assertEqual(self.timers, [])
        self.assertEqual(self.uploads(), [])

    async def test_the_entry_unload_cancels_a_pending_upload(self):
        self.assertIn(
            "entry.async_on_unload(coordinator.async_add_listener(_on_parked_lock_update))",
            SOURCE,
        )
        self.assertIn("entry.async_on_unload(_cancel_lock_settle)", SOURCE)
        self.locked()
        self.ns["_cancel_lock_settle"]()
        await self.elapse(600)
        self.assertEqual(self.uploads(), [])


class TheUploadIsRefused(ParkedLockHarness):
    async def test_an_unlock_that_lands_as_the_timer_fires_still_stops_it(self):
        """HA cannot cancel a job it has already queued, so the job checks the lock."""
        coord = self.locked()
        (timer,) = self.live_timers()
        timer["live"] = False  # HA has queued the job: a cancel no longer reaches it
        coord.set_vehicle_data(_frame(UNLOCKED))
        self.clock["now"] += 180
        with self.assertLogs("xpeng.test", level="WARNING") as logs:
            await timer["action"](None)
        self.assertIn("reason=parked_lock cause=unlocked", logs.output[0])
        self.assertEqual(self.uploads(), [])

    async def test_a_disconnected_client_sends_nothing(self):
        self.locked(connected=False)
        await self.refused("disconnected")
        self.assertEqual(self.queries(), [])

    async def test_waking_switched_off_sends_a_passive_query(self):
        self.locked(can_wake=False)
        await self.refused("can_wake")
        self.assertEqual(len(self.queries()), 1)

    async def test_the_ninth_lock_of_a_day_is_not_asked(self):
        self.locked(counts={"parked_lock": 8})
        await self.refused("cap")
        self.assertEqual(self.ns["watchdog_state"]["counts"], {"parked_lock": 8})


class ThePollingStatusCountsThem(WatchdogHarness):
    async def test_the_uploads_after_locking_have_their_own_count(self):
        ns, _, _ = self.build(counts={"parked_lock": 2})
        with self.assertLogs("xpeng.test", level="INFO"):
            await ns["_force_upload"]("parked_lock")
        coordinator = ns["coordinator"]
        coordinator.poll_status = dict(self.poll, mqtt_connected=True)
        coordinator.last_motion_evidence_at = 0.0
        sensors = polling_sensors()
        attrs = sensors.XPengPollingStatusSensor(coordinator).extra_state_attributes
        self.assertEqual(attrs["parked_lock_uploads_today"], 3)
        self.assertEqual(attrs["parked_wakes_today"], 0)


if __name__ == "__main__":
    unittest.main()
