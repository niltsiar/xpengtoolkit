#!/usr/bin/env python3
"""Pin the mapping that made ``plugged_in`` read ON with nothing plugged in.

Measured on the car - G6, export, single CCS2 port - on 2026-10-17 with no cable
attached and the car awake for nine hours:

    slow_charge_port_status = 2   <- what plugged_in trusted: "Connected"
    fast_charge_port_status = 2   <- the same, permanently
    charge_gun_status       = 0   <- the physical connector: empty
    charge_connector_status = 7   <- that car's "unknown"
    charging_state          = 15

The first case below is that payload verbatim, so if anyone re-wires the sensor to
the port field again this file goes red. The plugged-side case (gun non-empty) is
the one thing here that was not observed on the car: it is stated as the assumption
it is, and it errs towards reporting plugged rather than not.

Run from the repo root:

    python3 tests/test_charge_port.py
"""

from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import importlib
import unittest

import _real_component as rc

xpeng = rc.install()
port = importlib.import_module("custom_components.xpeng.charge_port")

#: ``msg_content.instant.charge`` as the car reported it, unplugged, 2026-10-17.
UNPLUGGED = {
    "slow_charge_port_status": 2,
    "fast_charge_port_status": 2,
    "charge_gun_status": 0,
    "charge_gun_lock_status": 0,
    "charge_connector_status": 7,
    "charging_state": 15,
    "battery_soc": 64,
}


class TestTheUnpluggedCar(unittest.TestCase):
    """The reported bug: no cable, and every port field claims one."""

    def test_no_cable_is_detected(self):
        self.assertFalse(port.charge_cable_attached(UNPLUGGED))

    def test_the_port_does_not_claim_a_cable(self):
        self.assertEqual(port.charge_port_state(UNPLUGGED), "Closed")

    def test_the_port_field_alone_cannot_say_connected(self):
        only_port_and_gun = {
            "slow_charge_port_status": 2,
            "charge_gun_status": 0,
        }
        self.assertFalse(port.charge_cable_attached(only_port_and_gun))
        self.assertEqual(port.charge_port_state(only_port_and_gun), "Closed")

    def test_a_shut_flap_is_still_closed(self):
        self.assertEqual(
            port.charge_port_state({**UNPLUGGED, "slow_charge_port_status": 0}),
            "Closed",
        )

    def test_an_open_flap_is_still_open(self):
        self.assertEqual(
            port.charge_port_state({**UNPLUGGED, "slow_charge_port_status": 1}),
            "Open",
        )


class TestThePluggedCar(unittest.TestCase):
    def test_a_gun_with_something_in_it_is_plugged(self):
        plugged = {**UNPLUGGED, "charge_gun_status": 1}
        self.assertTrue(port.charge_cable_attached(plugged))
        self.assertEqual(port.charge_port_state(plugged), "Connected")

    def test_charging_is_plugged_even_if_the_gun_field_disagrees(self):
        # The car's own claim that it is charging/connected/complete cannot be
        # wrong about there being a cable, whatever the connector code says.
        for state in (1, 2, 3):
            with self.subTest(charging_state=state):
                self.assertTrue(
                    port.charge_cable_attached(
                        {**UNPLUGGED, "charge_gun_status": 0, "charging_state": state}
                    )
                )

    def test_charging_is_plugged_even_on_a_car_with_no_physical_fields(self):
        self.assertTrue(port.charge_cable_attached({"charging_state": 2}))

    def test_a_recognised_connector_code_is_plugged(self):
        self.assertTrue(
            port.charge_cable_attached(
                {**UNPLUGGED, "charge_gun_status": 0, "charge_connector_status": 2}
            )
        )

    def test_the_unknown_connector_code_is_not_evidence(self):
        self.assertFalse(
            port.charge_cable_attached(
                {**UNPLUGGED, "charge_gun_status": 0, "charge_connector_status": 7}
            )
        )


class TestCarsWithoutThePhysicalFields(unittest.TestCase):
    """``plugged_in`` predates the gun fields, and those cars must not lose it."""

    def test_the_port_field_still_decides(self):
        self.assertTrue(port.charge_cable_attached({"slow_charge_port_status": 2}))
        self.assertFalse(port.charge_cable_attached({"slow_charge_port_status": 0}))

    def test_a_missing_section_is_not_plugged(self):
        self.assertFalse(port.charge_cable_attached(None))
        self.assertFalse(port.charge_cable_attached("nonsense"))
        self.assertIsNone(port.charge_port_state(None))


