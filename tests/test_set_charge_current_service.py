#!/usr/bin/env python3
"""The ampere limit as a *service*, for scripts that drive more than one car.

0.6.39 exposed the AC charge current limit as a number entity. A script aiming a
call at a particular vehicle still had to go through ``number.set_value`` on that
vehicle's entity, which is awkward when the target is computed (a template, a
room, a loop over entries). This service takes the same optional
``vehicle_entity_id`` every other vehicle command takes.

What it must stay identical to is the entity: service 4, ``cmd_type 7``,
``cmd_value`` as the 1..27 index for 6..32 A - not ``cmd_type 2``, the percentage charge
limit and the neighbouring service's job.

Run from the repo root:

    python3 tests/test_set_charge_current_service.py
"""

from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import ast
import importlib
import pathlib
import re
import sys
import types
import unittest
from unittest import mock

import _real_component as rc

xpeng = rc.install()
api = importlib.import_module("custom_components.xpeng.xpeng_api")
policy = importlib.import_module("custom_components.xpeng.command_policy")
services = importlib.import_module("custom_components.xpeng.services")

PKG = pathlib.Path(__file__).resolve().parent.parent / "custom_components" / "xpeng"
YAML = (PKG / "services.yaml").read_text(encoding="utf-8")


def _yaml_block(name: str) -> str:
    """The text of one top-level service entry, up to the next one."""
    match = re.search(
        rf"^{name}:\n(.*?)(?=^[a-z_]+:\n|\Z)", YAML, re.M | re.S
    )
    if not match:
        raise AssertionError(f"{name} is not in services.yaml")
    return match.group(1)


class ServiceSchemaTests(unittest.TestCase):
    def test_only_a_whole_current_from_6_to_32_amperes_is_valid(self):
        """The schema of services.py, built with stand-ins that keep each rule."""
        source = ast.parse((PKG / "services.py").read_text(encoding="utf-8"))
        schema = next(node for node in source.body if isinstance(node, ast.Assign)
                      and node.targets[0].id == "SET_CHARGE_CURRENT_SCHEMA")
        rules = types.SimpleNamespace(
            Schema=dict, Optional=str, Required=str, Coerce=lambda kind: kind,
            Range=lambda min, max: range(min, max + 1), All=lambda *steps: steps)
        fields = eval(compile(ast.Expression(schema.value), "schema", "eval"),
                      {"vol": rules, "cv": mock.Mock()})
        self.assertEqual(set(fields), {"vehicle_entity_id", "current"})
        self.assertEqual(fields["current"], (int, range(6, 33)))

    def test_its_policy_group_is_charging(self):
        self.assertEqual(policy.service_group("set_charge_current"), policy.GROUP_CHARGING)


class ServiceFormTests(unittest.TestCase):
    def test_the_form_offers_amperes_and_the_vehicle(self):
        block = _yaml_block("set_charge_current")
        self.assertIn("vehicle_entity_id:", block)
        self.assertIn("current:", block)
        self.assertIn("min: 6", block)
        self.assertIn("max: 32", block)
        self.assertIn('unit_of_measurement: A', block)
        # The neighbouring percentage service keeps its own bounds.
        self.assertNotIn("limit:", block)

    def test_the_description_warns_about_silent_ignores(self):
        """A 200 does not mean applied; the docs for the field must say so."""
        block = _yaml_block("set_charge_current").lower()
        self.assertIn("acknowledges", block)
        self.assertIn("confirm", block)


class ServiceCallTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_named_car_gets_the_current_as_the_index_of_the_app(self):
        """Amperes on cmd_type 7 - not cmd_type 2, which is the percentage."""
        self.enterContext(mock.patch.object(api, "get_vehicles", return_value={}))
        self.enterContext(mock.patch.object(
            api, "create_mqtt_account", return_value=rc.account()))
        entries = rc.entry(command_mode="full"), rc.entry(
            entry_id="entry-2", command_mode="full")
        hass = rc.Hass(*entries)
        cars = types.SimpleNamespace(async_get=lambda entity_id: types.SimpleNamespace(
            config_entry_id=entity_id.partition(".")[2]))
        self.enterContext(mock.patch.object(
            sys.modules["homeassistant.helpers.entity_registry"], "async_get",
            return_value=cars))
        with mock.patch.object(hass.services, "async_register",
                               wraps=hass.services.async_register) as registered:
            clients = {entry.entry_id: (await self.enterAsyncContext(
                rc.running(xpeng, hass, entry)))["mqtt_client"] for entry in entries}
        self.assertIn(services.SET_CHARGE_CURRENT_SCHEMA, [
            call.kwargs["schema"] for call in registered.call_args_list
            if call.args[1] == "set_charge_current"])
        for client in clients.values():
            client.send_command_wait.return_value = {
                "service_type": 4, "msg_type": 1, "msg_content": {"code": 200}}
        for target, amperes, raw in (("entry-1", 6, 1), ("entry-2", 16, 11), ("entry-2", 20, 15),
                                     ("entry-1", 27, 22), ("entry-2", 32, 27)):
            with self.subTest(target, amperes=amperes):
                for client in clients.values():
                    client.reset_mock()
                await hass.services.handlers["set_charge_current"](types.SimpleNamespace(
                    data={"vehicle_entity_id": f"number.{target}", "current": amperes},
                    context=types.SimpleNamespace(user_id=None)))
                sent = {name: [call.args[1:3] for call in client.send_command_wait.call_args_list]
                        for name, client in clients.items()}
                self.assertEqual(sent.pop(target), [(4, {"cmd_type": 7, "cmd_value": raw})])
                self.assertEqual(list(sent.values()), [[]])


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main(verbosity=2)
