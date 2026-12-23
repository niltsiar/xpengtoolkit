#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""How the onboarding tool ends a login, and what its browser gets to see.

``main()`` runs here with a fake XPENG API, a fake slider solver and a fake ``node``
that records its environment.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
CAPTCHA, WRONG_PASSWORD, STALE_SESSION = 12040106, 12001297, 12051102
EXIT_REFUSED = 3

FAKE_NODE = """#!/bin/sh
env > "%s"
echo '{"ok": true, "token": "guardian"}'
"""


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


try:
    tool = _load("onboard_tool_renew_test", "tools/onboard_email_login.py")
    real_api = _load("xpeng_api_renew_test", "custom_components/xpeng/xpeng_api.py")
except ImportError as exc:  # pragma: no cover - cryptography is missing
    raise unittest.SkipTest(f"the login code could not be imported: {exc}")


class ToolCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = pathlib.Path(folder.name)
        self.device_file = self.folder / "device_id.txt"
        self.node_env = self.folder / "node.env"
        node = self.folder / "node"
        node.write_text(FAKE_NODE % self.node_env)
        node.chmod(0o755)
        self.logins = 0

    def run_tool(self, first, second=None, *extra):
        """The exit code after XPENG answers the two password logins this way."""

        def answer(code):
            return {"xid": "x", "body_json": {"code": code, "desc": "text from XPENG"}}

        def first_login(*_args, **_kwargs):
            self.logins += 1
            return answer(first)

        def second_login(*_args, **_kwargs):
            self.logins += 1
            raise ValueError(real_api.describe_login_failure(answer(second)["body_json"]))

        api = types.SimpleNamespace(
            DEFAULT_APP_CONFIG={},
            LOGIN_CAPTCHA_CODES=real_api.LOGIN_CAPTCHA_CODES,
            fetch_tenant=lambda cfg: {"teeId": "t", "_key_pool": []},
            login_get_state=lambda *a: answer(200),
            compact_gson_json=json.dumps,
            compact_json=json.dumps,
            rsa_encrypt_password=lambda password: "",
            absolute_url=lambda base, path: path,
            build_xtee_signed_headers=lambda *a, **k: ({}, {}),
            _send_api_request=lambda *a: {"body": '{"code": 200}'},
            _extract_xid=lambda response: "",
            _login_signed_step=first_login,
            login_password=second_login,
        )
        modules = {
            "xpeng_api": api, "guardian": types.SimpleNamespace(DEFAULT_APP_ID="app"),
        }
        argv = [
            "tool", "--email", "a@b.c", "--save", "--captcha-solver", "http://solver",
            "--out-dir", str(self.folder), "--device-id-out", str(self.device_file),
            *extra,
        ]
        environ = {
            "PATH": "%s:%s" % (self.folder, os.environ["PATH"]),
            "XPENG_PASSWORD": "account-password",
            "XPENG_CAPTCHA_SOLVER_TOKEN": "solver-secret",
        }
        solved = {"ok": True, "validate": "v", "captchaId": "c"}
        with (
            mock.patch.object(tool, "load", lambda name, path: modules[name]),
            mock.patch.object(tool, "solve_via_service", return_value=solved),
            mock.patch.object(sys, "argv", argv),
            mock.patch.dict(os.environ, environ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return tool.main()


class TestRefusedLogin(ToolCase):
    def test_a_wrong_password_has_its_own_exit_code(self):
        self.assertEqual(self.run_tool(CAPTCHA, WRONG_PASSWORD), EXIT_REFUSED)

    def test_a_refusal_before_the_captcha_is_not_tried_a_second_time(self):
        self.assertEqual(self.run_tool(WRONG_PASSWORD), EXIT_REFUSED)
        self.assertEqual(self.logins, 1)

    def test_captcha_and_stale_session_codes_are_ordinary_failures(self):
        for code in (CAPTCHA, STALE_SESSION):
            self.assertEqual(self.run_tool(CAPTCHA, code), 1)


class TestDeviceId(ToolCase):
    def test_a_failed_first_login_keeps_its_device_id(self):
        self.run_tool(CAPTCHA, WRONG_PASSWORD)
        self.assertRegex(self.device_file.read_text(), r"^[0-9a-f]{32}$")

    def test_a_failed_login_with_a_given_id_does_not_replace_the_remembered_one(self):
        self.device_file.write_text("remembered")
        self.run_tool(CAPTCHA, WRONG_PASSWORD, "--device-id", "f" * 32)
        self.assertEqual(self.device_file.read_text(), "remembered")


class TestBrowserProcess(ToolCase):
    def test_the_browser_gets_no_password_and_no_solver_token(self):
        self.run_tool(CAPTCHA, WRONG_PASSWORD)
        seen = self.node_env.read_text()
        self.assertIn("XPENG_PLAYWRIGHT_DIR=", seen)
        self.assertNotIn("account-password", seen)
        self.assertNotIn("solver-secret", seen)

    @unittest.skipIf(sys.platform == "win32", "no accounts to switch to")
    def test_the_browser_runs_as_the_given_account_in_its_own_home(self):
        import pwd

        account = pwd.getpwuid(os.getuid())
        done = subprocess.CompletedProcess([], 0, '{"ok": true, "token": "t"}', "")
        with mock.patch.object(tool.subprocess, "run", return_value=done) as run:
            self.run_tool(CAPTCHA, WRONG_PASSWORD, "--browser-user", account.pw_name)
        started = run.call_args.kwargs
        self.assertEqual(
            (started["user"], started["group"], started["extra_groups"]),
            (account.pw_uid, account.pw_gid, []),
        )
        self.assertEqual(started["env"]["HOME"], account.pw_dir)


if __name__ == "__main__":
    unittest.main(verbosity=2)