class TestTheEntitiesUseTheMapping(unittest.IsolatedAsyncioTestCase):
    """Otherwise the helpers are correct and unused."""

    PLUGGED = {**UNPLUGGED, "charge_gun_status": 4, "charging_state": 2}
    #: Plugged, waiting for an armed plan: the payload does not mention the cable.
    WAITING = {**UNPLUGGED, "repeat_type": 2, "reserve_charge_start_time": "22:00"}

    async def asyncSetUp(self):
        hass, data = await rc.live(self, xpeng)
        self.coordinator = data["coordinator"]
        self.sensors = await rc.platform_entities(xpeng, hass, "sensor")
        self.binary = await rc.platform_entities(xpeng, hass, "binary_sensor")
        self.covers = await rc.platform_entities(xpeng, hass, "cover")

    def report(self, charge, silent=60, vehicle_type="FA"):
        self.coordinator.data = {"msg_content": {"instant": {"charge": charge}}}
        self.coordinator.poll_status = {"meaningful_silence_seconds": silent}
        self.coordinator.vehicle_type_code = vehicle_type

    async def test_the_entities_show_what_the_helpers_decide(self):
        for charge, plugged, port_state, charging in (
                (UNPLUGGED, False, "Closed", "Disconnected"),
                (self.PLUGGED, True, "Connected", "Charging"),
                (self.WAITING, False, "Closed", "Scheduled")):
            with self.subTest(charging):
                self.report(charge)
                self.assertIs(self.binary["plugged_in"].is_on, plugged)
                self.assertEqual(self.sensors["slow_charge_port"].native_value, port_state)
                self.assertEqual(self.sensors["charging_state"].native_value, charging)

    async def test_the_session_energy_reads_the_inlet_counter_without_a_state_class(self):
        energy = self.sensors["charge_session_energy"]
        self.report({**UNPLUGGED, "charge_capacity": 26.64})
        self.assertEqual(energy.native_value, 26.6)
        self.assertIsNone(energy.entity_description.state_class)

    async def test_the_sensor_and_the_cover_decode_the_port_of_their_vehicle_type(self):
        for vehicle_type, value, shown in (
                ("FA", 0, "Closed"), ("FA", 1, "Open"), ("FF", 0, "Open"), ("FF", 2, "Closed")):
            with self.subTest(vehicle_type, value=value):
                self.report({**UNPLUGGED, "slow_charge_port_status": value},
                            vehicle_type=vehicle_type)
                cover = self.covers["charge_port_cover"]
                self.assertEqual(self.sensors["slow_charge_port"].native_value, shown)
                self.assertEqual(cover.extra_state_attributes["port_state"], shown)
                self.assertIs(cover.is_closed, shown == "Closed")

    async def test_a_waiting_car_that_went_quiet_is_unknown(self):
        plugged_in = self.binary["plugged_in"]
        for silent, shown in ((60, False), (3 * 3600, None), (None, None)):
            with self.subTest(silent=silent):
                self.report(self.WAITING, silent)
                self.assertIs(plugged_in.is_on, shown)
        # The car sends nothing when it crosses the threshold, so Home Assistant asks.
        self.assertTrue(plugged_in.should_poll)


class TestTheSessionEnergy(unittest.TestCase):
    def test_session_energy_rounds_float_noise_to_0_1_kwh(self):
        self.assertEqual(port.session_energy_kwh(0.10000000149), 0.1)
        self.assertEqual(port.session_energy_kwh(26.64), 26.6)
        self.assertEqual(port.session_energy_kwh(7), 7.0)

    def test_session_energy_refuses_negative_bool_and_text(self):
        for value in (-0.1, -1, True, False, "12.5", None, [], {}):
            self.assertIsNone(port.session_energy_kwh(value), value)

    def test_session_energy_reads_zero_after_unplug(self):
        self.assertEqual(port.session_energy_kwh(0), 0.0)
        self.assertEqual(port.session_energy_kwh(0.0), 0.0)


