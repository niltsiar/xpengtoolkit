#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A renewal login is not a car notification.

The broker uses one envelope (`msg_type=3`) for both real notifications and the
`ACCOUNT_KICK_OFF` control message (`service_type` 17 / code 4003007). The
renewal app logs in on this account once per renewal — that login *is* the
renewal — so the control message arrives every ~100 minutes. Recording it in the
notification list meant `sensor.xpeng_<vehicle>_last_notification` showed
"Account logged in on another device, local account logged out" almost always
(measured 2026-10-18 on `.162`: count 12, one per renewal) and hid the messages a
user actually wants.

The contract this pins:

1. a takeover notice does NOT reach ``coordinator.record_notification`` (so it
   cannot become the Last-notification state, count or `xpeng_notification` event);
2. it is still recorded where a session event belongs — `last_takeover_at` and
   `account_takeovers` on the polling status, and its own bus event;
3. the polling-status sensor exposes those two attributes.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import json
import logging
import pathlib
import sys
import time
import unittest
from types import SimpleNamespace

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _real_component as rc  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
INIT = (ROOT / "custom_components" / "xpeng" / "__init__.py").read_text(encoding="utf-8")


class TakeoverIsNotANotificationTests(rc.CarCase):
    async def notify(self, client, service_type, code, text):
        client._on_message(None, None, SimpleNamespace(
            topic=client.recv_topic, qos=1, retain=False, payload=json.dumps({
                "service_type": service_type, "msg_type": 3,
                "msg_content": {"code": code, "msg": text}}).encode()))
        await asyncio.sleep(0)

    async def test_a_takeover_is_a_session_event_and_the_rest_are_notifications(self):
        hass, data, client = await self.start()
        coordinator, events = data["coordinator"], []
        for name in ("xpeng_account_takeover", "xpeng_notification"):
            hass.bus.async_listen(name, lambda event, name=name: events.append(name))
        status = importlib.import_module(
            "custom_components.xpeng.sensor").XPengPollingStatusSensor(coordinator)
        self.assertNotIn("last_takeover_at", status.extra_state_attributes)
        client._last_reconnect_at = 0.0
        self.assertFalse(client.settling)

        for count in (1, 2):
            await self.notify(client, 17, 4003007, "Account logged in on another device")
            self.assertEqual(status.extra_state_attributes["account_takeovers"], count)
        self.assertIn("last_takeover_at", status.extra_state_attributes)
        self.assertTrue(client.settling, "a refused connect must wait for the import")
        self.assertEqual(list(coordinator.notifications), [])
        self.assertEqual(events, ["xpeng_account_takeover"] * 2)

        await self.notify(client, 21, 1, "Charging has ended")
        self.assertEqual([item["message"] for item in coordinator.notifications],
                         ["Charging has ended"])
        self.assertEqual(events[2:], ["xpeng_notification"])
        self.assertEqual(status.extra_state_attributes["account_takeovers"], 2)


class TheRecorderLogsAtDebugTests(unittest.TestCase):
    """The recorder is nested in the setup function, so its source is run alone."""

    def _recorder(self):
        tree = ast.parse(INIT)
        node = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_record_account_takeover"
        )
        status: dict = {}
        events: list = []
        coordinator = SimpleNamespace(
            poll_status=status,
            set_poll_status=lambda **fields: status.update(fields),
        )
        hass = SimpleNamespace(
            bus=SimpleNamespace(async_fire=lambda name, data: events.append(name))
        )
        namespace = {
            "coordinator": coordinator,
            "hass": hass,
            "time": time,
            "_LOGGER": logging.getLogger("takeover_recorder_test"),
        }
        exec(compile(ast.Module([node], []), "__init__.py", "exec"), namespace)
        return namespace["_record_account_takeover"], status, events

    def test_the_takeover_recorder_logs_at_debug(self):
        record, status, events = self._recorder()
        with self.assertNoLogs(level="INFO"):
            record({"code": 4003007})
        self.assertEqual(status["account_takeovers"], 1)
        self.assertEqual(events, ["xpeng_account_takeover"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
