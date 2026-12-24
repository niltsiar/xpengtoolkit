#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Window and charge-port controls, after the P7+ measurements.

    python3 tests/test_p7plus_controls.py
    python3 -m unittest discover -s tests -v

Why this exists. Measured on a P7+ (2026-10-22, reported in the DrazorV fork):
the window buttons and services were publishing the *charge-port* commands.
``close_windows`` sent service_type 4 / cmd_type 3 / cmd_value 1, byte-identical
to ``open_charge_port``; ``vent_windows`` sent the close-charge-port payload.
Neither moved a window. The only window command observed to do anything is
service_type 12 / cmd_type 1 / cmd_value 2, and it *vents*.

So this pins three things:
  * the verified window command is the one sent, for both the buttons and the
    ``xpeng.vent_windows`` service;
  * window closing uses the recovered official app command, not a charge-port command;
  * a car with a manual flap can turn the charge-port controls off, and the
    buttons, the services and the strings all honour that one answer.
"""

from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _import_isolation import ImportIsolation  # noqa: E402

_IMPORTS = ImportIsolation()

import importlib
import json
import unittest

import _component
import _real_component as rc

xpeng = rc.install()
config_flow = importlib.import_module("custom_components.xpeng.config_flow")
const = importlib.import_module("custom_components.xpeng.const")
charge_port = importlib.import_module("custom_components.xpeng.charge_port")

COMPONENT = _component.component_dir()
CHARGE_PORT = {"open_charge_port", "close_charge_port"}


class WindowCommands(unittest.IsolatedAsyncioTestCase):
    async def test_buttons_and_services_send_the_window_command(self):
        """Service 12, never the charge port on service 4: 1 closes, 2 vents."""
        hass, data = await rc.live(self, xpeng)
        buttons = await rc.platform_entities(xpeng, hass, "button")
        for name, value in (("close_windows", 1), ("vent_windows", 2), ("open_windows", 2)):
            with self.subTest(name):
                data["mqtt_client"].send_command_wait.reset_mock()
                await buttons[name].async_press()
                await rc.call_service(hass, name)
                self.assertEqual(
                    rc.commands(data), [(12, {"cmd_type": 1, "cmd_value": value})] * 2)


class ChargePortControlsOption(unittest.IsolatedAsyncioTestCase):
    """One owner-supplied answer, honoured by entities, services and strings."""

    def test_default_is_on_and_only_an_explicit_off_turns_it_off(self):
        self.assertTrue(charge_port.controls_enabled(None))
        self.assertTrue(charge_port.controls_enabled({}))
        self.assertTrue(charge_port.controls_enabled({"charge_port_controls": True}))
        self.assertTrue(charge_port.controls_enabled({"charge_port_controls": "yes"}))
        self.assertFalse(charge_port.controls_enabled({"charge_port_controls": False}))
        for off in ("0", "false", "no", "off", ""):
            with self.subTest(off=off):
                self.assertFalse(
                    charge_port.controls_enabled({"charge_port_controls": off})
                )

    def test_the_integration_stores_the_key_that_the_rule_reads(self):
        self.assertEqual(
            const.CONF_CHARGE_PORT_CONTROLS, charge_port.CHARGE_PORT_CONTROLS_OPTION)

    async def test_the_buttons_and_services_follow_the_option(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                hass, data = await rc.live(self, xpeng, charge_port_controls=enabled)
                buttons = await rc.platform_entities(xpeng, hass, "button")
                self.assertEqual(CHARGE_PORT & set(buttons), CHARGE_PORT if enabled else set())
                for service, value in (("open_charge_port", 1), ("close_charge_port", 0)):
                    if enabled:
                        await rc.call_service(hass, service)
                        self.assertEqual(
                            rc.commands(data)[-1], (4, {"cmd_type": 3, "cmd_value": value}))
                        continue
                    with self.assertRaises(rc.HomeAssistantError) as refused:
                        await rc.call_service(hass, service)
                    self.assertEqual(
                        refused.exception.translation_key, "charge_port_control_disabled")
                    self.assertEqual(rc.commands(data), [])

    async def test_the_configure_form_shows_the_stored_answer(self):
        for stored, shown in (({}, True), ({"charge_port_controls": False}, False)):
            with self.subTest(stored=stored):
                flow = config_flow.XPengOptionsFlow()
                flow.config_entry = rc.Entry({"vin": rc.VIN}, stored)
                form = await flow.async_step_init()
                self.assertIs(rc.submit(form)["charge_port_controls"], shown)

    def test_the_strings_exist_in_both_files(self):
        for name in ("strings.json", "translations/en.json"):
            data = json.loads((COMPONENT / name).read_text())
            init = data["options"]["step"]["init"]
            with self.subTest(name):
                self.assertIn("charge_port_controls", init["data"])
                self.assertIn("charge_port_controls", init["data_description"])
                self.assertNotIn("window_command_unverified", data["exceptions"])
                self.assertIn("charge_port_control_disabled", data["exceptions"])


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main(verbosity=2)
