#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A pushed entity must not be able to ask its coordinator to refresh.

    python3 tests/test_entity_update_guard.py

``CoordinatorEntity.async_update`` requests a coordinator refresh. This
coordinator is push-only and defines no ``_async_update_data``, so the request
fails, ``last_update_success`` flips to False, and ``CoordinatorEntity.available``
— which returns exactly that flag — marks *every* entity in the integration
unavailable until the next push arrives.

One ``homeassistant.update_entity`` call is enough to trigger it: from a dashboard
button, a script, or a well-meaning "refresh the car now" automation. On a parked
car the next push can be hours away, so the whole integration reads as flapping —
which is why the guard belongs on the base entity rather than only on the two
classes that poll themselves.
"""

from __future__ import annotations

import importlib
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _real_component as rc  # noqa: E402


class UpdateRequestTests(rc.CarCase):
    async def test_an_update_request_asks_nothing_of_the_coordinator(self):
        entity = importlib.import_module("custom_components.xpeng.entity")

        async def inherited(self):
            await self.coordinator.async_request_refresh()

        coordinator = mock.Mock(async_request_refresh=mock.AsyncMock())
        with mock.patch.object(rc._CoordinatorEntity, "async_update", inherited, create=True):
            await entity.XPengEntity(coordinator).async_update()
        self.assertEqual(coordinator.mock_calls, [])

    async def test_the_polled_sensors_still_poll(self):
        sensor = importlib.import_module("custom_components.xpeng.sensor")
        with mock.patch.object(rc._CoordinatorEntity, "should_poll", False, create=True):
            for name in ("XPengPollingStatusSensor", "XPengActivitySensor", "XPengNextPollSensor"):
                with self.subTest(name):
                    self.assertIs(getattr(sensor, name)(mock.Mock()).should_poll, True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
