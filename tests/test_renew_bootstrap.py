#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A fresh install must be able to finish its first renewal with no human.

The first run used to stop dead: the app minted a pair, called
`xpeng.import_credentials`, and got

    import_credentials returned 400: No XPENG config entry to import credentials into

because a renewal *imports* the pair and importing needs somewhere to import it to.
Completing the install was therefore a manual step, documented as one.

It cannot be fixed by teaching that service to create the entry, which is worth
recording because it is the obvious fix. Measured on a real install (2026-10-11)
with no config entry:

  * the `xpeng` service domain is ABSENT from /api/services - the integration's
    component-level setup only runs once an entry exists, so there is no
    `import_credentials` to call;
  * starting a config flow does not load it either.

What *is* loaded on demand is the config flow, so the app drives it: start the flow,
give the VIN, hand it the pair paths. Creating the entry is what loads the component
and registers the service for every renewal after it - verified end to end, service
REGISTERED immediately afterwards.

The one piece of identity the pair cannot supply was the VIN, which the flow
requires. The onboarding tool now records it from the vehicle list, so nothing has
to be typed; the app's `vin` option exists for pairs written before that.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_module(name: str, relative: str):
    """Import a file from the repo, skipping the test if its deps are missing."""
    path = ROOT / relative
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except ImportError as exc:
        raise unittest.SkipTest(f"{relative} could not be imported: {exc}")
    return module


class BootstrapTests(unittest.TestCase):
    """What the app does before it drives the flow; test_config_flow.py runs the app
    against the real flow, for each step that the flow can open on."""

    def _bootstrap(self, vin, *answers):
        app = _load_module("bootstrap_app_b", "xpeng_renew/renew_server.py")
        app.VIN = vin
        app._core_json = mock.Mock(side_effect=answers)
        return app._bootstrap_entry("/nonexistent"), app._core_json

    def test_the_bootstrap_starts_a_flow_of_the_integration(self):
        _outcome, core = self._bootstrap("L1NNSGHA3SB123456", (502, "Bad Gateway"))
        core.assert_called_once_with("/config/config_entries/flow", {"handler": "xpeng"})

    def test_an_unknown_vin_is_reported_rather_than_guessed(self):
        """Creating an entry needs a real VIN: it decides the entity ids."""
        (created, reason), core = self._bootstrap("")
        self.assertFalse(created)
        self.assertIn("no VIN to create the config entry with", reason)
        core.assert_not_called()

    def test_a_flow_that_opens_on_another_step_gets_no_credentials(self):
        """The flow decides the step; submitting the wrong step's fields is a 400."""
        (created, reason), core = self._bootstrap(
            "L1NNSGHA3SB123456", (200, {"flow_id": "f", "step_id": "google"}))
        self.assertFalse(created)
        self.assertIn("the import step was not reached", reason)
        self.assertEqual(core.call_count, 1)


class VinParsingTests(unittest.TestCase):
    """The two VIN readers, since a wrong VIN silently creates the wrong entities."""

    def test_the_tool_reads_either_vehicle_list_shape(self):
        tool = _load_module("bootstrap_tool_t", "tools/onboard_email_login.py")
        self.assertEqual(tool._first_vin([{"vin": "l1nnsgha3sb123456"}]), "L1NNSGHA3SB123456")
        self.assertEqual(
            tool._first_vin({"vehicles": [{"vin": "L1NNSGHA3SB123456"}]}),
            "L1NNSGHA3SB123456",
        )
        self.assertEqual(tool._first_vin({"data": "nope"}), "")
        self.assertEqual(tool._first_vin([{"vin": "short"}]), "")

    def test_the_app_reads_the_pair_the_tool_writes(self):
        import json
        import tempfile

        app = _load_module("bootstrap_app_t", "xpeng_renew/renew_server.py")
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "xpeng_tokens.json"
            path.write_text(json.dumps({"json": {"vin": "l1nnsgha3sb123456"}}))
            self.assertEqual(app._vin_from_pair(folder), "L1NNSGHA3SB123456")
            path.write_text(json.dumps({"vehicle": {"vin": "L1NNSGHA3SB123456"}}))
            self.assertEqual(app._vin_from_pair(folder), "L1NNSGHA3SB123456")
            path.write_text(json.dumps({"vin": "TEST"}))
            self.assertEqual(app._vin_from_pair(folder), "")
        self.assertEqual(app._vin_from_pair("/nonexistent"), "")


