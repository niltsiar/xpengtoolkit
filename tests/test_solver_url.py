#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`solver_url` must be the solver's API address, not its sidebar panel.

    python3 tests/test_solver_url.py
    python3 -m unittest discover -s tests

The address is the one setting that depends on how the solver was installed, and its
most natural wrong answer is the one the Home Assistant UI hands you: the ingress panel
URL, `/app/571f4c18_xpeng_slider_solver`. It resolves, so it does not read as a typo,
and the failure it produces - `405: Method Not Allowed`, from a POST to a GET-only
ingress route - reads as a broken solver. Reported 2026-10-13 on an install whose
renewal log said exactly that, with an empty `/config/xpeng-secrets` and no config
entry, which is what sent the investigation off after a missing credential pair.

The panel form carries the slug, so the container hostname is mechanical from it.
Anything that is not a panel URL is left exactly as given.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load(name, relative):
    """Import a script by path; under the name `__main__` it also starts."""
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    if name != "__main__":
        sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class SolverUrlTests(unittest.TestCase):
    """The correction, and the promise that it does not touch a real address."""

    @classmethod
    def setUpClass(cls):
        cls.server = _load("renew_server_solver_url", "xpeng_renew/renew_server.py")

    def test_the_sidebar_panel_url_becomes_the_container_hostname(self):
        """The exact value from the report, which produced the 405."""
        url, note = self.server._solver_url(
            "http://homeassistant.local:8123/app/571f4c18_xpeng_slider_solver"
        )
        self.assertEqual(url, "http://571f4c18-xpeng-slider-solver:8080")
        self.assertIn("405", note)
        self.assertIn("set solver_url", note)

    def test_a_local_folder_slug_is_derived_the_same_way(self):
        url, note = self.server._solver_url(
            "http://homeassistant.local:8123/app/local_xpeng_slider_solver/"
        )
        self.assertEqual(url, "http://local-xpeng-slider-solver:8080")
        self.assertTrue(note)

    def test_a_signed_ingress_token_is_reported_rather_than_guessed(self):
        """`/api/hassio_ingress/<token>` carries no slug, so nothing may be invented."""
        raw = "http://homeassistant.local:8123/api/hassio_ingress/abc123signed/panel"
        url, note = self.server._solver_url(raw)
        self.assertEqual(url, raw)
        self.assertIn("8080", note)

    def test_a_real_address_is_never_second_guessed(self):
        for value in (
            "http://571f4c18-xpeng-slider-solver:8080",
            "http://192.168.1.10:8080",
            "http://solver.internal:9999",
            "https://solver.example.com",
        ):
            with self.subTest(value):
                self.assertEqual(self.server._solver_url(value), (value, ""))

    def test_a_trailing_slash_and_an_unset_option_are_fine(self):
        self.assertEqual(
            self.server._solver_url("http://192.168.1.10:8080/"),
            ("http://192.168.1.10:8080", ""),
        )
        self.assertEqual(self.server._solver_url(""), ("", ""))
        self.assertEqual(self.server._solver_url("   "), ("", ""))

    def test_the_app_uses_the_corrected_url_and_reports_what_it_did(self):
        fixed = "http://571f4c18-xpeng-slider-solver:8080"
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict(os.environ, {
                    "SOLVER_URL": "http://ha:8123/app/571f4c18_xpeng_slider_solver",
                    "PAIR_DIR": folder, "RENEW_INTERVAL": "0", "RENEW_TOKEN": "token",
                    "OPTIONS_PATH": "/nonexistent"}), \
                mock.patch("http.server.ThreadingHTTPServer"), \
                contextlib.redirect_stdout(io.StringIO()) as log:
            app = _load("__main__", "xpeng_renew/renew_server.py")
            app._SCHEDULER_THREAD.join(5)
            # the correction is visible before the first renewal, not only after
            self.assertIn("instead: " + fixed, log.getvalue())
            answer = mock.Mock(path="/healthz")
            app.Handler.do_GET(answer)
            # the tool is handed the corrected value
            app.TOOL = os.path.join(folder, "tool.py")
            pathlib.Path(app.TOOL).write_text("import json, sys; print(json.dumps(sys.argv))")
            minted, printed = app._mint_pair()
        configured = answer._json.call_args.args[1]["configured"]
        self.assertEqual(configured["solver_url"], fixed)
        self.assertIn(fixed, configured["solver_url_note"])
        self.assertTrue(minted)
        arguments = json.loads(printed)
        self.assertEqual(arguments[arguments.index("--captcha-solver") + 1], fixed)

    def test_the_tool_refuses_a_panel_url_as_well(self):
        """For a manual `--captcha-solver`, which the app cannot correct for you.

        The guard must run *before* the request: the point is not to describe the 405
        after waiting for it.
        """
        try:
            tool = _load("onboard_tool_solver_url", "tools/onboard_email_login.py")
        except ImportError as exc:
            self.skipTest(f"the tool could not be imported: {exc}")
        with mock.patch.object(tool.urllib.request, "urlopen") as request:
            for route in ("app/571f4c18_xpeng_slider_solver", "api/hassio_ingress/token/panel"):
                with self.subTest(route):
                    result = tool.solve_via_service("http://homeassistant.local:8123/" + route)
                    self.assertFalse(result["ok"])
                    self.assertIn("only answers GET", result["error"])
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
