#!/usr/bin/env python3
"""Exercise entity methods without installing or connecting to Home Assistant."""
import __future__
import ast
import asyncio
from collections import deque
import importlib.util
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

COMP = Path(__file__).resolve().parents[1] / "custom_components/xpeng"

class Entity:
    _vin = "TEST_VEHICLE"
    def __init__(self, coordinator):
        self.coordinator = coordinator
    def _get_nested_value(self, path):
        return self.coordinator.raw
    def _guard(self):
        pass

class HAError(Exception):
    def __init__(self, **kwargs):
        self.translation_key = kwargs.get("translation_key")
        super().__init__(self.translation_key)


class Refused(HAError):
    """Stand-in for command_execution.VehicleCommandRejected (car said no)."""

    def __init__(self, code=8, **kwargs):
        super().__init__(**kwargs)
        self.code = code

def load_class(name, filename, **namespace):
    tree = ast.parse((COMP / filename).read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)
    ns = dict(XPengEntity=Entity, SensorEntity=object, SelectEntity=object,
              _LOGGER=logging.getLogger("test.select"),
              SensorDeviceClass=SimpleNamespace(ENUM="enum"),
              EntityCategory=SimpleNamespace(DIAGNOSTIC="diagnostic"),
              GROUP_COMFORT="comfort", DOMAIN="xpeng", asyncio=asyncio,
              HomeAssistantError=HAError, ServiceValidationError=HAError)
    ns.update(namespace)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(COMP / filename), "exec",
                 flags=__future__.annotations.compiler_flag), ns)
    return ns[name]

class EnumSensorValues(unittest.TestCase):
    def sensor(self, raw, device_class="enum", fn=None):
        cls = load_class("XPengSensor", "sensor.py")
        desc = SimpleNamespace(key="test", value_path="test", value_fn=fn,
                               device_class=device_class, options=["Closed", "Open", "Connected"])
        return cls(SimpleNamespace(raw=raw), desc)

    def test_charge_port_sentinel_is_unknown_instead_of_invalid_enum(self):
        self.assertIsNone(self.sensor(-1, fn=lambda v: f"Unknown ({v})").native_value)
    def test_valid_enum_is_preserved(self):
        self.assertEqual(self.sensor("Connected").native_value, "Connected")
    def test_missing_data_stays_unknown(self):
        self.assertIsNone(self.sensor(None).native_value)
    def test_numeric_sensor_is_not_restricted_by_enum_options(self):
        self.assertEqual(self.sensor(74, device_class="battery").native_value, 74)

def shift_state_description():
    """The real ``shift_state`` sensor description, read from const.py's source.

    const.py imports Home Assistant, so the call is parsed and only its
    ``options`` and ``value_fn`` expressions are evaluated.
    """
    tree = ast.parse((COMP / "const.py").read_text(encoding="utf-8"))
    table = next(
        ast.literal_eval(n.value) for n in tree.body
        if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", None) == "SHIFT_STATES"
    )
    reverse_code = next(
        ast.literal_eval(n.value) for n in tree.body
        if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", None) == "G6_REVERSE_SHIFT_CODE"
    )
    call = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and any(k.arg == "key" and getattr(k.value, "value", None) == "shift_state"
                for k in n.keywords)
    )
    ns = {"SHIFT_STATES": table}
    fields = {
        k.arg: eval(compile(ast.Expression(k.value), "const.py", "eval"), ns)
        for k in call.keywords if k.arg in ("options", "value_fn")
    }
    return SimpleNamespace(
        key="shift_state", value_path="shift_state", device_class="enum", **fields
    ), reverse_code