class SelectEntryTests(unittest.TestCase):
    """Which entry a pair is delivered to, because a wrong answer moves a session.

    Issue #18 (2026-10-30): a second car's pair, on an install that already had one
    entry, was imported into that entry because "there is only one entry" was treated
    as an answer. The two renewal instances then rotated one account's credentials
    against each other (12010104, MQTT "Not authorized").
    """

    VIN_A = "L1NNSGHA3SB123456"
    VIN_B = "L1NNSGHA3SB654321"

    def _app(self, vin):
        app = _load_module("bootstrap_app_sel", "xpeng_renew/renew_server.py")
        app.VIN = vin
        return app

    def test_a_pair_finds_the_entry_whose_title_ends_with_its_vin(self):
        app = self._app(self.VIN_A)
        entries = [{"title": "XPENG 654321"}, {"title": "XPENG 123456"}]
        self.assertEqual(app._select_entry(entries)["title"], "XPENG 123456")

    def test_a_readable_vin_that_matches_no_entry_bootstraps(self):
        """#18: car B's pair must not be imported into car A's only entry."""
        app = self._app(self.VIN_B)
        self.assertIsNone(app._select_entry([{"title": "XPENG 123456"}]))

    def test_an_unreadable_vin_keeps_the_single_entry_upgrade_path(self):
        """A pair written before the VIN was recorded must still be delivered."""
        app = self._app("")
        entries = [{"title": "XPENG 123456"}]
        self.assertEqual(app._select_entry(entries), entries[0])

    def test_an_unreadable_vin_does_not_pick_between_two_entries(self):
        app = self._app("")
        entries = [{"title": "XPENG 123456"}, {"title": "XPENG 654321"}]
        self.assertIsNone(app._select_entry(entries))


class SchedulerTests(unittest.TestCase):
    """The app is its own clock now, so the policy has to be right on its own.

    Step 7 of the README used to be three YAML blocks in configuration.yaml, because
    something had to call the app. It calls itself instead - and the one thing the
    Home Assistant automation did that a plain timer cannot is react to credentials
    that have already gone, so that override is part of the policy and is tested.
    """

    def _app(self):
        return _load_module("scheduler_app_t", "xpeng_renew/renew_server.py")

    def test_the_interval_decides_when_nothing_is_wrong(self):
        app = self._app()
        self.assertEqual(app._renewal_due(now=100, next_run=100, credentials_invalid=False), "due")
        self.assertEqual(app._renewal_due(now=99, next_run=100, credentials_invalid=False), "")

    def test_invalid_credentials_do_not_wait_for_the_interval(self):
        app = self._app()
        self.assertEqual(
            app._renewal_due(now=1, next_run=10_000, credentials_invalid=True),
            "credentials already invalid",
        )

    def test_being_due_wins_over_the_reason(self):
        """Both true is the ordinary case at the two-hour mark."""
        app = self._app()
        self.assertEqual(app._renewal_due(now=10_000, next_run=10_000, credentials_invalid=True), "due")

    def test_the_app_option_can_turn_the_scheduler_off(self):
        """An install that would rather drive renewals from HA keeps that option."""
        options = (ROOT / "xpeng_renew" / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("renew_interval: int?", options)

    def test_the_app_starts_its_own_scheduler_which_can_be_turned_off(self):
        """Run as the image runs it, with a server that returns instead of serving."""
        path = ROOT / "xpeng_renew" / "renew_server.py"
        spec = importlib.util.spec_from_file_location("__main__", path)
        app = importlib.util.module_from_spec(spec)
        environ = {"RENEW_INTERVAL": "0", "RENEW_TOKEN": "token", "OPTIONS_PATH": "/nonexistent"}
        with mock.patch.dict(os.environ, environ), \
                mock.patch("http.server.ThreadingHTTPServer"), \
                contextlib.redirect_stdout(io.StringIO()) as log:
            spec.loader.exec_module(app)
            app._SCHEDULER_THREAD.join(5)
        self.assertFalse(app._SCHEDULER_THREAD.is_alive())
        self.assertTrue(app._SCHEDULER_THREAD.daemon)
        self.assertIn("scheduler disabled", log.getvalue())

    def test_the_schedule_is_visible(self):
        """The HA helper used to show when a renewal last ran; /healthz replaces it."""
        app = self._app()
        app.STATE.update(next_run=app.time.monotonic() + 100, schedule_reason="due")
        answer = mock.Mock(path="/healthz")
        app.Handler.do_GET(answer)
        schedule = answer._json.call_args.args[1]["scheduler"]
        self.assertAlmostEqual(schedule["next_run_s"], 100, delta=2)
        self.assertEqual(schedule["last_reason"], "due")

    def test_a_fresh_install_bootstraps_at_startup(self):
        """Waiting out a whole interval is what made "trigger it once" a step."""
        app = self._app()
        app._log = lambda message: None
        app._core_json = lambda path, payload=None, method="POST": (200, [{"domain": "hassio"}])
        app._run_locked = mock.Mock(return_value={"ok": True})
        with mock.patch.object(app.time, "sleep", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            app._scheduler()
        app._run_locked.assert_called_once()

    def test_an_unreadable_api_does_not_look_like_a_fresh_install(self):
        """_existing_entry() cannot tell "no entry" from "could not ask"; this must.

        Otherwise an API that is briefly down at startup would set off a renewal.
        """
        app = self._app()
        for status, body in ((502, "bad gateway"), (200, {"nope": True}), (0, "boom")):
            app._core_json = (
                lambda s, b: (lambda path, payload=None, method="POST": (s, b))
            )(status, body)
            self.assertFalse(app._no_entry_yet(), (status, body))

    def test_a_working_install_is_left_alone_at_startup(self):
        app = self._app()
        app._core_json = lambda path, payload=None, method="POST": (200, [{"domain": "xpeng"}])
        self.assertFalse(app._no_entry_yet())


if __name__ == "__main__":
    unittest.main()
