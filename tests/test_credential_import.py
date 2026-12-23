#!/usr/bin/env python3
"""What an imported pair must prove before it replaces the login of an entry."""
from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import importlib
import json
import types
import unittest
from unittest import mock

import _real_component as rc

xpeng = rc.install()
api = importlib.import_module("custom_components.xpeng.xpeng_api")
config_flow = importlib.import_module("custom_components.xpeng.config_flow")
errors = importlib.import_module("custom_components.xpeng.xpeng_errors")
login_state = importlib.import_module("custom_components.xpeng.login_state")
repairs = importlib.import_module("custom_components.xpeng.repairs")

OTHER_VIN = "L1NNSGHA1SB000002"
OPTIONS = {"scan_interval": 17, "mqtt_refresh_interval": 33, "rest_scan_interval": 444,
           "abrp_token": "kept"}


def pair(**tokens):
    return {"tokens_json": json.dumps({"json": rc.tokens(access="imported", **tokens)}),
            "tenant_json": json.dumps(rc.tenant())}


def user(admin):
    return types.SimpleNamespace(
        id="user", is_admin=admin,
        permissions=types.SimpleNamespace(check_entity=lambda *args: True))


class ImportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        login_state._STATES.clear()
        rc.ISSUES.clear()
        self.mint = self.patch("create_mqtt_account", return_value=rc.account())
        self.refresh = self.patch("refresh_login_tokens")
        self.patch("get_authenticated_data", return_value=None)

    def patch(self, name, **behavior):
        patcher = mock.patch.object(api, name, **behavior)
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def service(self, hass, admin=True, **data):
        """Call xpeng.import_credentials as this user."""
        hass.users = {"user": user(admin)}
        registry = types.SimpleNamespace(entities={"lock.car": types.SimpleNamespace(
            platform="xpeng", config_entry_id="entry-1", entity_id="lock.car")})
        gate = importlib.import_module("custom_components.xpeng.command_gate")
        with mock.patch.object(gate.er, "async_get", lambda hass: registry), \
                mock.patch("custom_components.xpeng.frontend.async_setup_card", mock.AsyncMock()):
            await xpeng.async_setup(hass, {})
            return await hass.services.handlers["import_credentials"](
                types.SimpleNamespace(data=data, context=types.SimpleNamespace(user_id="user")))

    async def refused(self, reason, hass, **call):
        before = dict(hass.config_entries.entries["entry-1"].data)
        with self.assertRaisesRegex(rc.HomeAssistantError, reason) as raised:
            await self.service(hass, **call)
        # Unauthorized is an HTTP 401, which counts toward the IP ban.
        self.assertNotIsInstance(raised.exception, rc.Unauthorized)
        self.assertEqual(hass.config_entries.entries["entry-1"].data, before)

    # The caller of the service

    async def test_a_user_without_admin_rights_can_renew_and_learns_nothing(self):
        for held in (rc.tokens(), None):
            entry = rc.entry()
            if held is None:  # an old entry that reads its pair from files
                del entry.data["login_tokens"]
            hass = rc.Hass(entry)
            answer = await self.service(hass, admin=False, entry_id="entry-1", **pair())
            self.assertEqual(entry.data["login_tokens"]["accessToken"], "imported")
            self.assertEqual(answer, {"entry_id": "entry-1", "renewed": True})

    async def test_a_user_without_admin_rights_cannot_change_the_account(self):
        await self.refused(
            "account_mismatch", rc.Hass(rc.entry()), admin=False, **pair(uid="other"))
        # The file claims the right account, but XPENG names another one.
        self.mint.return_value = rc.account(uid="other")
        await self.refused("account_mismatch", rc.Hass(rc.entry()), admin=False, **pair())

    async def test_a_user_without_admin_rights_needs_an_answer_of_xpeng(self):
        self.mint.side_effect = ConnectionError("timed out")
        await self.refused("pair_not_tested", rc.Hass(rc.entry()), admin=False, **pair())

    async def test_a_user_who_may_not_control_the_car_is_refused_without_a_401(self):
        entry = rc.entry()
        hass = rc.Hass(entry, rc.entry(entry_id="entry-2"))
        await self.refused("may not control", hass, admin=False, entry_id="entry-2", **pair())

    async def test_an_entry_of_another_integration_is_no_target(self):
        entry = rc.entry()
        entry.domain = "other"
        await self.refused("No XPENG config entry", rc.Hass(entry), entry_id="entry-1", **pair())

    # The pair

    async def test_a_refused_pair_changes_nothing_on_every_path(self):
        self.mint.side_effect = errors.LoginExpiredError(12010202)
        await self.refused("pair_refused", rc.Hass(rc.entry()), **pair())
        for entry in (rc.entry(), None):
            hass = rc.Hass(*([entry] if entry else []))
            form = await self.import_form(hass, entry, pair())
            self.assertEqual(form["errors"], {"base": "pair_refused"})
        entry = rc.entry()
        form = await self.repair(rc.Hass(entry), entry, pair())
        self.assertEqual(form["errors"], {"base": "pair_refused"})
        self.assertEqual(entry.data["login_tokens"]["accessToken"], "access-1")

    async def test_a_pair_with_an_aged_access_token_is_renewed_and_imported(self):
        self.mint.side_effect = [errors.LoginExpiredError(12010101), rc.account()]
        self.refresh.return_value = {"accessToken": "renewed", "refreshToken": "next"}
        entry = rc.entry()
        await self.service(rc.Hass(entry), **pair())
        self.assertEqual(entry.data["login_tokens"]["accessToken"], "renewed")
        self.assertEqual(entry.data["login_tokens"]["vin"], rc.VIN)

    async def test_files_that_do_not_belong_together_change_nothing(self):
        # The keys of the tenant do not open the tokens.
        self.mint.side_effect = KeyError("key index 9 not in tenant key pool")
        await self.refused("invalid_tenant", rc.Hass(rc.entry()), **pair())
        entry = rc.entry()
        for show in (self.import_form, self.repair):
            form = await show(rc.Hass(entry), entry, pair())
            self.assertEqual(form["errors"], {"base": "invalid_tenant"})

    async def test_a_renewed_pair_is_kept_when_xpeng_does_not_answer_the_mint(self):
        # The renewal spent the refresh token of the file.
        self.mint.side_effect = [
            errors.LoginExpiredError(12010101), ConnectionError("timed out")]
        self.refresh.return_value = {"accessToken": "renewed", "refreshToken": "next"}
        entry = rc.entry()
        await self.service(rc.Hass(entry), admin=False, **pair())
        self.assertEqual(entry.data["login_tokens"]["accessToken"], "renewed")

    async def test_a_second_setup_of_a_car_does_not_touch_its_login(self):
        hass = rc.Hass(rc.entry())
        with self.assertRaisesRegex(rc.AbortFlow, "already_configured"):
            await self.import_form(hass, None, pair())
        self.mint.assert_not_called()

    async def test_a_refused_first_setup_does_not_reserve_the_car(self):
        # Home Assistant blocks a second flow while an open one holds the unique id.
        self.mint.side_effect = errors.LoginExpiredError(12010202)
        flow = config_flow.XPengConfigFlow()
        flow.hass, flow.context = rc.Hass(), {}
        form = await flow.async_step_import_tokens()
        await flow.async_step_import_tokens(rc.submit(form, pair()))
        self.assertIsNone(getattr(flow, "unique_id", None))

    async def test_a_pair_of_another_car_is_refused_on_every_path(self):
        await self.refused("vin_mismatch", rc.Hass(rc.entry()), **pair(vin=OTHER_VIN))
        await self.refused("vin_mismatch", rc.Hass(rc.entry()), vin=OTHER_VIN, **pair(vin=""))
        entry = rc.entry()
        for show in (self.import_form, self.repair):
            form = await show(rc.Hass(entry), entry, pair(vin=OTHER_VIN))
            self.assertEqual(form["errors"], {"base": "vin_mismatch"})
        self.assertEqual(entry.data["login_tokens"]["accessToken"], "access-1")
        self.mint.assert_not_called()

    async def test_both_forms_of_the_token_file_import(self):
        for extra in ({}, {"mqttAccount": rc.account(password="from-the-tool")}):
            entry = rc.entry()
            await self.service(rc.Hass(entry), **pair(**extra))
            self.assertEqual(entry.data["password"], "minted")

    async def test_a_form_import_goes_on_without_an_answer(self):
        self.mint.side_effect = ConnectionError("timed out")
        entry = rc.entry()
        result = await self.import_form(rc.Hass(entry), entry, pair())
        self.assertEqual(result["reason"], "reauth_successful")
        self.assertEqual(entry.data["login_tokens"]["accessToken"], "imported")

    # What the running entry does with it

    async def test_an_accepted_pair_is_minted_once_and_counts_as_success(self):
        entry = rc.entry()
        hass = rc.Hass(entry)
        await self.import_form(hass, entry, pair())
        async with rc.running(xpeng, hass, entry) as live:
            self.assertTrue(live["refresh_state"]["last_success_at"])
        self.assertEqual(self.mint.call_count, 1)

    async def test_only_a_tested_pair_counts_as_success_on_the_running_client(self):
        for accepted in (True, False):
            entry = rc.entry()
            hass = rc.Hass(entry)
            async with rc.running(xpeng, hass, entry) as live:
                live["refresh_state"].update(last_success_at=None, last_error="old")
                self.mint.side_effect = None if accepted else ConnectionError("timed out")
                await self.service(hass, **pair())
                self.assertEqual(bool(live["refresh_state"]["last_success_at"]), accepted)
                self.assertEqual(hass.config_entries.reloads, [])
            self.mint.side_effect = None

    # The forms

    async def import_form(self, hass, entry, answers):
        flow = config_flow.XPengConfigFlow()
        flow.hass, flow.context = hass, {"entry_id": entry.entry_id} if entry else {}
        form = await (flow.async_step_reauth() if entry else flow.async_step_import_tokens())
        return await flow.async_step_import_tokens(rc.submit(form, answers))

    async def repair(self, hass, entry, answers):
        flow = repairs.ReauthRequiredRepairFlow()
        flow.hass, flow.data = hass, {"entry_id": entry.entry_id}
        form = await flow.async_step_init()
        return await flow.async_step_confirm(rc.submit(form, answers))

    async def test_a_reauth_and_a_repair_keep_every_option(self):
        for show in (self.import_form, self.repair):
            entry = rc.entry(**OPTIONS)
            hass = rc.Hass(entry)
            xpeng._raise_reauth_repair(hass, entry, "login_expired")
            await show(hass, entry, pair())
            self.assertEqual({key: entry.options[key] for key in OPTIONS}, OPTIONS)
            self.assertEqual(entry.data["login_tokens"]["accessToken"], "imported")
            self.assertEqual(rc.ISSUES, set())


class AnswerTests(unittest.TestCase):
    """Which failed answers of XPENG refuse the pair, and which only fail."""

    def outcome(self, call, answer):
        with mock.patch.object(api, "_send_api_request", return_value=answer), \
                mock.patch.object(api, "build_mqtt_signed_headers", return_value=({}, {})), \
                mock.patch.object(api, "build_authenticated_headers", return_value=({}, {})), \
                self.assertRaises(Exception) as raised:
            call(None, api.deserialize_tenant(rc.tenant()), rc.tokens())
        return type(raised.exception)

    def test_only_a_verdict_of_xpeng_refuses_the_pair(self):
        def answer(status, **body):
            return {"status": status, "body": json.dumps(body)}

        for call in (api.create_mqtt_account, api.refresh_login_tokens):
            for expected, response in (
                (errors.XPengRefusedError, answer(200, code=12030001, msg="no")),
                (errors.XPengRefusedError, answer(403, code=12030001, msg="no")),
                (ConnectionError, answer(200, code=500, msg="busy")),
                (ConnectionError, answer(503, code=12030001)),
                (ConnectionError, {"error": "timed out"}),
            ):
                with self.subTest(call.__name__, response=response):
                    self.assertIs(self.outcome(call, response), expected)


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main()
