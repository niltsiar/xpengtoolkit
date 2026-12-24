#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for the credential and MQTT health entities. Standard library only.

    python3 tests/test_health_sensors.py
    python3 -m unittest discover -s tests -v

Why these exist: when a credential dies this integration goes quiet rather than
loud. The push stream stops, every vehicle entity freezes at its last value, and
that is indistinguishable from a parked car — "nothing arrived" is the *normal*
state of an asleep vehicle. The three entities added alongside this test are
supposed to make the broken case visible, so what is pinned here is

* the rule they decide with, ``health.credentials_health`` — deliberately free of
  Home Assistant so it can be exercised in a bare interpreter, and called by the
  entities rather than reimplemented, so these tests describe what ships; and
* the wiring that fails *silently* when it is wrong: a translation key with no
  name in ``translations/en.json`` leaves an entity unnamed, and a name another
  entity already claims lands the new one on a ``_2`` entity id instead of the
  id anyone would write in an automation.
"""

from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import importlib
import importlib.util
import json
import re
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import _component
import _real_component as rc

COMPONENT = _component.component_dir()

# Loaded by path, not imported as `custom_components.xpeng.health`: that would
# execute the package's __init__, which imports Home Assistant, which is not
# installed here (and must not need to be). This module is deliberately free of
# HA imports — that is the point of it existing.
_HEALTH_PATH = _component.module_path("health.py")
_spec = importlib.util.spec_from_file_location("health", _HEALTH_PATH)
assert _spec and _spec.loader
health = importlib.util.module_from_spec(_spec)
sys.modules["health"] = health
_spec.loader.exec_module(health)

xpeng = rc.install()
api = importlib.import_module("custom_components.xpeng.xpeng_api")
const = importlib.import_module("custom_components.xpeng.const")

DEFAULT_INTERVAL = 45

NOW = 1_000_000.0


def _health(**overrides):
    """`credentials_health` with the uninteresting arguments filled in.

    `interval` is accepted as a shorter spelling of `refresh_interval`, because
    the tests read better that way and the mapping is one line.
    """
    if "interval" in overrides:
        overrides["refresh_interval"] = overrides.pop("interval")
    params = {
        "now": NOW,
        "last_success": NOW - 1.0,
        "consecutive_failures": 0,
        "refresh_interval": DEFAULT_INTERVAL,
    }
    params.update(overrides)
    return health.credentials_health(**params)


def _entity_names(domain: str, filename: str = "translations/en.json") -> dict:
    data = json.loads((COMPONENT / filename).read_text(encoding="utf-8"))
    return {
        key: (entry or {}).get("name")
        for key, entry in data["entity"][domain].items()
    }


def _slug(name: str) -> str:
    """Home Assistant's object-id slug, near enough for ASCII entity names."""
    return re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_")


