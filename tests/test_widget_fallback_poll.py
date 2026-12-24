#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The fast widget fallback poll (issue #3) is built and torn down correctly.

Until 0.6.37 the only widget read rode inside the heavy REST poll, which is
parked-gated at ``parked_scan_interval`` (3600s) - so while the push stream was
wedged, a car that started driving was invisible for up to an hour. The
2026-10-27 log showed the 6-9 minute detections were the hourly poll's phase,
not the 5-minute merge gate (issue #3, comment by the reporter).

The fix is a poll that asks for the widget ALONE, at ``rest_scan_interval``,
and only while ``mqtt_energy_stale()`` says the push stream is the thing that is
missing. These pin the three properties that make that safe:

* it asks only the widget (the heavy REST poll must stay hourly while parked);
* the gate comes first, so a healthy stream costs no requests;
* it reschedules at the REST interval and is cancelled with the other timers,
  and a tick that was already running when the entry unloaded does not
  resurrect the timer.

    python3 tests/test_widget_fallback_poll.py
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import importlib
import json
import pathlib
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _real_component as rc  # noqa: E402
from test_startup_watchdog import functions  # noqa: E402

WIDGET = "/biz/v5/widget/vehicle/state"
EXPIRED = {"code": 12010101, "msg": "Login status expired"}


class TheRealEntryPollsTheWidget(rc.CarCase):
    """The poll that the real setup builds: its REST calls, timers and messages."""

    async def quiet(self, energy_age=600, hass=None, **options):
        """A parked car with a known type whose stream has been silent for a while."""
        hass, data, client = await self.start(hass, rc.entry(**options))
        await self.push(client, instant={
            "ext": {"vehicleMode": 0}, "drive": {"shift_state": 4, "speed": 0},
            "charge": {"battery_soc": 60}, "odometer": {"total_mileage": 100}})
        coord = data["coordinator"]
        coord.vehicle_type_code = "TYPE"
        coord.last_energy_data_timestamp -= timedelta(seconds=energy_age)
        self.assertIs(coord.vehicle_parked, True)
        self.rest.reset_mock()
        self.sent.clear()
        return hass, data

    def delays(self, hass):
        return [delay for delay, action in hass.timers
                if action.__name__ == "_poll_widget_fallback"]

    async def poll(self, hass):
        action = rc.timer(hass, "_poll_widget_fallback")
        hass.timers[:] = [timer for timer in hass.timers if timer[1] is not action]
        await action(None)
        await rc.settle(hass)

    def asked(self):
        return [call.args[3] for call in self.rest.call_args_list]

    async def test_it_asks_only_the_widget_and_never_the_car(self):
        hass, data = await self.quiet()
        self.rest.return_value = {"charge": {"battery_soc": 55},
                                  "odometer": {"total_mileage": 100}}
        await self.poll(hass)
        self.assertEqual(self.asked(), [WIDGET])
        self.assertEqual(json.loads(self.rest.call_args.args[5]),
                         {"vin": rc.VIN, "vehicleTypeCode": "TYPE"})
        self.assertEqual(self.sent, [])
        held = data["coordinator"].last_full_data["msg_content"]["instant"]
        self.assertEqual(held["charge"]["battery_soc"], 55)

    async def test_it_asks_once_energy_is_two_minutes_old(self):
        for age, asked in ((60, []), (115, []), (125, [WIDGET])):
            with self.subTest(energy_age_s=age):
                hass, _ = await self.quiet(energy_age=age)
                await self.poll(hass)
                self.assertEqual(self.asked(), asked)

    async def test_it_runs_at_the_rest_interval_not_the_parked_one(self):
        for configured, expected in ((90, 90), (300, 120)):
            with self.subTest(rest_scan_interval=configured):
                hass, _ = await self.quiet(rest_scan_interval=configured)
                self.assertEqual(self.delays(hass), [expected])
                await self.poll(hass)
                self.assertEqual(self.delays(hass), [expected])

    async def test_it_skips_until_the_vehicle_type_code_is_known(self):
        hass, data = await self.quiet()
        data["coordinator"].vehicle_type_code = None
        await self.poll(hass)
        self.assertEqual(self.asked(), [])
        self.assertEqual(self.delays(hass), [120])

    async def test_an_expired_answer_starts_no_refresh_and_no_rest_poll(self):
        """A second refresher racing the credential loop is worse than a skip."""
        hass, _ = await self.quiet()
        hass.timers[:] = [timer for timer in hass.timers
                          if timer[1].__name__ == "_poll_widget_fallback"]
        self.mint.reset_mock()
        self.rest.return_value = EXPIRED
        with mock.patch.object(self.api, "refresh_login_tokens") as refresh:
            await self.poll(hass)
        refresh.assert_not_called()
        self.mint.assert_not_called()
        self.assertEqual(self.asked(), [WIDGET])
        self.assertEqual([action.__name__ for _, action in hass.timers],
                         ["_poll_widget_fallback"])

    async def test_unloading_during_a_read_leaves_no_timer(self):
        for during_a_read in (False, True):
            with self.subTest(during_a_read=during_a_read):
                hass, data = await self.quiet()

                def unload(*args, **kwargs):
                    asyncio.run_coroutine_threadsafe(
                        self.xpeng.async_unload_entry(hass, data["entry"]), hass.loop
                    ).result(10)

                if during_a_read:
                    self.rest.side_effect = unload
                    await self.poll(hass)
                    self.rest.side_effect = None
                else:
                    await self.xpeng.async_unload_entry(hass, data["entry"])
                self.assertEqual(self.delays(hass), [])

    async def test_a_second_setup_of_the_entry_replaces_the_poll(self):
        hass, _ = await self.quiet()
        await self.quiet(hass=hass)
        self.assertEqual(self.delays(hass), [120])

    async def test_new_tokens_are_announced_to_the_poll(self):
        listeners = {}
        with mock.patch.object(self.xpeng, "async_dispatcher_connect",
                               lambda hass, signal, action: listeners.update({signal: action})):
            hass, data = await self.quiet()
        importer = importlib.import_module("custom_components.xpeng.credential_import")
        errors = importlib.import_module("custom_components.xpeng.xpeng_errors")

        async def imported():
            await importer.async_import_credentials(
                hass, data["entry"], tokens_json=json.dumps(rc.tokens(access="access-2")),
                tenant_json=json.dumps(rc.tenant()))

        async def renewed():
            self.mint.side_effect = [errors.LoginExpiredError(12010101), rc.account()]
            with mock.patch.object(self.api, "refresh_login_tokens",
                                   return_value=rc.tokens(access="access-3")):
                await hass.async_add_executor_job(
                    self.xpeng._refresh_creds_sync, data["entry"])
            await asyncio.sleep(0)

        for source in (imported, renewed):
            with self.subTest(source=source.__name__):
                hass.signals.clear()
                await source()
                signal, = hass.signals
                await listeners[signal]()
                self.assertEqual(self.delays(hass), [0])
                await self.poll(hass)

    async def test_the_polling_status_reports_the_rest_interval(self):
        """Issue #34: the sensor read a field nobody wrote, so it always said 0."""
        sensor = importlib.import_module("custom_components.xpeng.sensor")
        without_api = rc.entry()
        del without_api.data["login_tokens"]
        for entry, expected in ((rc.entry(rest_scan_interval=300), 300), (without_api, 0)):
            with self.subTest(expected=expected):
                _, data, _ = await self.start(entry_=entry)
                status = sensor.XPengPollingStatusSensor(data["coordinator"])
                self.assertEqual(
                    status.extra_state_attributes["rest_poll_interval_seconds"], expected)


class _PollHarness(unittest.IsolatedAsyncioTestCase):
    """The real poll closure, run against a real coordinator on a fake clock."""

    NOW = 1_795_280_300.0

    def setUp(self):
        import test_energy_guard as eg

        self.eg = eg
        self.coord = eg._coordinator_with(eg._state(60))
        self.coord.last_motion_arm_at = 0.0
        self.coord.widget_token_expired = False
        self.coord.vehicle_type_code = "TYPE"
        self.coord.last_energy_data_timestamp = datetime.fromtimestamp(
            self.NOW - 600, timezone.utc
        )
        self.delays, self.merged, self.arms = [], [], []
        self.coord.set_rest_data = self.merged.append
        self.timer = {"cancel": None, "stopped": False, "busy": False}
        self.answers = []
        self.clock = patch("time.time", lambda: self.NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    async def poll(self):
        async def executor(fn, *args):
            return fn(*args)

        async def arm(trigger):
            self.arms.append(trigger)
            return True

        ns = functions("_poll_widget_fallback")
        ns.update(
            coordinator=self.coord, hass=SimpleNamespace(async_add_executor_job=executor),
            entry=object(), vin="TESTVIN", widget_raw_sink=None, widget_fallback_interval=120,
            widget_timer_state=self.timer, WIDGET_FAST_POLL_SECONDS=60,
            MOTION_ESCALATE_AFTER_SECONDS=120, MOTION_EVIDENCE_MAX_AGE_SECONDS=600,
            async_call_later=lambda hass, delay, action: self.delays.append(delay),
            _fetch_widget_state_sync=lambda *args: self.answers.pop(0),
            is_token_expired_response=lambda data: isinstance(data, dict)
            and data.get("code") == 12010101,
            _motion_arm=arm,
        )
        await ns["_poll_widget_fallback"](None)

    async def test_motion_suspected_polls_every_60s(self):
        self.answers = [{"odometer": {"total_mileage": 1}}] * 2
        await self.poll()
        self.assertEqual(self.delays, [120], "an idle car keeps the all-day cadence")
        self.coord.last_motion_at = self.NOW - 30
        await self.poll()
        self.assertEqual(self.delays, [120, 60])

    async def test_the_window_stays_open_after_an_arm_and_a_stop(self):
        """The stop's P frame clears the evidence; the arm keeps the window."""
        self.answers = [{"odometer": {"total_mileage": 1}}] * 2
        self.coord.last_motion_at = 0.0
        self.coord.last_motion_arm_at = self.NOW - 590
        await self.poll()
        self.coord.last_motion_arm_at = self.NOW - 610
        await self.poll()
        self.assertEqual(self.delays, [60, 120])

    async def test_an_expired_answer_keeps_the_fast_window_of_a_drive_open(self):
        self.answers = [{"code": 12010101, "data": None}] * 2
        await self.poll()
        self.assertEqual(self.merged, [], "an error body is not a widget")
        self.assertFalse(self.coord.widget_token_expired, "no episode, no fast window")
        self.assertEqual(self.delays, [120])
        self.coord.last_motion_arm_at = self.NOW - 60
        await self.poll()
        self.assertTrue(self.coord.widget_token_expired)
        self.assertEqual(self.delays, [120, 60], "the window waits for the new tokens")

    async def test_a_good_read_closes_the_expired_window(self):
        self.coord.widget_token_expired = True
        self.answers = [{"odometer": {"total_mileage": 1}}]
        await self.poll()
        self.assertFalse(self.coord.widget_token_expired)
        self.assertEqual(self.delays, [120])

    async def test_new_evidence_arms_through_the_shared_closure(self):
        def merge(data):
            self.merged.append(data)
            self.coord.last_motion_at = self.NOW

        self.coord.set_rest_data = merge
        self.answers = [{"odometer": {"total_mileage": 1}}]
        await self.poll()
        self.assertEqual(self.arms, ["widget"])

    async def test_a_token_update_triggers_an_immediate_poll(self):
        cancelled, scheduled = [], []
        ns = functions("_on_tokens_updated")
        ns.update(
            widget_timer_state={"cancel": lambda: cancelled.append(1), "stopped": False, "busy": False},
            async_call_later=lambda hass, delay, action: scheduled.append(delay),
            hass=object(), _poll_widget_fallback=object(),
        )
        await ns["_on_tokens_updated"]()
        self.assertEqual((cancelled, scheduled), ([1], [0]), "one chain: the old timer is replaced")
        ns["widget_timer_state"]["busy"] = True
        await ns["_on_tokens_updated"]()
        self.assertEqual(scheduled, [0], "a poll already running reschedules itself")


if __name__ == "__main__":
    unittest.main()