class TestThePerVehicleEncoding(unittest.TestCase):
    """Issue #37: the same field means two things on two cars.

    A G6 Facelift (vehicleTypeCode FF, XOS 5.9.5.8906) answered a successful
    *open* command with `slow_charge_port_status: 0` and a successful *close*
    with `2`, with the flap physically following each command - the reverse of the
    reference car above, whose 0 is shut and 1 is open. No payload-only signal
    separates them (`fast_charge_port_status` read 0 in both of his states), so
    the vehicle type code decides, and only for the values actually observed.
    """

    def test_ff_reads_zero_as_open_and_two_as_closed(self):
        self.assertEqual(
            port.charge_port_state_for(
                {**UNPLUGGED, "slow_charge_port_status": 0}, "FF"
            ),
            "Open",
        )
        self.assertEqual(
            port.charge_port_state_for(
                {**UNPLUGGED, "slow_charge_port_status": 2}, "FF"
            ),
            "Closed",
        )

    def test_the_type_code_is_case_insensitive(self):
        self.assertEqual(
            port.charge_port_state_for(
                {**UNPLUGGED, "slow_charge_port_status": 0}, " ff "
            ),
            "Open",
        )

    def test_an_unobserved_value_on_that_car_is_not_guessed(self):
        """1 was never seen on FF; reading it as another car's "open" would be a
        guess, and the entity falls back to unknown for it."""
        self.assertEqual(
            port.charge_port_state_for(
                {**UNPLUGGED, "slow_charge_port_status": 1}, "FF"
            ),
            "Unknown (1)",
        )

    def test_every_other_car_keeps_the_measured_mapping(self):
        for vehicle_type in (None, "", "FA", "F30", "G6"):
            self.assertEqual(
                port.charge_port_state_for(
                    {**UNPLUGGED, "slow_charge_port_status": 0}, vehicle_type
                ),
                "Closed",
                vehicle_type,
            )
            self.assertEqual(
                port.charge_port_state_for(
                    {**UNPLUGGED, "slow_charge_port_status": 1}, vehicle_type
                ),
                "Open",
                vehicle_type,
            )

    def test_a_cable_still_wins_over_the_port_field(self):
        plugged = {**UNPLUGGED, "slow_charge_port_status": 0, "charge_gun_status": 4}
        self.assertEqual(port.charge_port_state_for(plugged, "FF"), "Connected")


class TestTheChargingState(unittest.TestCase):
    """Code 15 is not "Scheduled" on this car.

    The app's charge scheduler is disabled, the car is unplugged, and it reported
    15 for nine hours; on 2026-10-16 12:07 it alternated 15 with 2 while charge
    power was 5.2 kW. The label was a guess that read as a fact, so 15 is answered
    from the cable now, like plugged_in.
    """

    def test_15_with_no_cable_is_disconnected(self):
        self.assertEqual(port.charging_state_label(UNPLUGGED), "Disconnected")

    def test_15_with_a_cable_is_connected(self):
        self.assertEqual(
            port.charging_state_label({**UNPLUGGED, "charge_gun_status": 1}),
            "Connected",
        )

    def test_the_other_codes_are_untouched(self):
        for code, expected in (
            (0, "Disconnected"),
            (1, "Connected"),
            (2, "Charging"),
            (3, "Complete"),
            (4, "Error"),
            (8, "Idle"),
        ):
            with self.subTest(code=code):
                self.assertEqual(
                    port.charging_state_label({**UNPLUGGED, "charging_state": code}),
                    expected,
                )

    def test_an_unknown_code_still_says_so(self):
        self.assertEqual(
            port.charging_state_label({**UNPLUGGED, "charging_state": 99}),
            "Unknown (99)",
        )

    def test_a_missing_code_is_not_a_state(self):
        self.assertIsNone(port.charging_state_label({}))
        self.assertIsNone(port.charging_state_label(None))

    def test_scheduled_is_no_longer_an_option(self):
        # It stays out of the enum: the sensor must not be able to report a state
        # the integration cannot justify.
        self.assertNotIn("Scheduled", port.CHARGING_STATES.values())
        self.assertNotIn(15, port.CHARGING_STATES)

    def test_an_armed_plan_is_scheduled(self):
        # The app's own wording, and the field that tracks it: repeat_type = 2.
        armed = {
            **UNPLUGGED,
            "repeat_type": 2,
            "reserve_charge_start_time": "22:00",
            # The plan charges to the limit, so the car reports this instead of an
            # end time. It must not be read as one, or crash anything.
            "reserve_charge_end_time": "31:63",
        }
        self.assertEqual(port.charging_state_label(armed), "Scheduled")
        self.assertTrue(port.charge_schedule_armed(armed))

    def test_a_plan_that_is_switched_off_is_not_scheduled(self):
        off = {**UNPLUGGED, "repeat_type": 0, "reserve_charge_start_time": "22:00"}
        self.assertEqual(port.charging_state_label(off), "Disconnected")
        self.assertFalse(port.charge_schedule_armed(off))

    def test_charging_outranks_the_plan(self):
        self.assertEqual(
            port.charging_state_label({**UNPLUGGED, "repeat_type": 2, "charging_state": 2}),
            "Charging",
        )

    def test_an_unobserved_repeat_pattern_still_counts_as_armed(self):
        for repeat in (1, 2, 7):
            with self.subTest(repeat_type=repeat):
                self.assertTrue(port.charge_schedule_armed({**UNPLUGGED, "repeat_type": repeat}))

    def test_a_car_without_the_field_has_no_plan(self):
        self.assertFalse(port.charge_schedule_armed({"charging_state": 15}))
        self.assertFalse(port.charge_schedule_armed(None))

    def test_scheduled_is_reportable_again(self):
        # It is a derived state now, so it has to be among the enum's options.
        self.assertIn("Scheduled", port.CHARGE_STATE_OPTIONS)
        self.assertIn("Charging", port.CHARGE_STATE_OPTIONS)


