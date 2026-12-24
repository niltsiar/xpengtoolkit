#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The tyre-pressure display option: one default for four sensors, Home Assistant converts.

Home Assistant already converts a pressure sensor's display unit and lets the user
pick kPa/psi/bar per entity; that per-entity choice is stored in the entity registry
and wins over anything the integration suggests. This option only removes the
busywork of editing four tyres by hand, so the contract is:

1. the stored value maps to a Home Assistant *suggested* unit, or to nothing (the
   unit system decides);
2. an unknown or empty value falls back to "nothing" rather than breaking setup;
3. the option reaches the options form and the four sensors set the attribute;
4. every language carries the two new strings.

    python3 tests/test_tyre_pressure_unit.py
"""

from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import importlib
import json
import unittest

import _component
import _real_component as rc

xpeng = rc.install()
config_flow = importlib.import_module("custom_components.xpeng.config_flow")
const = importlib.import_module("custom_components.xpeng.const")
display = importlib.import_module("custom_components.xpeng.display_units")

TRANSLATIONS = _component.component_dir() / "translations"


class TestMapping(unittest.TestCase):
    def test_system_means_no_suggestion(self):
        self.assertIsNone(display.suggested_tyre_pressure_unit("system"))
        self.assertIsNone(display.suggested_tyre_pressure_unit(""))

    def test_the_three_units_pass_through(self):
        for unit in ("kPa", "psi", "bar"):
            self.assertEqual(display.suggested_tyre_pressure_unit(unit), unit)

    def test_surrounding_whitespace_is_tolerated(self):
        self.assertEqual(display.suggested_tyre_pressure_unit(" psi "), "psi")

    def test_an_unknown_value_falls_back_to_the_unit_system(self):
        """A hand-edited entry or a future value must not take entity setup down."""
        for value in (None, "Pa", "kpa", "PSI", 3, ["bar"]):
            with self.subTest(value=value):
                self.assertIsNone(display.suggested_tyre_pressure_unit(value))

    def test_only_units_home_assistant_can_convert_from_kpa_are_offered(self):
        # HA's pressure device-class table covers all three, so the conversion is
        # HA's - the integration never converts a value itself.
        self.assertEqual(set(display.TYRE_PRESSURE_UNITS), {"kPa", "psi", "bar"})

    def test_the_form_choices_are_a_list(self):
        """HA's SelectSelector CONFIG_SCHEMA is probatio.Any([str], [select_option]).

        That is a *list* of strings or a *list* of option dicts. A tuple passes
        mypy and reads the same, but is rejected when the form is built - it took
        the whole Configure dialog down with "400: Bad Request" in 0.6.32.
        """
        self.assertIsInstance(display.TYRE_PRESSURE_UNIT_OPTIONS, list)

    def test_the_form_choices_match_the_mapping(self):
        values = [option["value"] for option in display.TYRE_PRESSURE_UNIT_OPTIONS]
        self.assertEqual(values, ["system", "kPa", "psi", "bar"])
        self.assertEqual(values[0], display.DEFAULT_TYRE_PRESSURE_UNIT)
        for option in display.TYRE_PRESSURE_UNIT_OPTIONS:
            self.assertTrue(option["label"])


class TestWiring(unittest.IsolatedAsyncioTestCase):
    async def test_the_options_form_offers_it(self):
        for stored, shown in (({}, "system"), ({"tyre_pressure_unit": "bar"}, "bar")):
            with self.subTest(stored=stored):
                flow = config_flow.XPengOptionsFlow()
                flow.config_entry = rc.Entry({"vin": rc.VIN}, stored)
                form = await flow.async_step_init()
                marker = rc.form_fields(form)["tyre_pressure_unit"]
                self.assertEqual(marker.default, shown)
                self.assertEqual(form["data_schema"].schema[marker].options,
                                 display.TYRE_PRESSURE_UNIT_OPTIONS)

    async def test_only_the_tyre_sensors_get_the_suggestion(self):
        tyres = {f"tyre_pressure_{wheel}" for wheel in ("fl", "fr", "rl", "rr")}
        for unit, suggested in (("bar", dict.fromkeys(tyres, "bar")), ("system", {})):
            with self.subTest(unit=unit):
                hass, _ = await rc.live(self, xpeng, tyre_pressure_unit=unit)
                sensors = await rc.platform_entities(xpeng, hass, "sensor")
                self.assertEqual(
                    {key: vars(sensor)["_attr_suggested_unit_of_measurement"]
                     for key, sensor in sensors.items()
                     if "_attr_suggested_unit_of_measurement" in vars(sensor)},
                    suggested)
                for tyre in tyres:
                    self.assertEqual(
                        sensors[tyre].entity_description.native_unit_of_measurement,
                        const.UnitOfPressure.KPA)


class TestTranslationsCarryIt(unittest.TestCase):
    def test_every_language_has_both_keys(self):
        for path in sorted(TRANSLATIONS.glob("*.json")):
            if path.stem in {"strings"}:
                continue
            with self.subTest(language=path.stem):
                data = json.loads(path.read_text(encoding="utf-8"))
                init = data["options"]["step"]["init"]
                self.assertIn("tyre_pressure_unit", init["data"])
                self.assertIn("tyre_pressure_unit", init["data_description"])
                self.assertTrue(init["data"]["tyre_pressure_unit"])
                self.assertTrue(init["data_description"]["tyre_pressure_unit"])


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main(verbosity=2)
