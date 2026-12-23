#!/usr/bin/env python3
"""What the sign-in, Repairs and options forms store in an entry."""
from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import importlib
import os
import tempfile
import unittest
from unittest import mock

import _real_component as rc

xpeng = rc.install()
api = importlib.import_module("custom_components.xpeng.xpeng_api")
config_flow = importlib.import_module("custom_components.xpeng.config_flow")
google = importlib.import_module("custom_components.xpeng.google_login")
policy = importlib.import_module("custom_components.xpeng.command_policy")
repairs = importlib.import_module("custom_components.xpeng.repairs")

CUSTOM = {
    **policy.CommandPolicy.from_preset("read_only").to_options(),
    policy.GROUP_CHARGING: policy.PERM_FULL,
    "command_mode": "custom",
}


def custom_entry(**data):
    return rc.Entry({"vin": rc.VIN, "auth_method": "import", **data}, CUSTOM)


def flow_for(hass, entry=None):
    flow = config_flow.XPengConfigFlow()
    flow.hass = hass
    flow.context = {"entry_id": entry.entry_id} if entry else {}
    return flow


def modes(form):
    fields = form["data_schema"].schema
    marker = rc.form_fields(form)["command_mode"]
    return [option["value"] for option in fields[marker].options]


class CustomPolicyTests(unittest.IsolatedAsyncioTestCase):
    def groups(self, options):
        return {group: options[group] for group in policy.ALL_GROUPS}

    async def test_an_untouched_custom_form_keeps_the_stored_groups(self):
        entry = custom_entry()
        form = await flow_for(rc.Hass(entry), entry).async_step_reauth()
        self.assertIn("custom", modes(form))
        written = config_flow._submitted_option_writes(rc.submit(form, {"allow_wake": False}))
        merged = {**entry.options, **written}
        self.assertEqual(self.groups(merged), self.groups(CUSTOM))
        self.assertIs(merged["allow_wake"], False)

    async def test_a_preset_chosen_on_a_custom_entry_replaces_the_groups(self):
        written = config_flow._submitted_option_writes({"command_mode": "safe"})
        self.assertEqual(self.groups(written), policy.PRESETS["safe"])
        # The form said nothing about waking, so the stored answer stays.
        self.assertNotIn("allow_wake", written)

    async def test_a_first_setup_does_not_offer_custom(self):
        form = await flow_for(rc.Hass()).async_step_import_tokens()
        self.assertEqual(modes(form), list(policy.SELECTABLE_PRESETS))

    async def test_an_unknown_preset_never_opens_the_car(self):
        for name in ("custom", "nonsense"):
            self.assertEqual(policy.CommandPolicy.from_preset(name).mode, "safe_plus")


class OptionsFormTests(unittest.IsolatedAsyncioTestCase):
    TEXTS = {key: f"stored-{key}" for key in (
        "cardata_evconduit_url", "cardata_evconduit_key", "teslamate_provider_token",
        "mqtt_listener_topics", "capture_path", "capture_topics", "token_file",
        "tenant_file", "cert_dir", "iccid", "abrp_token")}

    async def save(self, stored, change):
        """Show the options form, let ``change`` edit what it shows, and save it."""
        flow = config_flow.XPengOptionsFlow()
        flow.config_entry = rc.Entry(
            {"vin": rc.VIN}, {"command_mode": "full", "configured_device_id": "kept", **stored})
        form = await flow.async_step_init()
        shown = {
            key: marker.description["suggested_value"]
            for key, marker in rc.form_fields(form).items() if marker.description
        }
        self.enterContext(mock.patch(
            "custom_components.xpeng.mqtt_client.missing_cert_files", return_value=[]))
        self.enterContext(mock.patch.object(config_flow, "valid_token", return_value=True))
        change(shown)
        return await flow.async_step_init(rc.submit(form, shown))

    async def test_an_untouched_form_keeps_every_option(self):
        stored = {**self.TEXTS, "scan_interval": 77, "teslamate_provider_enabled": True}
        saved = (await self.save(stored, lambda shown: None))["data"]
        self.assertEqual({key: saved[key] for key in stored}, stored)
        self.assertEqual(saved["configured_device_id"], "kept")

    async def test_an_emptied_text_field_is_stored_empty(self):
        # Home Assistant drops the key of a text field that the user emptied.
        saved = (await self.save(
            {**self.TEXTS, "scan_interval": 77}, lambda shown: shown.clear()))["data"]
        self.assertEqual({key: saved[key] for key in self.TEXTS},
                         dict.fromkeys(self.TEXTS, ""))
        self.assertEqual(saved["scan_interval"], 77)

    async def test_teslamate_does_not_start_without_a_token(self):
        form = await self.save(
            {"teslamate_provider_enabled": True},
            lambda shown: shown.pop("teslamate_provider_token", None))
        self.assertEqual(form["errors"], {"teslamate_provider_token": "token_required"})
        self.assertGreater(len(
            rc.form_fields(form)["teslamate_provider_token"].description["suggested_value"]), 20)

    async def test_an_empty_path_means_the_default_path(self):
        entry = rc.Entry({}, {"tenant_file": "", "token_file": __file__})
        with mock.patch.object(api, "load_login_tokens", return_value={}), \
                mock.patch.object(api, "load_tenant_cache", return_value={}) as tenant:
            xpeng._load_api_context(entry)
        tenant.assert_called_once_with(config_flow.DEFAULT_TENANT_FILE)