class TestCredentialsHealth(unittest.TestCase):
    """The decision itself — the case that matters is the false negative."""

    def test_a_fresh_success_with_no_failures_is_valid(self):
        result = _health(now=NOW, last_success=NOW - 5.0)
        self.assertTrue(result["valid"])
        self.assertEqual(result["reason"], "ok")
        self.assertEqual(result["age_s"], 5)
        self.assertEqual(result["stale_after_s"], 3 * DEFAULT_INTERVAL)

    def test_the_bound_is_inclusive(self):
        """`age_s <= stale_after_s`: exactly at the bound is still healthy.

        Off-by-one here would flap the entity at the precise moment it is
        supposed to be reporting a healthy loop.
        """
        result = _health(now=NOW, last_success=NOW - 3 * DEFAULT_INTERVAL)
        self.assertTrue(result["valid"])
        self.assertEqual(result["age_s"], 3 * DEFAULT_INTERVAL)

    def test_one_second_past_the_bound_is_invalid(self):
        age = 3 * DEFAULT_INTERVAL + 1
        result = _health(now=NOW, last_success=NOW - age)
        self.assertFalse(result["valid"])
        self.assertEqual(result["age_s"], age)
        self.assertEqual(result["stale_after_s"], 135)
        self.assertEqual(result["reason"], f"no successful refresh for {age}s")

    def test_failures_invalidate_a_recent_success(self):
        result = _health(now=NOW, last_success=NOW - 1.0, consecutive_failures=2)
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "2 consecutive failures")
        # The age is still reported: the attributes must not hide the fact that
        # a refresh did succeed recently, only that the loop is failing now.
        self.assertEqual(result["age_s"], 1)

    def test_failures_are_named_even_when_the_success_is_also_stale(self):
        """The observation wins over the inference.

        A counted failure says what is wrong; "no successful refresh for Ns"
        only says what it looks like. Both are off, so the reason should be the
        one that names a cause.
        """
        result = _health(
            now=NOW, last_success=NOW - 10_000.0, consecutive_failures=3
        )
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "3 consecutive failures")

    def test_a_live_connection_is_valid_without_a_recent_mint(self):
        """Mint-on-demand: while connected there are no mints to stamp the sensor."""
        result = _health(
            last_success=NOW - 600,
            connected=True,
        )
        self.assertTrue(result["valid"])
        self.assertEqual(result["reason"], health.REASON_CONNECTED)

    def test_connected_with_no_success_ever_is_still_valid(self):
        result = _health(last_success=None, connected=True)
        self.assertTrue(result["valid"])
        self.assertEqual(result["reason"], health.REASON_CONNECTED)

    def test_a_refusal_invalidates_even_a_live_connection(self):
        result = _health(connected=True, consecutive_failures=1)
        self.assertFalse(result["valid"])

    def test_disconnected_still_uses_the_staleness_rule(self):
        result = _health(last_success=NOW - 600, connected=False)
        self.assertFalse(result["valid"])

    def test_never_succeeded_says_so(self):
        result = _health(last_success=None)
        self.assertFalse(result["valid"])
        self.assertIsNone(result["age_s"])
        self.assertEqual(result["reason"], "no successful refresh yet")
        self.assertEqual(result["stale_after_s"], 3 * DEFAULT_INTERVAL)

    def test_stale_after_scales_with_the_observed_interval(self):
        for interval, expected in ((45, 135), (15, 45), (60, 180), (300, 900)):
            with self.subTest(interval=interval):
                result = _health(interval=interval)
                self.assertEqual(result["stale_after_s"], expected)

    def test_an_interval_of_zero_cannot_call_anything_fresh(self):
        """No configured loop means no healthy loop to report."""
        result = _health(now=NOW, last_success=NOW - 1.0, interval=0)
        self.assertFalse(result["valid"])
        self.assertEqual(result["stale_after_s"], 0)
        self.assertEqual(result["reason"], "no successful refresh for 1s")

    def test_junk_inputs_degrade_instead_of_raising(self):
        """These are read from a live instance, mid-write and possibly broken.

        An entity that raises while Home Assistant asks for its state is worse
        than one that says "off": the traceback lands in the log once per write
        and the entity stops updating at all.
        """
        for last_success in ("nonsense", float("nan"), float("inf"), object(), True):
            with self.subTest(last_success=last_success):
                result = _health(last_success=last_success)
                self.assertFalse(result["valid"])
                self.assertEqual(result["reason"], "no successful refresh yet")
        for failures in (None, "nonsense", float("nan"), float("inf")):
            with self.subTest(failures=failures):
                self.assertTrue(
                    _health(consecutive_failures=failures)["valid"],
                    "an unreadable failure count must not manufacture a failure",
                )
        for interval in (None, "nonsense", float("nan")):
            with self.subTest(interval=interval):
                self.assertEqual(_health(interval=interval)["stale_after_s"], 0)

    def test_the_returned_shape_is_the_documented_one(self):
        self.assertEqual(
            set(_health()),
            {"valid", "age_s", "stale_after_s", "reason"},
        )