def decode_vin(vin):
    spec = importlib.util.spec_from_file_location("vin_descriptor_gear", COMP / "vin_descriptor.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.decode(vin)

class GearSensor(unittest.TestCase):
    G6 = "L1NNSGHA1SB000001"
    G9 = "L1NNSGHB1SB000001"
    UNKNOWN = "L1NNSGHZ1SB000001"

    def shown(self, vin, raw):
        description, reverse_code = shift_state_description()
        cls = load_class("XPengSensor", "sensor.py", G6_REVERSE_SHIFT_CODE=reverse_code)
        coordinator = SimpleNamespace(raw=raw, vin_info=decode_vin(vin) if vin else None)
        return cls(coordinator, description).native_value

    def test_code_3_is_r_on_a_g6(self):
        self.assertEqual(self.shown(self.G6, 3), "R")

    def test_code_3_stays_p_on_every_other_model(self):
        for vin in (self.G9, self.UNKNOWN, None):
            with self.subTest(vin=vin):
                self.assertEqual(self.shown(vin, 3), "P")

    def test_a_reversing_g6_is_driving(self):
        """The gear says R there, so the vehicle mode must not say Standby."""
        evidence = importlib.util.spec_from_file_location(
            "drive_evidence_mode", COMP / "drive_evidence.py")
        module = importlib.util.module_from_spec(evidence)
        sys.modules[evidence.name] = module
        evidence.loader.exec_module(module)
        modes = {0: "Parked", 1: "Standby", 2: "Driving"}
        base = load_class("XPengSensor", "sensor.py", G6_REVERSE_SHIFT_CODE=3)
        cls = load_class("XPengVehicleModeSensor", "sensor.py", XPengSensor=base,
                         VEHICLE_MODES=modes, vehicle_mode=module.vehicle_mode)
        description = SimpleNamespace(key="vehicle_mode", options=list(modes.values()))
        data = {"msg_content": {"instant": {
            "ext": {"vehicleMode": 2}, "drive": {"shift_state": 3}}}}
        shown = {
            vin: cls(SimpleNamespace(raw=3, data=data, vin_info=decode_vin(vin)),
                     description).native_value
            for vin in (self.G6, self.G9)
        }
        self.assertEqual(shown, {self.G6: "Driving", self.G9: "Standby"})

    def test_the_other_codes_do_not_depend_on_the_model(self):
        for vin in (self.G6, self.G9, self.UNKNOWN, None):
            for raw, name in ((0, "N"), (1, "D"), (2, "R"), (4, "P")):
                with self.subTest(vin=vin, raw=raw):
                    self.assertEqual(self.shown(vin, raw), name)

    def test_the_options_hold_each_gear_once(self):
        description, _ = shift_state_description()
        self.assertEqual(description.options, ["N", "D", "R", "P"])

class WindowStateAge(unittest.TestCase):
    def binary_sensor(self, key, stamp):
        spec = importlib.util.spec_from_file_location("door_guard_age", COMP / "door_guard.py")
        door_guard = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = door_guard
        spec.loader.exec_module(door_guard)
        cls = load_class("XPengBinarySensor", "binary_sensor.py",
                         BinarySensorEntity=object, age_attributes=door_guard.age_attributes)
        return cls(SimpleNamespace(raw=None, window_data_timestamp=stamp),
                   SimpleNamespace(key=key))

    def test_the_window_sensor_reports_the_age_of_its_section(self):
        from datetime import datetime, timedelta, timezone
        stamp = datetime.now(timezone.utc) - timedelta(minutes=5)
        attrs = self.binary_sensor("any_window_open", stamp).extra_state_attributes
        self.assertEqual(attrs["window_state_age_seconds"], 300)
        self.assertEqual(attrs["window_state_updated_at"], stamp.isoformat(timespec="seconds"))

    def test_no_stamp_means_no_attributes(self):
        self.assertEqual(self.binary_sensor("any_window_open", None).extra_state_attributes, {})

    def test_other_binary_sensors_carry_no_window_age(self):
        from datetime import datetime, timezone
        sensor = self.binary_sensor("bonnet", datetime.now(timezone.utc))
        self.assertEqual(sensor.extra_state_attributes, {})

class SeatPublication(unittest.IsolatedAsyncioTestCase):
    def seat(self, results, *, position=1, model=None):
        calls = []
        def send(*args):
            calls.append(args)
            return results.pop(0)
        async def confirmed(hass, client, vin, subsystem, content):
            result = send(vin, subsystem, content)
            if isinstance(result, Exception):
                raise result
            if not result:
                raise HAError(translation_key="command_not_sent")
        cls = load_class(
            "XPengSeatSelect", "select.py",
            async_send_confirmed=confirmed,
            VehicleCommandRejected=Refused,
        )
        entity = cls(SimpleNamespace(vehicle_type_code=model), SimpleNamespace(send_command=send),
                     "driver_seat_heat_select", "mdi:car-seat-heater",
                     position, "seat", ["Off", "Heat 3"], {"Off": (0, 1), "Heat 3": (3, 1)})
        async def executor(fn, *args):
            return fn(*args)
        entity.hass = SimpleNamespace(async_add_executor_job=executor)
        return entity, calls

    async def test_passenger_mapping_uses_the_model_at_send_time(self):
        # FJ (P7+) and FF (G6 Facelift, issue #38) address the front passenger
        # seat as cmd_type 2; every other measured car uses 0.
        for model in ("FJ", "FF", "ff", "EA", "UNKNOWN", None):
            for position in (0, 1, 3, 4):
                with self.subTest(model=model, position=position):
                    seat, calls = self.seat([True], position=position)
                    # The real startup discovers the model after construction.
                    seat.coordinator.vehicle_type_code = model
                    await seat.async_select_option("Off")
                    remapped = str(model or "").strip().upper() in ("FJ", "FF")
                    expected = 2 if remapped and position == 0 else position
                    self.assertEqual(calls[0][2]["cmd_type"], expected)

    async def test_the_remapped_off_first_and_level_share_the_position(self):
        """Both steps of a level change use the same (remapped) cmd_type."""
        for model in ("FJ", "FF"):
            with self.subTest(model=model):
                seat, calls = self.seat([True, True], position=0)
                seat.coordinator.vehicle_type_code = model
                with patch.object(asyncio, "sleep", new_callable=AsyncMock):
                    await seat.async_select_option("Heat 3")
                self.assertEqual([c[2] for c in calls], [
                    {"cmd_type": 2, "mode": 0, "cmd_value": 1},
                    {"cmd_type": 2, "mode": 3, "cmd_value": 1}])

    async def test_invalid_option_never_sends_off(self):
        seat, calls = self.seat([])
        with self.assertRaises(HAError) as raised:
            await seat.async_select_option("Unexpected")
        self.assertEqual(raised.exception.translation_key, "invalid_seat_option")
        self.assertEqual(calls, [])

    async def test_failed_preparatory_publish_stops_the_sequence(self):
        seat, calls = self.seat([False])
        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaises(HAError) as raised:
                await seat.async_select_option("Heat 3")
        self.assertEqual(raised.exception.translation_key, "command_not_sent")
        self.assertEqual(len(calls), 1)
        sleep.assert_not_awaited()

    async def test_failed_level_publish_is_reported(self):
        seat, calls = self.seat([True, False])
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaises(HAError):
                await seat.async_select_option("Heat 3")
        self.assertEqual([c[2]["mode"] for c in calls], [0, 3])

    async def test_a_refused_off_first_reset_still_sends_the_requested_level(self):
        """Issue #38: a G6 FL's front passenger refuses `mode 0` with code 8.

        The reset is a courtesy, not the request. Aborting on its refusal left
        the seat looking dead, because the level command was never sent at all.
        """
        seat, calls = self.seat([Refused(code=8), True], position=0)
        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep:
            await seat.async_select_option("Heat 3")
        self.assertEqual([c[2]["mode"] for c in calls], [0, 3])
        sleep.assert_not_awaited()

    async def test_a_refused_level_is_still_reported(self):
        """If the level itself is refused, the feature really is unsupported."""
        seat, calls = self.seat([True, Refused(code=8)], position=0)
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaises(Refused):
                await seat.async_select_option("Heat 3")
        self.assertEqual([c[2]["mode"] for c in calls], [0, 3])

    async def test_an_explicit_off_is_a_request_and_reports_its_refusal(self):
        """`Off` is not a reset - refusing it must reach the caller."""
        seat, calls = self.seat([Refused(code=8)], position=0)
        with self.assertRaises(Refused):
            await seat.async_select_option("Off")
        self.assertEqual(len(calls), 1)

    async def test_timeout_on_requested_level_is_not_reported_as_success(self):
        seat, calls = self.seat([True, HAError(translation_key="command_not_confirmed")])
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaises(HAError) as raised:
                await seat.async_select_option("Heat 3")
        self.assertEqual(raised.exception.translation_key, "command_not_confirmed")
        self.assertEqual([c[2]["mode"] for c in calls], [0, 3])

    async def test_success_preserves_the_measured_command_encoding(self):
        seat, calls = self.seat([True, True])
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            await seat.async_select_option("Heat 3")
        self.assertEqual([c[2] for c in calls], [
            {"cmd_type": 1, "mode": 0, "cmd_value": 1},
            {"cmd_type": 1, "mode": 3, "cmd_value": 1}])

spec = importlib.util.spec_from_file_location("feedback_errors", COMP / "xpeng_errors.py")
errors = importlib.util.module_from_spec(spec)
spec.loader.exec_module(errors)

class EnglishFeedback(unittest.TestCase):
    def test_supported_response_codes_have_english_messages(self):
        self.assertEqual(errors.command_response_message(200), "Command accepted")
        self.assertIn("not supported", errors.command_response_message(8))
        self.assertIn("13023", errors.command_response_message(13023))

    def test_sensor_translates_display_and_preserves_vendor_message(self):
        cls = load_class("XPengCommandFeedbackSensor", "sensor.py",
                         command_response_message=errors.command_response_message)
        fb = {"code": 8, "message": "Nicht unterstützt für dieses Fahrzeug"}
        sensor = cls(SimpleNamespace(last_command_feedback=fb, command_feedback_count=1,
                                     command_feedbacks=deque([fb])))
        self.assertIn("not supported", sensor.native_value)
        self.assertEqual(sensor.extra_state_attributes["message"], fb["message"])

if __name__ == "__main__":
    unittest.main()
