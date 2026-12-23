#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The renewal app's HTTP answers: who may start a login, and what a stranger can read.

``/healthz`` has no auth and app installs publish the port, so nothing in an answer may
name the account. The real handler serves on a local port here.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER_PATH = ROOT / "xpeng_renew" / "renew_server.py"
EMAIL = "owner@example.com"
VIN = "L1NNSGHA3SB123456"
DEVICE_ID = "4dc51b29c3dee8b8ea6f7648ce407ffa"
UID = "10225403"
ACCESS_TOKEN = "Qm9yZGVyQ29sbGll/U2VjcmV0+VG9rZW4xMjM0NTY3ODkw=="


class ApiCase(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("renew_server_api", SERVER_PATH)
        self.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.server)
        self.server._log = lambda message: None
        self.server._notify = lambda title, message: None
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = pathlib.Path(folder.name)
        self.server.PAIR_DIR = str(self.folder / "pair")
        self.server.EMAIL = EMAIL
        self.server.PASSWORD = "secret-password"
        self.server.RENEW_TOKEN = "renew-secret"
        http = ThreadingHTTPServer(("127.0.0.1", 0), self.server.Handler)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        self.url = "http://127.0.0.1:%d" % http.server_address[1]

    def call(self, method, path, token=None):
        headers = {"Authorization": "Bearer " + token} if token is not None else {}
        request = urllib.request.Request(self.url + path, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()


class TestWhoMayStartARenewal(ApiCase):
    def setUp(self):
        super().setUp()
        self.server.renew = mock.Mock(return_value={"ok": True, "ms": 1})

    def test_without_a_configured_token_every_post_is_refused(self):
        self.server.RENEW_TOKEN = ""
        for token in (None, "", "anything"):
            status, body = self.call("POST", "/renew", token)
            self.assertEqual(status, 403)
            self.assertIn("renew_token", body)
        self.server.renew.assert_not_called()

    def test_a_wrong_token_is_refused_and_the_right_one_renews(self):
        self.assertEqual(self.call("POST", "/renew", "wrong")[0], 401)
        self.assertEqual(self.call("POST", "/renew")[0], 401)
        self.server.renew.assert_not_called()
        self.assertEqual(self.call("POST", "/renew", "renew-secret")[0], 200)

    def test_a_manual_renewal_moves_the_scheduled_one(self):
        """Otherwise the timer fires minutes later and logs in a second time."""
        self.server.STATE["next_run"] = time.monotonic() + 5
        self.call("POST", "/renew", "renew-secret")
        self.assertGreater(
            self.server.STATE["next_run"] - time.monotonic(),
            self.server.RENEW_INTERVAL - 60,
        )


class TestNoAccountData(ApiCase):
    def assert_clean(self, text):
        for secret in (
            EMAIL, "example.com", VIN, DEVICE_ID, UID, ACCESS_TOKEN, "secret-password",
        ):
            self.assertNotIn(secret.lower(), text.lower())

    def _renewal(self, result):
        self.server.renew = lambda: dict(result)
        answer = self.call("POST", "/renew", "renew-secret")[1]
        health = self.call("GET", "/healthz")[1]
        for text in (answer, health):
            self.assert_clean(text)
        return json.loads(answer), json.loads(health)["last"]

    def test_a_success_shows_no_import_response(self):
        response = {
            "entry_id": "e1", "vin": VIN, "device_id": DEVICE_ID, "account": EMAIL,
            "client_id": "xmart:app:%s:%s" % (UID, DEVICE_ID),
        }
        for result in (
            {"ok": True, "imported": json.dumps(response), "onboarding": VIN, "ms": 5},
            {"ok": True, "bootstrapped": VIN, "ms": 5},
        ):
            for shown in self._renewal(result):
                self.assertEqual(set(shown), {"ok", "at", "kind", "ms"})

    def test_an_error_keeps_its_reason_and_loses_the_account(self):
        error = (
            "import_credentials returned 500: vin_mismatch for %s (%s) device %s "
            "clientId=xmart:app:%s:%s uid=%s {'accessToken': '%s'}"
            % (VIN, EMAIL.upper(), DEVICE_ID, UID, DEVICE_ID, UID, ACCESS_TOKEN)
        )
        for shown in self._renewal({"ok": False, "error": error, "ms": 5}):
            self.assertIn("returned 500: vin_mismatch", shown["error"])

    def test_another_cars_data_in_an_error_is_removed_too(self):
        self.server.EMAIL = "someone-else@example.org"
        self._renewal({"ok": False, "error": "pair is for %s of %s" % (VIN, EMAIL)})

    def test_a_diagnosis_without_account_data_is_kept_word_for_word(self):
        error = (
            "onboarding failed: solver http://571f4c18-xpeng-slider-solver:8080 HTTP 405; "
            "executablePath=/ms-playwright/chromium-1260/chrome-linux64/chrome "
            "TargetClosedError code=12001297 {'tokens_path': 'invalid_tokens_path'} "
            "playwright-core@1.66.1 /config/custom_components/xpeng/certs"
        )
        for shown in self._renewal({"ok": False, "error": error}):
            self.assertEqual(shown["error"], error)

    def test_a_long_tool_error_is_cleaned_before_it_is_cut(self):
        """A summary keeps the end of a long text, so a cut could halve a VIN."""
        for filler in range(870, 900):
            stderr = VIN + " " + "word " * (filler // 5) + "z" * (filler % 5)
            done = subprocess.CompletedProcess([], 1, "", stderr)
            with mock.patch.object(self.server.subprocess, "run", return_value=done):
                _ok, detail = self.server._mint_pair()
            self.assertNotIn(VIN[-6:], detail)


class TestHealthStatus(ApiCase):
    def _status(self):
        status, body = self.call("GET", "/healthz")
        return status, json.loads(body)["ok"], json.loads(body)["scheduler"]["alive"]

    def test_a_dead_scheduler_is_unhealthy(self):
        stop = threading.Event()
        thread = threading.Thread(target=stop.wait, daemon=True)
        thread.start()
        self.server._SCHEDULER_THREAD = thread
        self.assertEqual(self._status(), (200, True, True))
        stop.set()
        thread.join()
        self.assertEqual(self._status(), (503, False, False))

    def test_a_scheduler_that_is_switched_off_is_healthy(self):
        self.server.RENEW_INTERVAL = 0
        self.assertEqual(self._status(), (200, True, False))


class TestToolProcess(ApiCase):
    """The onboarding tool as a child process, replaced by a script that reports."""

    def _mint(self, script, environ=None):
        tool = self.folder / "tool.py"
        tool.write_text("import json, os, sys\n" + script)
        self.server.TOOL = str(tool)
        with mock.patch.dict(self.server.os.environ, environ or {}):
            return self.server._mint_pair()

    def test_the_tool_gets_its_two_secrets_and_no_others(self):
        self.server.SOLVER_URL = "http://solver:8080"
        self.server.SOLVER_TOKEN = "solver-secret"
        self._mint(
            "open(%r, 'w').write(json.dumps(dict(os.environ)))"
            % str(self.folder / "env.json"),
            {
                "PASSWORD": "secret-password", "RENEW_TOKEN": "renew-secret",
                "SUPERVISOR_TOKEN": "ha", "HASSIO_TOKEN": "ha", "HA_TOKEN": "ha",
                "https_proxy": "http://proxy:3128",
            },
        )
        seen = json.loads((self.folder / "env.json").read_text())
        self.assertEqual(seen["XPENG_PASSWORD"], "secret-password")
        self.assertEqual(seen["XPENG_CAPTCHA_SOLVER_TOKEN"], "solver-secret")
        self.assertEqual(seen["https_proxy"], "http://proxy:3128")
        for name in ("PASSWORD", "RENEW_TOKEN", "SUPERVISOR_TOKEN", "HASSIO_TOKEN", "HA_TOKEN"):
            self.assertNotIn(name, seen)

    def test_a_login_does_not_depend_on_the_extra_mqtt_call(self):
        ok, _detail = self._mint("sys.exit('--mqtt' in sys.argv)")
        self.assertTrue(ok)

    def test_a_refused_login_is_told_apart_from_a_failed_run(self):
        self.assertFalse(self._mint("sys.exit(1)")[0])
        with self.assertRaises(self.server.LoginRefused):
            self._mint("sys.exit(3)")


if __name__ == "__main__":
    unittest.main(verbosity=2)
