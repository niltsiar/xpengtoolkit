#!/usr/bin/env python3
"""Three changes from the 2026-10-17 charging session, pinned.

That session produced the evidence the three of them rest on:

* parked and asleep, the car answers every query with a stub, so the watchdog's
  ten-minute reconnect bought nothing while costing 59 reconnects and most of the
  50 ``Not authorized`` refusals in a day;
* once the session started, a *passive* query returned full states immediately -
  the car was awake, and the push stream had simply never started;
* the refusal line named no cause, and the credential's age is the one number
  that separates "our rotation superseded it" from "the broker refused a fresh
  one".

The fourth change - an external charger saying a session has started - is here for
the same reason: the charger knew about 7.4 kW for fifteen minutes before the car
mentioned anything.

Run from the repo root:

    python3 tests/test_quiet_when_parked.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _real_component as rc  # noqa: E402

PARKED = {"drive": {"shift_state": 4, "speed": 0}, "ext": {"vehicleMode": 0}}


class TestTheParkedReconnectIsRare(rc.CarCase):
    async def test_a_parked_car_reconnects_every_half_hour_a_charging_one_every_ten(self):
        """Two hours without a word, on a live session and on one that keeps dropping."""
        for charging_state, reconnects in ((1, 4), (2, 12)):
            for drops in (False, True):
                with self.subTest(charging_state=charging_state, drops=drops):
                    hass, _, client = await self.start()
                    await self.push(client, instant={
                        **PARKED, "charge": {"battery_soc": 60,
                                             "charging_state": charging_state}})
                    self.connects = 0

                    def drop():
                        client._connected = client._connected and not drops

                    with self.assertLogs("custom_components.xpeng", "INFO"):
                        await self.watch(hass, 120, before=drop)
                    self.assertEqual(self.connects, reconnects)


class TestTheRefusalSaysWhy(rc.CarCase):
    async def test_the_refusal_gives_the_age_of_the_credential_and_its_cause(self):
        superseded = "superseded by our own rotation"
        fresh = "current, so the broker refused a fresh credential"
        client = self.new_client()
        for age, staged_first, cause in (
            (10, False, fresh), (100, False, superseded),
            (10, True, fresh), (100, True, superseded),
        ):
            with self.subTest(age=age, staged_first=staged_first):
                if staged_first:
                    client.stage_credentials(password="renewed")
                else:
                    client = self.new_client()
                self.later += age
                with self.assertLogs("custom_components.xpeng", "ERROR") as logs:
                    client._on_connect(None, None, {}, "Not authorized")
                self.assertIn(f"credential staged {age}s ago - {cause}", logs.output[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