class SignInTests(unittest.IsolatedAsyncioTestCase):
    """The email and Google forms, with the XPENG side answered here."""

    def setUp(self):
        login = rc.tokens(access="new")
        for module, name, answer in (
            (api, "fetch_tenant", api.deserialize_tenant(rc.tenant())),
            (api, "login_get_state", {"xid": "x"}),
            (api, "login_send_code", {}),
            (api, "login_validate_code", {"xid": "x"}),
            (api, "login_password", login),
            (api, "create_mqtt_account", rc.account()),
            (google, "exchange_code", "id-token"),
            (google, "google_auth_login", login),
            (google, "decode_id_token_claims", {"email": "a@b.c"}),
        ):
            self.enterContext(mock.patch.object(module, name, return_value=answer))
        rc.ISSUES.clear()

    async def email(self, hass, **answers):
        flow = flow_for(hass)
        form = await flow.async_step_email_password(
            {"xpeng_email": "a@b.c", "xpeng_password": "p", "vin": rc.VIN})
        return await flow.async_step_email_code(
            rc.submit(form, {"email_code": "1", **answers}))

    async def google(self, hass, entry=None):
        flow = flow_for(hass, entry)
        form = await (flow.async_step_reauth() if entry else flow.async_step_google())
        answers = {"redirect_url": "x:/cb?code=THECODE", "vin": rc.VIN}
        return await flow.async_step_google(rc.submit(form, answers))

    async def test_a_second_setup_of_a_car_says_already_configured(self):
        for sign_in in (self.email, self.google):
            with self.subTest(sign_in.__name__), \
                    self.assertRaisesRegex(rc.AbortFlow, "already_configured"):
                await sign_in(rc.Hass(rc.entry()))

    async def test_the_email_setup_keeps_the_battery_size(self):
        created = await self.email(rc.Hass(), usable_battery_kwh=65.3)
        self.assertEqual(created["options"]["usable_battery_kwh"], 65.3)

    async def test_a_new_login_clears_the_repair_card(self):
        card = ("xpeng", "reauth_required_entry-1")
        entry = rc.entry()
        hass = rc.Hass(entry)
        entry.data["auth_method"] = "google"
        rc.ISSUES.add(card)
        self.assertEqual((await self.google(hass, entry))["reason"], "reauth_successful")
        self.assertNotIn(card, rc.ISSUES)

        with tempfile.TemporaryDirectory() as folder:
            entry.data.update(auth_method="email", xpeng_email="a@b.c", xpeng_password="p")
            entry.options["token_file"] = os.path.join(folder, "tokens.json")
            rc.ISSUES.add(card)
            flow = flow_for(hass, entry)
            await flow.async_step_reauth()
            done = await flow.async_step_reauth_confirm({"email_code": "1"})
            self.assertEqual(done["reason"], "reauth_successful")
            self.assertNotIn(card, rc.ISSUES)
            # The file holds a live login.
            mode = os.stat(entry.options["token_file"]).st_mode & 0o777
            self.assertEqual(mode, 0o600)


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main()