class TestIso(unittest.TestCase):
    def test_iso_round_trips_and_tolerates_nothing_to_format(self):
        text = health.iso(0)
        self.assertIsNotNone(text)
        self.assertEqual(
            datetime.fromisoformat(text).timestamp(), 0,
            "the attribute must be a parseable ISO 8601 instant",
        )
        self.assertIsNone(health.iso(None))
        self.assertIsNone(health.iso("nonsense"))


class TestAgeSeconds(unittest.TestCase):
    """The arithmetic behind `last_state_message_age_s` / `last_message_age_s`.

    Both feed an attribute on the mqtt-connected sensor, so the numbers an
    operator reads there are the numbers pinned here.
    """

    def test_a_normal_age_is_truncated_toward_zero(self):
        self.assertEqual(health.age_seconds(1000.0, 990.0), 10)
        self.assertEqual(health.age_seconds(1000.9, 990.0), 10)

    def test_nothing_to_measure_reads_zero(self):
        for timestamp in (None, "nonsense", float("nan"), float("inf")):
            with self.subTest(timestamp=timestamp):
                self.assertEqual(health.age_seconds(1000.0, timestamp), 0)
        # An unusable `now` is not a measurement either; treating it as the epoch
        # would publish a plausible-looking negative age instead of "unknown".
        self.assertEqual(health.age_seconds(float("inf"), 990.0), 0)
        self.assertEqual(health.age_seconds(None, 990.0), 0)

    def test_a_broken_clock_reads_negative_rather_than_zero(self):
        """A future timestamp must look wrong, not look like "just now".

        Clamping to 0 would turn the one visible symptom of a clock problem into
        the one value that means "healthy and chatty".
        """
        self.assertEqual(health.age_seconds(1000.0, 1010.0), -10)


class TestTranslationNames(unittest.TestCase):
    """A translation key with no name is an entity with no name."""

    KEYS = {
        "binary_sensor": ("credentials_valid", "mqtt_connected"),
        "sensor": ("last_data_update",),
    }

    def test_every_new_key_has_a_name_in_its_domain(self):
        for domain, keys in self.KEYS.items():
            names = _entity_names(domain)
            for key in keys:
                with self.subTest(domain=domain, key=key):
                    self.assertIn(
                        key, names,
                        f"entity.{domain}.{key}.name is missing from "
                        "translations/en.json — the entity would be unnamed",
                    )
                    self.assertTrue(str(names[key] or "").strip())

    def test_strings_json_agrees_with_en_json(self):
        """strings.json carries the same entity names, so it must be updated too.

        Missing it does not fail any import: the entity is named in the UI from
        translations/ and, for the integration's own source-of-truth, from
        strings.json — so a name added to one and not the other drifts silently.
        """
        for domain, keys in self.KEYS.items():
            en = _entity_names(domain)
            strings = _entity_names(domain, "strings.json")
            for key in keys:
                with self.subTest(domain=domain, key=key):
                    self.assertEqual(strings.get(key), en.get(key))

    def test_no_two_entity_names_slug_to_the_same_id_suffix(self):
        """Guard the trap this feature actually fell into.

        Home Assistant derives an entity's object id from the translated *name*
        (device-prefixed), not from the translation key. So two names that slug
        to the same suffix collide, and the second entity is created as
        `..._<suffix>_2` — an id nobody would guess and no automation names.

        This is not hypothetical: `entity.sensor.last_update` is named "Last data
        update", so the id `sensor.xpeng_<car>_last_data_update` is already taken.
        That is why the new timestamp sensor is named "Last data timestamp" and
        lives at `..._last_data_timestamp` — close enough to mean the same thing,
        and unambiguous.
        """
        for domain in self.KEYS:
            seen: dict = {}
            for key, name in _entity_names(domain).items():
                if not name:
                    continue
                suffix = _slug(name)
                other = seen.get(suffix)
                self.assertIsNone(
                    other,
                    f"entity.{domain}: {key!r} is named {name!r}, which slugs to "
                    f"{suffix!r} — already used by {other!r}. One of them would "
                    "be created as ..._2",
                )
                seen[suffix] = key


