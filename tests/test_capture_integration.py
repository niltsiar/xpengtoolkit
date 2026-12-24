#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The integration's capture wiring, on the real setup.

    python3 tests/test_capture_integration.py
    python3 -m unittest discover -s tests -v

``capture_recorder.note(...)`` once shipped against a recorder that only had
``_note``: an AttributeError on paho's thread for each topic the broker answered.
"""

from __future__ import annotations

import importlib
import json
import pathlib
import re
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402
import _real_component as rc  # noqa: E402

VEHICLES = "/biz/v5/vehicle/v2/myVehicles"
WIDGET = "/biz/v5/widget/vehicle/state"


class TheRealEntryRecords(rc.CarCase):
    def setUp(self):
        super().setUp()
        self.directory = self.enterContext(tempfile.TemporaryDirectory())

    async def record(self, hass=None, **options):
        return await self.start(hass, rc.entry(
            capture_enabled=True, capture_path=self.directory, **options))

    def journal(self):
        journal = importlib.import_module("custom_components.xpeng.can_journal")
        parts = sorted(pathlib.Path(self.directory).glob("*.xpgcan"))
        self.assertEqual(len(parts), 1)
        reader = journal.JournalReader(str(parts[0]))
        return list(reader.messages()), reader.scan().notes

    async def test_the_frames_and_the_answers_of_the_broker_reach_the_file(self):
        hass, data, client = await self.record(capture_topics="can/one\ncan/two")
        for mid, topic, code in ((11, "can/one", 0), (12, "can/two", 135)):
            client._subscription_mids[mid] = topic
            client._on_subscribe(None, None, mid, [code])
        await self.push(client, instant={"charge": {"battery_soc": 60}})
        self.assertLessEqual({"can/one", "can/two"}, {
            call.args[0] for call in client._client.subscribe.call_args_list})
        self.assertTrue(await self.xpeng.async_unload_entry(hass, data["entry"]))
        self.assertFalse(data["capture"].running)

        frames, notes = self.journal()
        self.assertEqual([frame.topic for frame in frames], [client.recv_topic])
        self.assertEqual(json.loads(frames[0].payload)["target_id"], rc.VIN)
        self.assertEqual(
            [(note["event"], note["topic"]) for note in notes if "topic" in note],
            [("subscribe_ok", "can/one"), ("subscribe_refused", "can/two")])

    async def test_a_second_setup_stops_the_first_recorder_off_the_loop(self):
        hass, data, _ = await self.record()
        first, threads = data["capture"], []
        stop = first.stop

        def recorded(*args):
            threads.append(threading.get_ident())
            return stop(*args)

        with mock.patch.object(first, "stop", recorded):
            _, data, _ = await self.record(hass)
        self.assertFalse(first.running)
        self.assertTrue(data["capture"].running)
        with mock.patch.object(data["capture"], "stop", side_effect=lambda *args: (
                threads.append(threading.get_ident()), {})[1]) as last:
            await self.xpeng.async_unload_entry(hass, data["entry"])
        last.assert_called_once()
        data["capture"].stop()
        self.assertEqual(len(threads), 2)
        self.assertNotIn(threading.get_ident(), threads)

    async def widget_polls(self, hass, data):
        """Run both polls that read the widget; the sinks they hand over."""
        sinks = []

        def answer(config, tenant, tokens, path, *args, raw_body_sink=None, **kwargs):
            if path == VEHICLES:
                return [{"vin": rc.VIN, "vehicleTypeCode": "TYPE"}]
            if path != WIDGET:
                return None
            sinks.append(raw_body_sink)
            if raw_body_sink is not None:
                raw_body_sink(b"body %d" % len(sinks))
            return {"charge": {"battery_soc": 55}}

        self.rest.side_effect = answer
        for name in ("_poll_rest_data", "_poll_widget_fallback"):
            data["coordinator"].last_energy_data_timestamp = None
            await rc.timer(hass, name)(None)
            await rc.settle(hass)
        self.assertEqual(len(sinks), 2)
        return sinks

    async def test_both_widget_polls_record_the_body(self):
        hass, data, _ = await self.record()
        await self.widget_polls(hass, data)
        data["capture"].stop()
        frames, _ = self.journal()
        self.assertEqual([(frame.topic, frame.payload) for frame in frames], [
            ("rest" + WIDGET, b"body 1"), ("rest" + WIDGET, b"body 2")])

    async def test_the_widget_body_is_not_recorded_without_a_capture(self):
        hass, data, _ = await self.start()
        self.assertIsNone(data["capture"])
        self.assertEqual(await self.widget_polls(hass, data), [None, None])


class OptionsAreWired(rc.CarCase):
    async def test_the_options_form_exposes_them(self):
        flow = importlib.import_module(
            "custom_components.xpeng.config_flow").XPengOptionsFlow()
        flow.hass, flow.config_entry = rc.Hass(), rc.entry(
            capture_enabled=True, capture_path="/media/can", capture_topics="can/one")
        form = await flow.async_step_init()
        self.assertIs(rc.submit(form)["capture_enabled"], True)
        fields = rc.form_fields(form)
        for name, value in (("capture_path", "/media/can"), ("capture_topics", "can/one")):
            self.assertEqual(fields[name].description, {"suggested_value": value})

    def test_every_option_has_a_label_and_a_description(self) -> None:
        for name in ("strings.json", "translations/en.json"):
            document = json.loads(
                (_component.component_dir() / name).read_text(encoding="utf-8")
            )
            step = document["options"]["step"]["init"]
            for option in ("capture_enabled", "capture_path", "capture_topics"):
                with self.subTest(translation=name, option=option):
                    self.assertIn(option, step["data"])
                    self.assertIn(option, step.get("data_description", {}))
                    # Home Assistant rejects the whole form on a placeholder it
                    # cannot fill, so a label must not carry {braces}.
                    self.assertNotRegex(step["data"][option], re.compile(r"[{}]"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
