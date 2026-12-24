#!/usr/bin/env python3
"""The 7-day energy-report sensor is gone, and stays gone.

Removed in 0.6.6. XPENG gates the consumption figure per account: on a shared
(secondary) account the endpoint answers 0.0 with no error at all while the owner's
app shows a real number - verified 2026-10-09, app "16.9 kWh/100km" against an API
0.0. On such an account the entity is a permanent zero that can only be explained,
never fixed, so it was removed rather than left to mislead.

The removal has two halves and both are checked here, because either one alone
leaves a mess: the platform must stop creating the entity, and the registry entry
the old version created must be deleted, or an upgraded install keeps a ghost entity
that is unavailable forever.

Run from the repo root:

    python3 tests/test_energy_report_removed.py
"""

from __future__ import annotations

import importlib
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _component  # noqa: E402
import _real_component as rc  # noqa: E402


class TestTheEntityIsNoLongerCreated(rc.CarCase):
    def test_the_translation_is_gone(self):
        for name in ("strings.json", "translations/en.json"):
            path = _component.component_dir() / name
            self.assertNotIn('"energy_report"', path.read_text(encoding="utf-8"), name)

    async def test_setup_creates_no_report_and_removes_the_old_registry_entry(self):
        """Otherwise the upgrade leaves an unavailable ghost entity behind."""
        sensor = importlib.import_module("custom_components.xpeng.sensor")
        hass, data, _ = await self.start()
        data["coordinator"].set_rest_data({"energy_report": {"avgEnergy": 0.0}})
        report, kept = (f"xpeng_{rc.VIN}_{key}" for key in ("energy_report", "battery"))
        registry = {report: "sensor.report", kept: "sensor.battery"}
        created = []
        with mock.patch.object(sensor.er, "async_get", return_value=SimpleNamespace(
                async_get_entity_id=lambda platform, domain, unique_id: registry.get(unique_id),
                async_remove=lambda entity_id: registry.pop(
                    next(key for key, value in registry.items() if value == entity_id)))):
            await sensor.async_setup_entry(hass, data["entry"], created.extend)
        self.assertGreater(len(created), 20)
        self.assertNotIn(report, [entity._attr_unique_id for entity in created])
        self.assertEqual(registry, {kept: "sensor.battery"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