class TestShippedWiring(unittest.IsolatedAsyncioTestCase):
    """The rule under test must be the rule that ships."""

    async def test_the_new_entities_are_diagnostics_with_a_name(self):
        hass, _ = await rc.live(self, xpeng)
        binary = await rc.platform_entities(xpeng, hass, "binary_sensor")
        sensors = await rc.platform_entities(xpeng, hass, "sensor")
        for entities, key in ((binary, "credentials_valid"), (binary, "mqtt_connected"),
                              (sensors, "last_data_update")):
            with self.subTest(key):
                self.assertEqual(entities[key]._attr_translation_key, key)
                self.assertEqual(entities[key]._attr_entity_category, "diagnostic")

    async def test_the_credentials_sensor_answers_with_the_tested_rule(self):
        for options, interval in (({}, DEFAULT_INTERVAL), ({"mqtt_refresh_interval": 60}, 60)):
            hass, data = await rc.live(self, xpeng, **options)
            sensor = (await rc.platform_entities(
                xpeng, hass, "binary_sensor"))["credentials_valid"]
            for age, failures, connected in (
                    (3 * interval, 0, False), (3 * interval + 1, 0, False),
                    (1, 2, False), (9999, 0, True), (9999, 1, True)):
                with self.subTest(interval=interval, age=age, failures=failures,
                                  connected=connected):
                    data["mqtt_client"] = SimpleNamespace(connected=connected)
                    data["refresh_state"].update(
                        last_success_at=NOW - age, consecutive_failures=failures)
                    expected = _health(last_success=NOW - age, consecutive_failures=failures,
                                       interval=interval, connected=connected)
                    with mock.patch("time.time", return_value=NOW):
                        self.assertIs(sensor.is_on, expected.pop("valid"))
                        shown = sensor.extra_state_attributes
                    self.assertEqual({key: shown[key] for key in expected}, expected)

    async def test_the_mqtt_sensor_reads_the_public_clocks_of_the_client(self):
        hass, data = await rc.live(self, xpeng)
        sensor = (await rc.platform_entities(xpeng, hass, "binary_sensor"))["mqtt_connected"]
        for connected in (True, False):
            # The second clock is ahead of ours: that must show, not read as "just now".
            data["mqtt_client"] = SimpleNamespace(
                connected=connected, last_state_msg_ts=NOW - 30, last_msg_ts=NOW + 10)
            with self.subTest(connected=connected), mock.patch("time.time", return_value=NOW):
                self.assertIs(sensor.is_on, connected)
                self.assertEqual(sensor.extra_state_attributes, {
                    "connected": connected, "last_state_message_age_s": 30,
                    "last_message_age_s": -10})

    async def test_only_a_mint_that_gave_a_password_stamps_the_credential_age(self):
        """Not the setup, not a failed mint, and also a password that is not new."""
        timers = {}
        self.enterContext(mock.patch.object(
            xpeng, "async_track_time_interval",
            lambda hass, action, *args, **kwargs: (
                timers.update({action.__name__: action}) or (lambda: None))))
        _, data = await rc.live(self, xpeng)
        coordinator, client = data["coordinator"], data["mqtt_client"]
        self.assertIsNone(coordinator.credential_timestamp)

        minted = rc.account()
        client.connected, client.credentials_expired = False, True
        client._password, client._client_id = minted["password"], minted["clientId"]
        with mock.patch.object(api, "create_mqtt_account", side_effect=OSError("no route")):
            await timers["_refresh_mqtt_creds"](None)
        self.assertIsNone(coordinator.credential_timestamp)

        await timers["_refresh_mqtt_creds"](None)
        self.assertIsNotNone(coordinator.credential_timestamp)
        client.stage_credentials.assert_not_called()

    def test_the_shipped_interval_is_the_documented_one(self):
        """At default options the bound is 3 * 45 = 135s."""
        self.assertEqual(const.DEFAULT_MQTT_REFRESH_INTERVAL, DEFAULT_INTERVAL)
        self.assertEqual(health.STALE_INTERVALS, 3)


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main(verbosity=2)
