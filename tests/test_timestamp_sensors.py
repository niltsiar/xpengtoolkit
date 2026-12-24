#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Timestamp entities must expose a datetime, not a formatted string.

Reported by a user (2026-10-17): `sensor.xpeng_<id>_last_data_update` showed
"18 Oct 2026 12:06:56 AM" — a string in whatever wording the writer chose, which
Home Assistant cannot localise, cannot age, and which renders wrong on a
dashboard. The fix is `device_class: timestamp` plus a `datetime` (or None) native
value; Home Assistant then formats it in the reader's timezone/language.

Also covers `ota_last_checked`, which had the same formatted-string shape.
"""

from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import unittest
from datetime import datetime, timezone

import _real_component as rc

xpeng = rc.install()

STAMP = datetime(2026, 10, 18, 0, 6, 56, tzinfo=timezone.utc)


class TimestampSensorTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_timestamp_sensor_gives_a_datetime_or_unknown(self):
        hass, data = await rc.live(self, xpeng)
        coordinator = data["coordinator"]
        entities = await rc.platform_entities(xpeng, hass, "sensor")
        sensors = {
            key: entity for key, entity in entities.items()
            if "timestamp" in (
                getattr(entity, "_attr_device_class", None),
                getattr(getattr(entity, "entity_description", None), "device_class", None))
        }
        coordinator.poll_status = {}
        self.assertEqual(
            {key: entity.native_value for key, entity in sensors.items()},
            dict.fromkeys(("last_update", "last_data_update", "last_renewal",
                           "next_poll", "ota_last_checked")))

        coordinator.last_data_timestamp = coordinator.last_renewal = STAMP
        coordinator.poll_status = {
            "last_query_at": STAMP.timestamp(), "scan_interval_seconds": 60,
            "parked_scan_interval_seconds": 60}
        coordinator.data = {"msg_content": {"digital_vehicle": {
            "ota": {"timestamp": STAMP.timestamp() * 1000}}}}
        shown = {key: entity.native_value for key, entity in sensors.items()}
        self.assertIsInstance(shown.pop("next_poll"), datetime)
        self.assertEqual(shown, dict.fromkeys(shown, STAMP))


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main(verbosity=2)
