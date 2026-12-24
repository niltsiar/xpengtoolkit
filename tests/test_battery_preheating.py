#!/usr/bin/env python3
"""Battery preheating: the status sensor and the two commands behind it.

Issue #31 asked for two things the integration did not have. The car reports
``battery_keep_warm_status`` in every service-4 acknowledgement - the same flat
charge block as ``charge_status`` and ``max_range_charge`` - and
``_merge_command_state`` already folds that block into ``instant.charge``, so the
status was being received and then thrown away by having no entity to read it.
``docs/COMMAND_RESEARCH.md`` has carried ``startBatteryWarm``/``stopBatteryWarm``
as service 4, ``cmd_type`` 5, value 1/0 all along, but only ``send_raw_mqtt``
could reach it.

What is pinned here, because each failure is silent:

* the description's ``value_path`` is the field the car actually reports, and
  ``on_value`` is 1 - a wrong path leaves the sensor permanently unknown, which
  looks exactly like a car that never preheats;
* both services send ``cmd_type 5`` with 1 and 0, not the ``cmd_type 1`` pair
  that starts and stops a charge session. The two are neighbours in the same
  service-4 family and an off-by-one there would stop a charge instead of the
  heater;
* the services are registered through the policy gate, declared in the YAML and
  removed on unload, and belong to the charging group.

Run from the repo root:

    python3 tests/test_battery_preheating.py
"""

from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import importlib
import json
import pathlib
import re
import unittest
from types import SimpleNamespace
from unittest import mock

import _real_component as rc

xpeng = rc.install()
policy = importlib.import_module("custom_components.xpeng.command_policy")
services = importlib.import_module("custom_components.xpeng.services")

PKG = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "xpeng"
YAML = (PKG / "services.yaml").read_text(encoding="utf-8")

#: service: the ``cmd_value`` it sends with ``cmd_type`` 5.
SERVICES = {"start_battery_preheating": 1, "stop_battery_preheating": 0}

#: Verbatim service-4 acknowledgement, measured 2026-11-03. It is what
#: ``record_command_feedback`` hands the coordinator and what
#: ``_merge_command_state`` folds into ``instant.charge``.
ACK = {
    "msg": "Erfolgreich",
    "code": 200,
    "charge_status": 15,
    "battery_keep_warm_status": 1,
    "slow_charge_port_status": 2,
    "fast_charge_port_status": 2,
    "max_range_charge": 90,
}


def _yaml_block(name: str) -> str:
    match = re.search(rf"^{name}:\n(.*?)(?=^[a-z_]+:\n|\Z)", YAML, re.M | re.S)
    if not match:
        raise AssertionError(f"{name} is not in services.yaml")
    return match.group(1)


class SensorTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_sensor_shows_what_the_acknowledgement_carries(self):
        """Only 1 is on: 0 is off, and a value nobody has seen is not a yes."""
        hass, data = await rc.live(self, xpeng)
        sensor = (await rc.platform_entities(
            xpeng, hass, "binary_sensor"))["battery_preheating"]
        self.assertEqual(sensor.entity_description.translation_key, "battery_preheating")
        # Not "charging": the car can preheat with the pack full.
        self.assertEqual(sensor.entity_description.device_class, "running")
        self.assertIsNone(sensor.is_on)
        for value, shown in ((1, True), (0, False), (2, False)):
            with self.subTest(value=value):
                data["coordinator"].data = {"msg_content": {"instant": {
                    "charge": {**ACK, "battery_keep_warm_status": value}}}}
                self.assertIs(sensor.is_on, shown)


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_service_commands_the_heater_of_the_named_car(self):
        """``cmd_type`` 5. Its neighbour, 1, starts and stops a charge."""
        hass, first = await rc.live(self, xpeng)
        second = {**first, "mqtt_client": mock.MagicMock(
            **{"send_command_wait.side_effect": first["mqtt_client"].send_command_wait.side_effect})}
        hass.data["xpeng"]["entry-2"] = second
        registry = SimpleNamespace(
            async_get=lambda entity_id: SimpleNamespace(config_entry_id="entry-2"))
        for service, value in SERVICES.items():
            with self.subTest(service), mock.patch(
                    "homeassistant.helpers.entity_registry.async_get", return_value=registry):
                await rc.call_service(hass, service, vehicle_entity_id="lock.second")
                self.assertEqual(
                    rc.commands(second)[-1], (4, {"cmd_type": 5, "cmd_value": value}))
        self.assertEqual(rc.commands(first), [])

    async def test_an_unload_removes_both(self):
        hass, _ = await rc.live(self, xpeng)
        self.assertLessEqual(set(SERVICES), set(hass.services.handlers))
        await services.async_unload_services(hass)
        self.assertEqual(set(SERVICES) & set(hass.services.handlers), set())

    def test_their_policy_group_is_charging(self):
        for name in SERVICES:
            with self.subTest(service=name):
                self.assertEqual(
                    policy.service_group(name), policy.GROUP_CHARGING
                )

    def test_the_form_targets_a_vehicle(self):
        for name in SERVICES:
            with self.subTest(service=name):
                block = _yaml_block(name)
                self.assertIn("vehicle_entity_id:", block)
                self.assertIn("integration: xpeng", block)


class NamingTests(unittest.TestCase):
    def test_every_language_names_it(self):
        """A missing key falls back to English silently, so parity is checked."""
        for path in sorted((PKG / "translations").glob("*.json")):
            with self.subTest(language=path.stem):
                entity = json.loads(path.read_text(encoding="utf-8"))["entity"]
                self.assertIn("battery_preheating", entity["binary_sensor"])

    def test_strings_json_carries_the_same_key(self):
        for filename in ("strings.json", "translations/en.json"):
            with self.subTest(file=filename):
                entity = json.loads(
                    (PKG / filename).read_text(encoding="utf-8")
                )["entity"]
                self.assertEqual(
                    entity["binary_sensor"]["battery_preheating"]["name"],
                    "Battery preheating",
                )


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main()