class TestTheBinarySensorRefusesToGuess(unittest.TestCase):
    """Plugged, waiting for an armed plan: the car says nothing, so say nothing.

    Measured 2026-10-17. The first two payloads below are byte-for-byte the same
    charge section; only the third, taken once the session woke, mentions a cable.
    """

    WAITING = {
        **UNPLUGGED,
        "repeat_type": 2,
        "reserve_charge_start_time": "22:00",
        "reserve_charge_end_time": "31:63",
    }
    AWAKE = {
        "charging_state": 1,
        "charge_gun_status": 4,
        "charge_connector_status": 7,
        "slow_charge_port_status": 0,
        "fast_charge_port_status": 2,
        "repeat_type": 0,
    }

    def test_no_cable_and_no_plan_is_false(self):
        self.assertIs(port.charge_cable_state(UNPLUGGED), False)

    def test_plugged_and_waiting_is_unknown(self):
        self.assertIsNone(port.charge_cable_state(self.WAITING))

    def test_a_woken_session_is_true(self):
        self.assertIs(port.charge_cable_state(self.AWAKE), True)

    def test_charging_is_true(self):
        self.assertIs(port.charge_cable_state({**self.AWAKE, "charging_state": 2}), True)

    def test_an_armed_plan_with_a_talking_car_is_not_a_cable(self):
        # The flag alone must not be an excuse for "unknown" any more: while the
        # car is reporting, its "no cable" is evidence. Measured 2026-10-17 - the
        # plan flag was still set after the app reported it disabled.
        self.assertIs(port.charge_cable_state(self.WAITING, silent_seconds=60), False)

    def test_an_armed_plan_with_a_quiet_car_is_unknown(self):
        self.assertIsNone(
            port.charge_cable_state(self.WAITING, silent_seconds=3 * 3600)
        )

    def test_the_silence_threshold_is_the_line(self):
        limit = port.CHARGE_CABLE_EVIDENCE_MAX_AGE
        self.assertIs(port.charge_cable_state(self.WAITING, silent_seconds=limit - 1), False)
        self.assertIsNone(port.charge_cable_state(self.WAITING, silent_seconds=limit + 1))

    def test_a_talking_unplugged_car_is_off_regardless(self):
        self.assertIs(port.charge_cable_state(UNPLUGGED, silent_seconds=60), False)
        self.assertIs(port.charge_cable_state(UNPLUGGED, silent_seconds=3 * 3600), False)

    def test_a_missing_section_is_unknown(self):
        self.assertIsNone(port.charge_cable_state(None))
        self.assertIsNone(port.charge_cable_state("nonsense"))

    def test_the_waiting_and_unplugged_payloads_really_are_identical(self):
        # If this ever stops being true, the unknown above is no longer needed -
        # and the test failing is how we would find out.
        cable_keys = [
            "charge_gun_status",
            "charge_connector_status",
            "slow_charge_port_status",
            "fast_charge_port_status",
            "charging_state",
        ]
        self.assertEqual(
            {k: UNPLUGGED[k] for k in cable_keys},
            {k: self.WAITING[k] for k in cable_keys},
        )


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main(verbosity=2)
