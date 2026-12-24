#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The Repairs card raised when XPENG credentials can no longer be renewed.

    python3 tests/test_reauth_repair.py
    python3 -m unittest discover -s tests -v

Why this test exists: ``entry.async_start_reauth()`` only shows a transient
prompt, and for this integration that prompt cannot be completed in-app at all
(XPENG's sign-in is gated by a slider captcha no Home Assistant flow can solve).
Users therefore saw dead entities and a toast that vanished, with nothing
explaining that recovery means re-running the external onboarding tool.

``_start_reauth_if_idle`` is the single choke point every unusable-credentials
path goes through, so it is where the persistent card is raised.
"""

from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import ast
import importlib
import json
import pathlib
import sys
import time
import types
import unittest
from unittest import mock

import _real_component as rc

xpeng = rc.install()
api = importlib.import_module("custom_components.xpeng.xpeng_api")
errors = importlib.import_module("custom_components.xpeng.xpeng_errors")
repairs = importlib.import_module("custom_components.xpeng.repairs")

COMPONENT = pathlib.Path(xpeng.__file__).parent


class _FakeIssueRegistry(types.ModuleType):
    """Records what the integration asks Home Assistant to display."""

    class IssueSeverity:  # noqa: N801 - mirrors the HA enum name
        ERROR = "error"
        WARNING = "warning"

    def __init__(self) -> None:
        super().__init__("homeassistant.helpers.issue_registry")
        self.created: list[dict] = []
        self.deleted: list[tuple] = []

    def async_create_issue(self, hass, domain, issue_id, **kw):  # noqa: D102
        self.created.append({"domain": domain, "issue_id": issue_id, **kw})

    def async_delete_issue(self, hass, domain, issue_id):  # noqa: D102
        self.deleted.append((domain, issue_id))


class _Entry:
    """Minimal stand-in for a ConfigEntry."""

    def __init__(self, entry_id="E1", title="XPENG 123456", data=None):
        self.entry_id = entry_id
        self.title = title
        self.data = data if data is not None else {"vin": "L1NNSGHA1SB000001"}
        self.reauth_started = 0

    def async_start_reauth(self, hass):  # noqa: D102
        self.reauth_started += 1


class _Hass:
    def __init__(self, pending_flows=()):
        self._pending = list(pending_flows)

        class _Flow:
            def __init__(self, flows):
                self._flows = flows

            def async_progress(self):
                return self._flows

        self.config_entries = types.SimpleNamespace(flow=_Flow(self._pending))


class TestReauthRepair(unittest.IsolatedAsyncioTestCase):
    mod = xpeng

    def setUp(self):
        self.registry = _FakeIssueRegistry()
        self.use_registry(self.registry)

    def use_registry(self, registry):
        self.enterContext(mock.patch.object(
            sys.modules["homeassistant.helpers"], "issue_registry", registry))

    def test_dead_credentials_raise_a_persistent_card(self):
        """The card must be raised, not just a toast, or the user is stuck."""
        entry = _Entry()
        self.mod._start_reauth_if_idle(_Hass(), entry)

        self.assertEqual(len(self.registry.created), 1, "expected one repair card")
        issue = self.registry.created[0]
        self.assertEqual(issue["issue_id"], "reauth_required_E1")
        self.assertEqual(issue["domain"], "xpeng")
        self.assertTrue(issue["translation_key"])

    async def test_the_fix_button_opens_a_form_that_has_text(self):
        """A card without a working form is a Fix button that does nothing.

        Home Assistant starts at `async_step_init`, and refuses a form whose
        `step_id` has no `async_step_<step_id>` method.
        """
        entry = rc.entry()
        self.mod._start_reauth_if_idle(rc.Hass(entry), entry)
        issue = self.registry.created[0]
        self.assertTrue(issue["is_fixable"], "card must offer the import flow")
        flow = await repairs.async_create_fix_flow(
            None, issue["issue_id"], issue["data"])
        flow.hass, flow.data = rc.Hass(entry), issue["data"]
        form = await flow.async_step_init()
        self.assertIn("tokens_json", rc.form_fields(form))
        self.assertTrue(hasattr(flow, f"async_step_{form['step_id']}"))
        strings = json.loads((COMPONENT / "strings.json").read_text())
        for key, texts in strings["issues"].items():
            with self.subTest(key):
                self.assertEqual(set(texts["fix_flow"]["step"]), {form["step_id"]})

    def test_card_survives_a_restart(self):
        """A reboot must not silently hide a still-broken integration.

        is_persistent defaults to False, which would drop the card on restart
        and not re-raise it until the refresh loop failed the threshold again.
        """
        self.mod._start_reauth_if_idle(_Hass(), _Entry())
        self.assertTrue(self.registry.created[0]["is_persistent"])

    def test_card_carries_the_entry_id_for_the_flow(self):
        """The repair flow needs to know which entry to update."""
        self.mod._start_reauth_if_idle(_Hass(), _Entry(entry_id="E9"))
        self.assertEqual(self.registry.created[0]["data"]["entry_id"], "E9")

    def test_card_names_the_affected_entry(self):
        """A user with more than one vehicle must know which one broke."""
        self.mod._start_reauth_if_idle(_Hass(), _Entry(title="XPENG 123456"))
        placeholders = self.registry.created[0]["translation_placeholders"]
        self.assertEqual(placeholders["entry"], "XPENG 123456")
        self.assertIn("vin", placeholders)

    def test_reauth_prompt_still_starts(self):
        """The card is additional to the reauth prompt, not a replacement."""
        entry = _Entry()
        self.mod._start_reauth_if_idle(_Hass(), entry)
        self.assertEqual(entry.reauth_started, 1)

    def test_no_second_prompt_while_one_is_pending(self):
        hass = _Hass(pending_flows=[{
            "context": {"source": "reauth", "entry_id": "E1"}
        }])
        entry = _Entry(entry_id="E1")
        self.mod._start_reauth_if_idle(hass, entry)
        self.assertEqual(entry.reauth_started, 0, "must not stack reauth flows")

    def test_successful_refresh_clears_the_card(self):
        """Otherwise the user stares at a problem they already fixed."""
        self.mod._clear_reauth_repair(_Hass(), _Entry())
        self.assertIn(("xpeng", "reauth_required_E1"), self.registry.deleted)

    def test_it_clears_home_assistants_own_card_too(self):
        """HA's reauth card is only cleared by HA's own flow, so clear it here.

        Measured 2026-10-17: the card was raised at 11:50, the unattended renewal
        app imported a fresh pair at 11:54, the entities worked again - and the
        card was still in Settings -> Repairs. The id is HA's, spelled out in the
        code and asserted here against the exact string the live registry showed
        for this entry.

        The *domain* matters as much as the id. ``async_start_reauth`` files the
        card under Home Assistant's own domain and names the integration only as
        ``issue_domain``; the registry is keyed by the pair (domain, issue_id), so
        deleting the right id under "xpeng" matches nothing and silently does
        nothing. That is what 0.6.11 shipped, and the card it failed to delete was
        still on the live install on 2026-10-20 - three days and many renewals
        later - filed under "homeassistant" with issue_domain "xpeng". Asserting
        the domain is the half that was missing.
        """
        entry = _Entry(entry_id="01M4SK7V1B95KZFPGFGZGK0CM9")
        self.assertEqual(
            self.mod._ha_reauth_issue_id(entry),
            "config_entry_reauth_xpeng_01M4SK7V1B95KZFPGFGZGK0CM9",
        )
        self.mod._clear_reauth_repair(_Hass(), entry)
        self.assertIn(
            ("homeassistant", "config_entry_reauth_xpeng_01M4SK7V1B95KZFPGFGZGK0CM9"),
            self.registry.deleted,
            "HA's reauth card is filed under HA's domain, not the integration's",
        )
        # And our own card still goes under our own domain.
        self.assertIn(("xpeng", "reauth_required_01M4SK7V1B95KZFPGFGZGK0CM9"), self.registry.deleted)

    def test_a_session_success_ends_the_failure_run(self):
        """A later failure run must wait the full renewal window again.

        The session-ok callback (CONNACK, an unrefused drop) reports success far
        more often than a mint does; if it left the old run's start in place, the
        next run could raise the re-onboarding card at its fifth failure.
        """
        refresh_state = {
            "consecutive_failures": 3, "first_failure_at": 1000.0, "last_error": "x",
        }
        self.mod._record_credential_success(refresh_state)
        self.assertEqual(refresh_state["consecutive_failures"], 0)
        self.assertFalse(refresh_state["first_failure_at"])

    def test_translation_keys_match_the_code(self):
        """The card and the flow must have text for every key they reference.

        Home Assistant resolves issue titles and fix-flow steps by
        translation_key + step_id. A typo here yields a blank card or a form
        with no labels, which looks like a broken integration rather than a
        translation bug - so assert the contract directly.
        """
        strings = json.loads((COMPONENT / "strings.json").read_text())
        issues = strings.get("issues") or {}

        # the keys _raise_reauth_repair can emit
        for key in ("login_expired", "credentials_rejected"):
            self.assertIn(key, issues, f"issues.{key} missing from strings.json")
            entry = issues[key]
            self.assertIn("title", entry)

            # the description text lives under the fix flow's step
            fix = entry.get("fix_flow") or {}
            step = (fix.get("step") or {}).get("confirm")
            self.assertIsNotNone(
                step,
                f"issues.{key}.fix_flow.step.confirm missing "
                "(repairs.py shows step_id='confirm')",
            )
            self.assertIn("description", step)
            self.assertIn("data", step)

            # placeholders the code supplies must appear in the title
            for placeholder in ("entry", "vin"):
                self.assertIn(
                    "{" + placeholder + "}",
                    entry["title"],
                    f"issues.{key}.title does not use {{{placeholder}}}",
                )

    def test_card_does_not_leak_the_full_vin(self):
        """A Repairs card ends up in screenshots; hide the identifying tail.

        Positions 12-17 are what makes a VIN unique to one car, so the card
        shows them masked. The entry title already names the vehicle, so this
        loses nothing a user needs.
        """
        self.mod._start_reauth_if_idle(_Hass(), _Entry())
        vin = self.registry.created[0]["translation_placeholders"]["vin"]
        self.assertNotIn(
            "000001", vin,
            f"the repair card leaked the VIN serial: {vin!r}",
        )
        self.assertIn("*", vin, f"expected a masked VIN, got {vin!r}")

    def test_repair_card_failure_cannot_break_credential_handling(self):
        """A UI nicety must never take down the refresh path."""
        class Exploding(_FakeIssueRegistry):
            def async_create_issue(self, *a, **kw):
                raise RuntimeError("registry on fire")

        self.use_registry(Exploding())
        entry = _Entry()
        self.mod._start_reauth_if_idle(_Hass(), entry)
        self.assertEqual(entry.reauth_started, 1, "reauth must still happen")


class TheMintedCredentialsAreSaved(unittest.TestCase):
    """Login tokens renewed while minting must reach the config entry.

    ``_refresh_creds_sync`` used to drop them, so every mint repeated the
    refresh with the entry's stale copy.
    """

    mod = xpeng

    def _entry(self):
        entry = _Entry(data={"keep": "me"})
        entry.options = {}
        return entry

    def _plain_mint(self, tokens, create, expired):
        """A mint that needs no token renewal."""
        with mock.patch.object(
            self.mod, "_load_api_context", return_value=(tokens, {"t": 1})
        ), mock.patch.multiple(
            api, LoginExpiredError=expired, create_mqtt_account=create, create=True
        ):
            return self.mod._refresh_creds_sync(self._entry(), None)

    def test_refresh_creds_returns_the_refreshed_login_tokens(self):
        class Expired(Exception):
            pass

        old = {"accessToken": "OLD", "refreshToken": "OLD-R"}
        new = {"accessToken": "NEW", "refreshToken": "NEW-R"}
        account = {"clientId": "xmart:app:1:dev", "password": "P2"}
        seen = []

        def create(_config, _tenant, tokens):
            seen.append(tokens)
            if tokens is old:
                raise Expired("expired")
            return dict(account)

        with mock.patch.object(
            self.mod, "_load_api_context", return_value=(old, {"t": 1})
        ), mock.patch.object(
            self.mod, "_refresh_login_tokens_sync", return_value=new
        ), mock.patch.multiple(
            api, LoginExpiredError=Expired, create_mqtt_account=create, create=True
        ):
            creds = self.mod._refresh_creds_sync(self._entry(), None)
            self.assertEqual(creds["_refreshed_tokens"], new)
            self.assertEqual(creds["password"], "P2")
            self.assertEqual(seen, [old, new], "the retry must use the new tokens")
        self.assertNotIn("_refreshed_tokens", self._plain_mint(new, create, Expired))

    def test_one_update_saves_the_credential_and_the_login_tokens(self):
        updates = []
        hass = types.SimpleNamespace(
            config_entries=types.SimpleNamespace(
                async_update_entry=lambda entry, data: updates.append(data)
            )
        )
        refresh_state = {}
        tokens = {"accessToken": "NEW"}
        with mock.patch.object(self.mod, "async_dispatcher_send") as send:
            self.mod._write_minted_to_entry(
                hass,
                self._entry(),
                refresh_state,
                {"password": "P2", "clientId": "cid", "_refreshed_tokens": tokens},
            )
            send.assert_called_once_with(hass, "xpeng_tokens_updated_E1")
            send.reset_mock()
            self.mod._write_minted_to_entry(hass, self._entry(), {}, {"password": "P3"})
            send.assert_not_called()
        updates.pop()
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0][self.mod.CONF_LOGIN_TOKENS], tokens)
        self.assertEqual(updates[0][self.mod.CONF_PASSWORD], "P2")
        self.assertEqual(updates[0][self.mod.CONF_CLIENT_ID], "cid")
        self.assertEqual(updates[0]["keep"], "me")
        self.assertTrue(refresh_state["skip_reload"])

    def test_an_unchanged_credential_leaves_the_reload_flag_alone(self):
        """No update fires no listener, so a set flag would eat the next reload."""
        entry = self._entry()
        entry.data = {self.mod.CONF_PASSWORD: "P2"}
        hass = types.SimpleNamespace(
            config_entries=types.SimpleNamespace(
                async_update_entry=lambda *a, **kw: self.fail("nothing changed")
            )
        )
        refresh_state = {}
        self.mod._write_minted_to_entry(hass, entry, refresh_state, {"password": "P2"})
        self.assertNotIn("skip_reload", refresh_state)


class OnARunningEntry(unittest.IsolatedAsyncioTestCase):
    """XPENG has retired the access token; `refusal` is its answer to a renewal."""

    refusal = None

    async def asyncSetUp(self):
        rc.ISSUES.clear()
        for name, answer in (("get_vehicles", {"return_value": {}}),
                             ("create_mqtt_account", {"side_effect": self.mint}),
                             ("refresh_login_tokens", {"side_effect": self.renew})):
            self.enterContext(mock.patch.object(api, name, **answer))
        self.valid = "access-1"

    def mint(self, config, tenant, tokens):
        if tokens["accessToken"] != self.valid:
            raise errors.LoginExpiredError(12010101)
        return rc.account(password=f"secret-{self.valid}")

    def renew(self, config, tenant, tokens):
        if self.refusal:
            raise self.refusal
        self.valid = "renewed"
        return {**tokens, "accessToken": self.valid}

    def test_no_other_function_mints(self):
        """A new caller needs its own path in the test of every mint below."""
        tree = ast.parse((COMPONENT / "__init__.py").read_text(encoding="utf-8"))
        minters = set()

        def visit(node, scope):
            for child in ast.iter_child_nodes(node):
                named = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                if isinstance(child, ast.Name) and child.id in (
                        "_refresh_creds_sync", "_mint_with_lock"):
                    minters.add(scope)
                visit(child, child.name if named else scope)

        visit(tree, None)
        self.assertEqual(minters, {
            "async_setup_entry", "_mint_for_connect", "_refresh_mqtt_creds",
            "_rebuild_session", "_handle_auth_failure", "_mint_with_lock"})

    async def test_reauth_waits_for_the_unattended_renewal(self):
        """A few quick failures must not outrun a renewal that takes minutes.

        The failures arrive every 45-60s, so five of them is five minutes, while a
        renewal app check plus a slider-captcha login took eleven. Asking first
        raises a re-onboarding card for credentials that fix themselves.
        """
        entry = rc.entry()
        hass = rc.Hass(entry)
        async with rc.running(xpeng, hass, entry) as live:
            state = live["refresh_state"]

            async def fail():
                state["last_attempt"] = -1e9
                await xpeng._handle_auth_failure(
                    hass, entry, live["mqtt_client"], rc.VIN, state)
                return any(issue.startswith("reauth_required") for _, issue in rc.ISSUES)

            self.valid, self.refusal = "retired", errors.LoginExpiredError(12010202)
            state["consecutive_failures"] = 9
            self.assertFalse(await fail(), "the first failure only starts the clock")
            self.assertAlmostEqual(state["first_failure_at"], time.time(), delta=5)
            state["first_failure_at"] = time.time() - 590
            self.assertFalse(await fail())
            state["first_failure_at"] = time.time() - 600
            self.assertTrue(await fail())
            self.refusal = None
            self.assertFalse(await fail())
            self.assertFalse(state["first_failure_at"])

    async def test_every_mint_saves_the_credential_and_the_login_tokens(self):
        """A path that mints without saving repeats the refresh with stale tokens."""
        async def at_setup(hass, entry, live, timers):
            pass  # rc.running did it

        async def before_a_connect(hass, entry, live, timers):
            provider = live["mqtt_client"].set_credentials_provider.call_args.args[0]
            minted = await hass.async_add_executor_job(provider)
            self.assertEqual(minted["password"], "secret-renewed")

        async def refresh_timer(hass, entry, live, timers):
            live["mqtt_client"].connected = False
            await timers["_refresh_mqtt_creds"](None)

        async def watchdog(hass, entry, live, timers):
            client = live["mqtt_client"]
            client.last_state_msg_ts = client.last_msg_ts = time.time() - 900
            client.last_meaningful_state_ts = time.time()
            await timers["_silence_watchdog_locked"](None)
            client.reconnect.assert_called()

        async def refused_connect(hass, entry, live, timers):
            live["refresh_state"]["last_attempt"] = -1e9
            await xpeng._handle_auth_failure(
                hass, entry, live["mqtt_client"], rc.VIN, live["refresh_state"])

        for path in (at_setup, before_a_connect, refresh_timer, watchdog, refused_connect):
            with self.subTest(path.__name__):
                self.valid = "retired" if path is at_setup else "access-1"
                timers, entry = {}, rc.entry(entry_id=path.__name__)
                hass = rc.Hass(entry)

                def track(hass, action, interval):
                    timers[action.__name__] = action
                    return lambda: None

                with mock.patch.object(xpeng, "async_track_time_interval", track):
                    async with rc.running(xpeng, hass, entry) as live:
                        if path is not at_setup:
                            self.valid = "retired"
                        await path(hass, entry, live, timers)
                        await rc.settle(hass)
                self.assertEqual(entry.data["password"], "secret-renewed")
                self.assertEqual(entry.data["login_tokens"]["accessToken"], "renewed")


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main(verbosity=2)
