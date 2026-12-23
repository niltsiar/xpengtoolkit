#!/usr/bin/env python3
"""A command that XPENG never took raises, and the entity keeps its real state."""
from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import importlib
import types
import unittest
from unittest import mock

import _real_component as rc

xpeng = rc.install()
api = importlib.import_module("custom_components.xpeng.xpeng_api")
lock = importlib.import_module("custom_components.xpeng.lock")
number = importlib.import_module("custom_components.xpeng.number")
switch = importlib.import_module("custom_components.xpeng.switch")

SCHEDULE = {"appointmentId": 7, "startTime": "07:30", "isValid": 1, "schedule": 1}
#: Every service that is one REST call, with its data.
REST_SERVICES = {
    "execute_scene": {"scene_id": "s"},
    "toggle_scene": {"scene_id": "s", "active": True},
    "clear_stuck_commands": {},
    "check_ota": {},
    "trigger_ota": {"upgrade_id": 1},
    "cancel_ota": {"upgrade_id": 1},
    "auto_upgrade_on": {},
    "auto_upgrade_off": {},
    "ota_feedback": {"upgrade_id": 1, "status": 2},
    "send_navigation": {"name": "home", "latitude": 1, "longitude": 2},
    "force_calendar_sync": {},
}


class CommandErrorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(api, "get_vehicles", return_value={}))
        self.enterContext(mock.patch.object(
            api, "create_mqtt_account", return_value=rc.account()))
        self.rest = self.enterContext(mock.patch.object(
            api, "get_authenticated_data", return_value={"code": 200, "data": None}))

    async def live(self, entry=None):
        entry = entry or rc.entry(command_mode="full")
        hass = rc.Hass(entry)
        data = await self.enterAsyncContext(rc.running(xpeng, hass, entry))
        return hass, data

    async def call(self, hass, service, **data):
        await hass.services.handlers[service](types.SimpleNamespace(
            data=data, context=types.SimpleNamespace(user_id=None)))

    def entity(self, hass, data, cls, *args):
        entity = cls(data["coordinator"], *args)
        entity.hass, entity.entity_id, entity.platform = hass, "xpeng.entity", None
        entity.async_write_ha_state = mock.Mock()
        return entity

    async def test_a_service_raises_what_xpeng_refuses(self):
        hass, _ = await self.live()
        for service, data in REST_SERVICES.items():
            with self.subTest(service):
                await self.call(hass, service, **data)
                self.rest.return_value = {"code": 5001, "data": None, "msg": "busy"}
                with self.assertRaisesRegex(rc.HomeAssistantError, "busy .code 5001"):
                    await self.call(hass, service, **data)
                self.rest.side_effect = ConnectionError("no route")
                with self.assertRaisesRegex(rc.HomeAssistantError, "no route"):
                    await self.call(hass, service, **data)
                self.rest.side_effect = None
                self.rest.return_value = {"code": 200, "data": None}

    async def test_an_aged_access_token_is_renewed_once_and_the_action_sent_again(self):
        hass, data = await self.live()
        expired = {"code": 12010101, "data": None, "msg": "Login status expired"}
        renewed = {**data["entry"].data["login_tokens"], "accessToken": "renewed"}
        with mock.patch.object(api, "refresh_login_tokens", return_value=renewed) as refresh:
            self.rest.side_effect = [expired, {"code": 200, "data": None}]
            await self.call(hass, "clear_stuck_commands")
            self.assertEqual(self.rest.call_args.args[2]["accessToken"], "renewed")
            self.rest.side_effect = [expired, expired]
            with self.assertRaisesRegex(rc.HomeAssistantError, "12010101"):
                await self.call(hass, "clear_stuck_commands")
        self.assertEqual(refresh.call_count, 2)

    async def test_a_service_without_a_login_raises(self):
        hass, data = await self.live()
        data["entry"].data = {**data["entry"].data, "tenant_data": None}
        for service, fields in REST_SERVICES.items():
            with self.subTest(service), self.assertRaisesRegex(
                    rc.HomeAssistantError, "credentials are unavailable"):
                await self.call(hass, service, **fields)

    async def test_a_raw_message_that_is_not_json_raises(self):
        hass, _ = await self.live()
        with self.assertRaisesRegex(rc.HomeAssistantError, "Invalid JSON"):
            await self.call(hass, "send_raw_mqtt", service_type=1, msg_content="{")

    async def test_an_ota_check_keeps_what_did_answer(self):
        hass, data = await self.live()
        refused = {"code": 500, "data": None}
        self.rest.side_effect = [refused, {"status": 1}, refused]
        await self.call(hass, "check_ota")
        self.assertEqual(data["coordinator"].ota_auto_upgrade_status, {"status": 1})
        self.assertFalse(data["coordinator"].ota_upgrade_info)

    async def test_a_dropped_command_raises_and_leaves_the_state(self):
        hass, data = await self.live()
        client = data["mqtt_client"]
        for cls, state, on, off in (
            (lock.XPengLock, "is_locked", "async_lock", "async_unlock"),
            (switch.XPengSentinelSwitch, "is_on", "async_turn_on", "async_turn_off"),
            (switch.XPengTrunkPowerSwitch, "is_on", "async_turn_on", "async_turn_off"),
        ):
            entity = self.entity(hass, data, cls, client)
            for method, result in ((on, True), (off, False)):
                with self.subTest(cls.__name__, method=method), \
                        mock.patch.object(data["coordinator"], "force_upload", mock.AsyncMock()), \
                        mock.patch("asyncio.sleep", mock.AsyncMock()):
                    before = getattr(entity, state)
                    client.send_command.return_value = False
                    with self.assertRaisesRegex(rc.HomeAssistantError, "not sent"):
                        await getattr(entity, method)()
                    self.assertEqual(getattr(entity, state), before)
                    client.send_command.return_value = True
                    await getattr(entity, method)()
                    self.assertIs(getattr(entity, state), result)

    async def test_a_dropped_number_raises(self):
        hass, data = await self.live()
        data["mqtt_client"].send_command.return_value = False
        for cls in (number.XPengSentinelSensitivity, number.XPengTrunkPowerTimer):
            entity = self.entity(hass, data, cls, data["mqtt_client"])
            for value in (entity._attr_native_min_value, entity._attr_native_max_value):
                with self.subTest(cls.__name__, value=value), \
                        self.assertRaisesRegex(rc.HomeAssistantError, "not sent"):
                    await entity.async_set_native_value(value)

    async def test_a_sensitivity_change_does_not_arm_the_guard(self):
        hass, data = await self.live()
        entity = self.entity(
            hass, data, number.XPengSentinelSensitivity, data["mqtt_client"])
        level = {"code": "SENTINEL_MODE_SENSITIVITY", "value": 3}
        for status, settings in (
            (1, [{"code": "SENTINEL_MODE_VIDEO", "value": 1}, level]),
            (0, [level]),
            (None, [level]),
        ):
            data["coordinator"].data = {"msg_content": {"instant": {
                "ext": {"soldier_camera_status": status}}}}
            await entity.async_set_native_value(3.0)
            data["mqtt_client"].send_command.assert_called_with(
                rc.VIN, 8, {"action": 2, "settings": settings})

    async def test_an_xos_update_makes_one_snapshot_of_its_car(self):
        first, second = rc.entry(), rc.entry(rc.tokens(vin="OTHER"), "entry-2")
        second.data["vin"] = "OTHER"
        hass = rc.Hass(first, second)
        written = self.enterContext(mock.patch(
            "custom_components.xpeng.services._write_snapshot"))
        hass.config.config_dir = "unused"

        async def update_of(vin):
            written.reset_mock()
            hass.bus.async_fire("xpeng_xos_version_changed", {
                "vin": vin, "old_version": "1", "new_version": "2"})
            await rc.settle(hass)
            return [call.args[1]["vin"] for call in written.call_args_list]

        async with rc.running(xpeng, hass, first), rc.running(xpeng, hass, second):
            self.assertEqual(await update_of("OTHER"), ["OTHER"])
            await xpeng.async_unload_entry(hass, first)
            self.assertEqual(await update_of("OTHER"), ["OTHER"])
            await xpeng.async_unload_entry(hass, second)
            self.assertEqual(hass.bus.listeners["xpeng_xos_version_changed"], [])
        async with rc.running(xpeng, hass, first):
            self.assertEqual(await update_of(rc.VIN), [rc.VIN])

    async def test_a_refused_rest_switch_raises_and_leaves_the_state(self):
        hass, data = await self.live()
        data["coordinator"].set_rest_data(
            {"hvac_schedules": [SCHEDULE], "ota_auto_upgrade_status": {"status": 1}})
        for entity in (
            self.entity(hass, data, switch.XPengAutoUpgradeSwitch, data["entry"]),
            self.entity(hass, data, switch.XPengHvacScheduleSwitch, data["entry"], "7"),
        ):
            with self.subTest(type(entity).__name__):
                self.rest.return_value = {"code": 500, "data": None}
                with self.assertRaisesRegex(rc.HomeAssistantError, "code 500"):
                    await entity.async_turn_off()
                self.assertIs(entity.is_on, True)
                self.rest.return_value = {"code": 200, "data": None}
                await entity.async_turn_off()
                self.assertIs(entity.is_on, False)


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main()
