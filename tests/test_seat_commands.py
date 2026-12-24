#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Seat commands, pinned because every value here is counter-intuitive.

Measured against XPENG's own app, which is the only thing that says which *physical*
seat moved - the car's state fields report `driver_seat_heat`/`passenger_seat_heat`, so
they agree with whatever the car thinks, and that is exactly how this went wrong.

  * `cmd_type` **1 = driver, 0 = passenger, 3 = left rear, 4 = right rear**. The front
    two were swapped here, because the values were assigned on a right-hand-drive car
    (where the driver's seat is the right one) by reading which state field moved,
    rather than the car's own meaning. A left-hand-drive owner setting "passenger"
    therefore heated his own seat. The rear two were measured on 2026-10-14.
  * `cmd_value` 1 = heating, 2 = **ventilation**. So the old map's "Medium" (2) turned
    ventilation on, which is what that owner saw.
  * `cmd_value` 0 and 3 come back "Nicht unterstützt für dieses Fahrzeug" - 0 is *not*
    "off", which is the error he hit pressing Off.
  * `mode` is the **level** (0 = off, 1/2/3), not the momentary press this file used to
    describe. The press readings were taken ~2 s after each send, inside the car's 7-50 s
    apply/report window. See docs/SEAT_COMMANDS.md.

Only combinations measured are offered: a guess here moves a real seat.
"""
from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import unittest
from unittest import mock

import _real_component as rc

xpeng = rc.install()

HEAT = {"Off": (0, 1), "Heat 1": (1, 1), "Heat 2": (2, 1), "Heat 3": (3, 1)}
VENTILATION = {
    "Off": (0, 2), "Ventilation 1": (1, 2), "Ventilation 2": (2, 2), "Ventilation 3": (3, 2)}

#: What each seat select sends as ``cmd_type`` and per option as (mode, cmd_value).
SEATS = {
    f"{seat}_{function}": (cmd_type, levels)
    for seat, cmd_type in (
        ("driver_seat", 1), ("passenger_seat", 0),
        ("left_rear_seat", 3), ("right_rear_seat", 4))
    for function, levels in (("heat", HEAT), ("ventilation", VENTILATION))
}


class SeatCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        hass, self.data = await rc.live(self, xpeng)
        self.selects = await rc.platform_entities(xpeng, hass, "select")

    async def sent(self, key, option):
        """The commands that one choice sends, and the pauses between them."""
        self.data["mqtt_client"].send_command_wait.reset_mock()
        with mock.patch("asyncio.sleep", mock.AsyncMock()) as sleep:
            await self.selects[f"{key}_select"].async_select_option(option)
        return rc.commands(self.data), [call.args for call in sleep.await_args_list]

    def test_the_seats_are_the_measured_ones(self):
        self.assertEqual(
            set(self.selects), {f"{key}_select" for key in (*SEATS, "steering_wheel_heat")})

    async def test_every_option_sends_its_level_to_its_own_seat(self):
        """Off goes first, with a pause.

        No change from one level to another was ever measured; off, then the
        level, is the only order that reproduced on a car.
        """
        for key, (cmd_type, levels) in SEATS.items():
            self.assertEqual(self.selects[f"{key}_select"]._attr_options, list(levels))
            for option, (mode, function) in levels.items():
                with self.subTest(key, option=option):
                    commands, pauses = await self.sent(key, option)
                    steps = [0, mode] if mode else [0]
                    self.assertEqual(commands, [
                        (30, {"cmd_type": cmd_type, "mode": step, "cmd_value": function})
                        for step in steps])
                    self.assertEqual(pauses, [(2,)] * (len(steps) - 1))

    async def test_every_select_reads_the_level_of_its_own_field(self):
        """Heat and ventilation are two fields, and level 3 is a level, not off."""
        for key, (_, levels) in SEATS.items():
            for option, (mode, _) in levels.items():
                self.data["coordinator"].data = {
                    "msg_content": {"instant": {"seat": {key: mode}}}}
                with self.subTest(key, option=option):
                    self.assertEqual(
                        {name: select.current_option for name, select in self.selects.items()
                         if select.current_option is not None},
                        {f"{key}_select": option})

    async def test_only_the_rear_ventilation_waits_for_the_owner(self):
        """The hardware is optional, and nothing the car reports says who has it."""
        self.assertEqual(
            {key for key, select in self.selects.items()
             if not select.entity_registry_enabled_default},
            {"left_rear_seat_ventilation_select", "right_rear_seat_ventilation_select"})

    async def test_the_steering_wheel_keeps_its_own_value_space(self):
        """Service 31 is a different service; the seat map must not leak into it."""
        levels = {"Off": 0, "Low": 1, "Medium": 2, "High": 3}
        wheel = self.selects["steering_wheel_heat_select"]
        self.assertEqual(wheel._attr_options, list(levels))
        for option, value in levels.items():
            with self.subTest(option):
                commands, _ = await self.sent("steering_wheel_heat", option)
                self.assertEqual(commands, [(31, {"cmd_type": 1, "cmd_value": value})])


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main()
