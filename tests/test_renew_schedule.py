#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""When the renewal app logs in, delivers a pair again, or waits.

The real scheduler runs here for simulated hours: the clock is fake, Home Assistant is
a fake behind ``urlopen``, and a login only writes a pair. So a test counts what a wrong
wait costs: logins and deliveries.
"""

from __future__ import annotations

import http.client
import importlib.util
import io
import json
import os
import pathlib
import tempfile
import time as real_time
import types
import unittest
import urllib.error
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER_PATH = ROOT / "xpeng_renew" / "renew_server.py"
EMAIL = "owner@example.com"
VIN = "L1NNSGHA3SB123456"
SENSOR = "binary_sensor.xpeng_123456_credentials_valid"
HOUR = 3600


class _End(BaseException):
    """The simulated time is over; not an Exception, so the scheduler lets it pass."""


class _CutShort(io.BytesIO):
    def read(self, *args):
        raise http.client.IncompleteRead(b"<html>", 100)


class World:
    """A fake clock, a fake Home Assistant and a fake XPENG login."""

    def __init__(self, case: unittest.TestCase, **settings):
        spec = importlib.util.spec_from_file_location("renew_server_schedule", SERVER_PATH)
        self.server = server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server)
        folder = tempfile.TemporaryDirectory()
        case.addCleanup(folder.cleanup)
        source = pathlib.Path(folder.name) / "source"
        source.mkdir()
        for name, value in {
            "EMAIL": EMAIL, "PASSWORD": "secret-password", "VIN": VIN,
            "PAIR_DIR": str(pathlib.Path(folder.name) / "pair"),
            "PAIR_SOURCE": str(source), "NOTIFY_ON_SUCCESS": False, **settings,
        }.items():
            setattr(server, name, value)

        self.elapsed = 0.0
        self.wall_step = 0.0
        self.boot = real_time.time()
        self.logins: list[float] = []
        self.imports: list[tuple[float, int]] = []
        self.flows: list[float] = []
        self.notes: list[tuple[float, str, str]] = []
        #: What the test decides, each from the simulated second.
        self.login = lambda t: (True, "ok")
        self.up = lambda t: True
        self.phase = lambda t: "RUNNING"
        self.accept = lambda t, pair: 200
        self.refused_token = lambda t, path: False
        self.refusals: list[tuple[float, str]] = []
        self.sensor = lambda t: "on"
        self.entries = [{"entry_id": "e1", "domain": "xpeng", "title": "XPENG 123456"}]
        self.states: list[dict] = []

        server.time = types.SimpleNamespace(
            time=lambda: self.boot + self.elapsed + self.wall_step,
            monotonic=lambda: 1000.0 + self.elapsed,
            sleep=self._sleep,
        )
        server._log = lambda message: None
        server._mint_pair = self._login
        publish = server._publish_pair

        def publish_now():
            folder_name = publish()
            self.age_pair(0)
            return folder_name

        server._publish_pair = publish_now
        patcher = mock.patch.object(server.urllib.request, "urlopen", self._urlopen)
        patcher.start()
        case.addCleanup(patcher.stop)

    def age_pair(self, seconds: float) -> None:
        """Leave the current pair on disk, minted ``seconds`` ago."""
        os.makedirs(self.server.PAIR_DIR, exist_ok=True)
        for name in ("xpeng_tokens.json", "xpeng_tenant.json"):
            path = pathlib.Path(self.server.PAIR_DIR) / name
            if not path.exists():
                path.write_text("{}")
            minted = self.server.time.time() - seconds
            os.utime(path, (minted, minted))

    def run(self, hours: float) -> None:
        self.end = self.elapsed + hours * HOUR
        try:
            self.server._scheduler()
        except _End:
            pass

    def _sleep(self, seconds: float) -> None:
        self.elapsed += seconds
        if self.elapsed > self.end:
            raise _End

    def _login(self):
        self.logins.append(self.elapsed)
        ok, detail = self.login(self.elapsed)
        if ok:
            for name in ("xpeng_tokens.json", "xpeng_tenant.json"):
                (pathlib.Path(self.server.PAIR_SOURCE) / name).write_text("{}")
        return ok, detail

    def _urlopen(self, request, timeout=None):
        path = request.full_url[len(self.server.CORE_API):]
        status, body = self._home_assistant(path, json.loads(request.data or b"null"))
        if status != 200:
            raise urllib.error.HTTPError(
                request.full_url, status, "error", {},
                body if isinstance(body, io.BytesIO) else io.BytesIO(body.encode()),
            )
        answer = io.BytesIO(json.dumps(body).encode())
        answer.status = 200
        return answer

    def _home_assistant(self, path, payload):
        now = self.elapsed
        if not self.up(now):
            return 502, "Bad Gateway"
        if self.refused_token(now, path):
            self.refusals.append((now, path))
            return 401, "401: Unauthorized"
        if path == "/config":
            return 200, {"state": self.phase(now)}
        if path == "/config/config_entries/entry":
            return 200, self.entries
        if path == "/config/config_entries/flow":
            self.flows.append(now)
            return 200, {"flow_id": "f%d" % len(self.flows), "step_id": "import_tokens"}
        if path.startswith("/config/config_entries/flow/"):
            return 200, {"type": "form", "errors": {"base": "invalid_tokens"}}
        if path.startswith("/services/persistent_notification"):
            self.notes.append((now, payload["title"], payload["message"]))
            return 200, []
        if path.startswith("/services/xpeng/import_credentials"):
            pair = len(self.logins)
            self.imports.append((now, pair))
            status = self.accept(now, pair)
            return status, {} if status == 200 else "500 Internal Server Error"
        if path == "/states":
            return 200, self.states
        if path == "/states/" + SENSOR and not self.states:
            return 200, {"state": self.sensor(now)}
        for state in self.states:
            if path == "/states/" + state["entity_id"]:
                return 200, state
        return 404, "{}"


def gaps(moments: list[float]) -> list[float]:
    return [round(b - a) for a, b in zip(moments, moments[1:])]


class TestDeliveryRetries(unittest.TestCase):
    def test_a_pair_that_died_during_an_outage_is_tried_once_then_replaced(self):
        world = World(self)
        world.age_pair(6000)
        back = 3 * HOUR
        world.up = lambda t: not 60 <= t < back
        world.accept = lambda t, pair: 500 if pair == 1 else 200
        world.run(4)
        self.assertEqual(len(world.logins), 2)
        self.assertLess(world.logins[0], back)
        self.assertGreaterEqual(world.logins[1], back)
        self.assertLess(world.logins[1], back + 120)
        self.assertEqual([pair for _, pair in world.imports], [1, 2])

    def test_a_fresh_pair_survives_a_short_restart_without_a_login(self):
        world = World(self)
        world.age_pair(6000)
        world.up = lambda t: not 60 <= t < 400
        world.phase = lambda t: "STARTING" if t < 700 else "RUNNING"
        world.accept = lambda t, pair: 400 if t < 700 else 200
        world.run(1)
        self.assertEqual(len(world.logins), 1)
        self.assertEqual(world.server.STATE["pending_import"], False)
        self.assertLess(world.imports[-1][0], 800)

    def test_a_running_home_assistant_that_refuses_gets_five_deliveries_a_login(self):
        world = World(self)
        world.age_pair(6000)
        world.accept = lambda t, pair: 500
        world.run(24)
        per_pair = [
            sum(1 for _, pair in world.imports if pair == n)
            for n in range(1, len(world.logins))
        ]
        self.assertEqual(set(per_pair), {5})
        self.assertLessEqual(len(world.logins), 10)

    def test_a_refused_access_token_is_not_offered_every_minute(self):
        world = World(self)
        world.age_pair(6000)
        world.refused_token = lambda t, path: t < 6 * HOUR
        world.run(8)
        for path in {path for _, path in world.refusals}:
            waits = gaps([t for t, asked in world.refusals if asked == path])
            self.assertGreaterEqual(min(waits, default=900), 900, path)
        self.assertEqual(world.server.STATE["pending_import"], False)
        self.assertTrue(world.imports)

    def test_a_failed_bootstrap_does_not_open_flows_without_end(self):
        world = World(self)
        world.entries = []
        world.run(24)
        self.assertGreaterEqual(len(world.logins), 5)
        self.assertLessEqual(len(world.logins), 10)
        self.assertLessEqual(len(world.flows), 5 * len(world.logins))


class TestLoginBackoff(unittest.TestCase):
    def test_failed_logins_double_the_wait_and_a_dead_sensor_does_not_shorten_it(self):
        world = World(self)
        world.age_pair(6000)
        world.sensor = lambda t: "off"
        world.login = lambda t: (False, "solver failed")
        world.run(24)
        self.assertEqual(
            gaps(world.logins)[:8],
            [300, 600, 1200, 2400, 4800, 9600, 19200, 21600],
        )

    def test_a_success_resets_the_wait(self):
        world = World(self)
        world.age_pair(6000)
        outcomes = iter([False, False, True, False, True])
        world.login = lambda t: (next(outcomes, True), "x")
        world.run(4)
        self.assertEqual(gaps(world.logins)[:4], [300, 600, 6000, 300])

    def test_a_refused_password_waits_hours_and_is_reported_at_once(self):
        world = World(self)
        world.age_pair(6000)
        world.sensor = lambda t: "off"

        def refuse(t):
            raise world.server.LoginRefused("login failed: code=12001297 Wrong password")

        world.login = refuse
        world.run(24)
        self.assertEqual(
            gaps(world.logins), [HOUR, 2 * HOUR, 4 * HOUR, 6 * HOUR, 6 * HOUR]
        )
        moment, title, message = world.notes[0]
        self.assertEqual((moment, title), (world.logins[0], "XPENG login refused"))
        self.assertIn("Check the email and the password", message)

    def test_a_manual_renewal_does_not_wait(self):
        world = World(self)
        world.login = lambda t: (False, "solver failed")
        for _ in range(3):
            world.server._run_locked(manual=True)
        self.assertEqual(world.logins, [0.0, 0.0, 0.0])


class TestCredentialsSensor(unittest.TestCase):
    def test_a_sensor_that_stays_off_does_not_cause_a_login_loop(self):
        world = World(self)
        world.age_pair(100)
        world.server._pair_is_fresh = lambda: False
        world.sensor = lambda t: "off"
        world.run(24)
        self.assertGreaterEqual(min(gaps(world.logins)), 1800)
        self.assertLessEqual(len(world.logins), 18)

    def test_a_session_that_dies_early_is_still_replaced_early(self):
        world = World(self)
        world.age_pair(0)
        world.sensor = lambda t: "off" if t >= 3000 and len(world.logins) == 0 else "on"
        world.run(1.4)
        self.assertEqual(world.logins, [3000.0])

    def _found(self, *accounts):
        world = World(self)
        world.states = [
            {
                "entity_id": "binary_sensor.xpeng_car%d_credentials_valid" % number,
                "state": "on",
                "attributes": {"account": account},
            }
            for number, account in enumerate(accounts, 1)
        ]
        return world.server._credentials_entity()

    def test_the_sensor_of_this_account_is_used_when_two_cars_were_renamed(self):
        self.assertEqual(
            self._found("other@example.com", EMAIL.upper()),
            "binary_sensor.xpeng_car2_credentials_valid",
        )

    def test_no_sensor_is_used_when_none_of_several_is_this_accounts(self):
        self.assertEqual(self._found("a@example.com", "b@example.com"), "")


class TestSchedulerThread(unittest.TestCase):
    def test_an_error_body_that_is_cut_short_does_not_end_the_schedule(self):
        world = World(self)
        world.age_pair(6000)
        normal = world._home_assistant
        world._home_assistant = lambda path, payload: (
            (502, _CutShort()) if world.elapsed < 600 else normal(path, payload)
        )
        world.run(1)
        self.assertEqual(world.server.STATE["pending_import"], False)
        self.assertEqual(world.server.STATE["last"]["ok"], True)

    def test_an_unexpected_error_in_one_round_does_not_end_the_schedule(self):
        world = World(self)
        world.age_pair(6000)
        check = world.server._credentials_invalid

        def broken_once():
            if world.elapsed < 100:
                raise RuntimeError("unexpected")
            return check()

        world.server._credentials_invalid = broken_once
        world.run(1)
        self.assertEqual(len(world.logins), 1)


class TestFirstRenewalAfterARestart(unittest.TestCase):
    def _first_login(self, age, step=0.0):
        world = World(self)
        world.age_pair(age)
        if step:
            sleep = world.server.time.sleep

            def stepped(seconds):
                world.wall_step = step
                sleep(seconds)

            world.server.time.sleep = stepped
        world.run(2)
        return world.logins[0]

    def test_the_age_of_the_pair_counts(self):
        self.assertEqual(self._first_login(5000), 1000)

    def test_an_overdue_renewal_waits_for_the_start_to_settle(self):
        self.assertEqual(self._first_login(90000), 60)

    def test_a_clock_that_steps_back_does_not_delay_it(self):
        self.assertEqual(self._first_login(5000, step=-86400.0), 1000)

    def test_an_undelivered_fresh_pair_is_delivered_without_a_login(self):
        world = World(self)
        world.age_pair(600)
        world.sensor = lambda t: "on" if world.imports else "off"
        world.run(1)
        self.assertEqual(world.logins, [])
        self.assertEqual(world.imports, [(60.0, 0)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
