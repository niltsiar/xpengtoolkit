#!/usr/bin/env python3
"""What the sign-in, Repairs and options forms store in an entry."""
from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import importlib
import unittest

import _real_component as rc

rc.install()
config_flow = importlib.import_module("custom_components.xpeng.config_flow")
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


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main()
