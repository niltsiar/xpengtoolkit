"""Exercise bundled-card install, upgrades and migration with no vehicle access."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
FILE = ROOT / "custom_components/xpeng/frontend.py"
spec = importlib.util.spec_from_file_location("xpeng_card_frontend", FILE)
frontend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(frontend)


class StorageResources:
    def __init__(self, items=()):
        self.items = [dict(item) for item in items]
        self.loaded = False
        self.writes = []

    async def async_get_info(self):
        self.loaded = True
        return {"resources": len(self.items)}

    def async_items(self):
        assert self.loaded, "Resources must be loaded before reading them"
        return self.items

    async def async_create_item(self, data):
        assert self.loaded
        item = {"id": "new-card", "url": data["url"], "type": data["res_type"]}
        self.items.append(item)
        self.writes.append(("create", data))
        return item

    async def async_update_item(self, item_id, data):
        assert self.loaded
        item = next(item for item in self.items if item["id"] == item_id)
        item.update(url=data["url"], type=data["res_type"])
        self.writes.append(("update", item_id))

    async def async_delete_item(self, item_id):
        self.items[:] = [item for item in self.items if item["id"] != item_id]
        self.writes.append(("delete", item_id))


@dataclass
class StaticPathConfig:
    url_path: str
    path: str
    cache_headers: bool


class CardRegistrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.extra = []
        modules = {}
        for name in (
            "homeassistant", "homeassistant.components",
            "homeassistant.components.frontend", "homeassistant.components.http",
            "homeassistant.components.lovelace",
            "homeassistant.components.lovelace.resources",
        ):
            modules[name] = ModuleType(name)
        modules["homeassistant.components.frontend"].add_extra_js_url = (
            lambda hass, url: self.extra.append(url)
        )
        modules["homeassistant.components.frontend"].remove_extra_js_url = lambda hass, url: self.extra.remove(url)
        modules["homeassistant.components.http"].StaticPathConfig = StaticPathConfig
        modules["homeassistant.components.lovelace.resources"].ResourceStorageCollection = StorageResources
        self.patcher = patch.dict(sys.modules, modules)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def hass(self, resources, *, legacy=False, enabled=True):
        async def executor(fn):
            return fn()
        lovelace = {"resources": resources} if legacy else SimpleNamespace(resources=resources)
        return SimpleNamespace(
            data={"lovelace": lovelace},
            config_entries=SimpleNamespace(async_entries=lambda domain: [SimpleNamespace(entry_id="car", options={"enable_vehicle_card": enabled})]),
            http=SimpleNamespace(async_register_static_paths=AsyncMock()),
            async_add_executor_job=executor,
        )

    async def test_default_does_not_install_or_migrate_anything(self):
        old = {"id": "manual", "url": "/local/xpeng-vehicle-card/xpeng-vehicle-card.js", "type": "module"}
        resources = StorageResources([old])
        hass = self.hass(resources, enabled=False)
        await frontend.async_setup_card(hass)
        self.assertEqual(resources.items, [old])
        self.assertFalse(resources.loaded)
        hass.http.async_register_static_paths.assert_not_awaited()
        self.assertEqual(self.extra, [])

    async def test_disabling_cleans_only_managed_resource(self):
        other = {"id": "vacuum", "url": "/local/vacuum.js", "type": "module"}
        resources = StorageResources([other])
        hass = self.hass(resources)
        await frontend.async_setup_card(hass)
        hass.config_entries.async_entries = lambda domain: []
        await frontend.async_setup_card(hass)
        self.assertEqual(resources.items, [other])

    async def test_removing_one_vehicle_keeps_resource_for_another_opted_in_vehicle(self):
        resources = StorageResources()
        hass = self.hass(resources)
        await frontend.async_setup_card(hass)
        hass.config_entries.async_entries = lambda domain: [
            SimpleNamespace(entry_id="second", options={"enable_vehicle_card": True})
        ]
        await frontend.async_remove_card(hass, "car")
        self.assertEqual(len(resources.items), 1)
        await frontend.async_remove_card(hass, "second")
        self.assertEqual(resources.items, [])

    async def test_yaml_cleanup_stops_global_module_loading(self):
        hass = self.hass(SimpleNamespace(data=[]))
        await frontend.async_setup_card(hass)
        self.assertEqual(len(self.extra), 1)
        await frontend.async_remove_card(hass, "car")
        self.assertEqual(self.extra, [])

    async def test_clean_install_ships_and_registers_one_module(self):
        resources = StorageResources()
        hass = self.hass(resources)
        await frontend.async_setup_card(hass)
        self.assertEqual(len(resources.items), 1)
        self.assertEqual(resources.items[0]["type"], "module")
        digest = hashlib.sha256(frontend.CARD_PATH.read_bytes()).hexdigest()[:12]
        self.assertEqual(resources.items[0]["url"], f"{frontend.CARD_URL}?v={digest}")
        route = hass.http.async_register_static_paths.call_args.args[0][0]
        self.assertEqual(Path(route.path), frontend.CARD_PATH)
        self.assertEqual(route.url_path, frontend.CARD_URL)
        self.assertFalse(route.cache_headers)
        self.assertEqual(self.extra, [])

    async def test_legacy_resource_migrates_without_changing_its_id_or_others(self):
        other = {"id": "vacuum", "url": "/local/vacuum.js", "type": "module"}
        resources = StorageResources([
            other, {"id": "existing", "url": "/local/xpeng-vehicle-card/xpeng-vehicle-card.js?v=0.1.6", "type": "module"}
        ])
        await frontend.async_setup_card(self.hass(resources))
        self.assertEqual(resources.items[0], other)
        self.assertEqual(resources.items[1]["id"], "existing")
        self.assertTrue(resources.items[1]["url"].startswith(frontend.CARD_URL + "?v="))
        self.assertEqual(resources.writes, [("update", "existing")])

    async def test_duplicate_old_and_new_resources_collapse_to_one(self):
        resources = StorageResources([
            {"id": "old", "url": "/local/xpeng-vehicle-card/xpeng-vehicle-card.js?x=1", "type": "js"},
            {"id": "duplicate", "url": frontend.CARD_URL + "?v=stale", "type": "module"},
        ])
        await frontend.async_setup_card(self.hass(resources))
        self.assertEqual([item["id"] for item in resources.items], ["old"])
        self.assertEqual(resources.items[0]["type"], "module")

    async def test_similarly_named_and_external_resources_are_not_migrated(self):
        others = [
            {"id": "external", "url": "https://example.com" + frontend.CARD_URL, "type": "module"},
            {"id": "similar", "url": frontend.CARD_URL + ".custom", "type": "module"},
        ]
        resources = StorageResources(others)
        await frontend.async_setup_card(self.hass(resources))
        self.assertEqual(resources.items[:2], others)
        self.assertEqual(len(resources.items), 3)

    async def test_multiple_cars_and_reload_register_once(self):
        resources = StorageResources()
        hass = self.hass(resources)
        await asyncio.gather(*(frontend.async_setup_card(hass) for _ in range(3)))
        await frontend.async_setup_card(hass)
        hass.http.async_register_static_paths.assert_awaited_once()
        self.assertEqual(len(resources.items), 1)
        self.assertEqual(len(resources.writes), 1)

    async def test_existing_current_resource_is_not_rewritten(self):
        resources = StorageResources([{"id": "current", "url": frontend._card_url(), "type": "module"}])
        await frontend.async_setup_card(self.hass(resources))
        self.assertEqual(resources.writes, [])

    async def test_upgrade_replaces_stale_cache_url(self):
        resources = StorageResources([{"id": "current", "url": frontend.CARD_URL + "?v=old", "type": "module"}])
        await frontend.async_setup_card(self.hass(resources))
        self.assertEqual(resources.items[0]["url"], frontend._card_url())
        self.assertEqual(resources.items[0]["id"], "current")

    async def test_yaml_resources_are_untouched_and_module_autoloads(self):
        items = [{"url": "/local/another-card.js", "type": "module"}]
        yaml = SimpleNamespace(data=items)
        await frontend.async_setup_card(self.hass(yaml))
        self.assertEqual(yaml.data, items)
        self.assertEqual(self.extra, [frontend._card_url()])

    async def test_old_home_assistant_dict_layout(self):
        resources = StorageResources()
        await frontend.async_setup_card(self.hass(resources, legacy=True))
        self.assertEqual(len(resources.items), 1)

    async def test_headless_home_assistant_skips_frontend(self):
        await frontend.async_setup_card(SimpleNamespace(data={}))
        await frontend.async_setup_card(SimpleNamespace(data={"lovelace": object()}))

    async def test_optional_frontend_failure_does_not_abort_and_can_retry(self):
        resources = StorageResources()
        hass = self.hass(resources)
        hass.http.async_register_static_paths.side_effect = OSError("unavailable")
        with self.assertLogs(frontend._LOGGER, level="ERROR"):
            await frontend.async_setup_card(hass)
        self.assertEqual(resources.items, [])
        hass.http.async_register_static_paths.side_effect = None
        await frontend.async_setup_card(hass)
        self.assertEqual(len(resources.items), 1)

    async def test_resource_failure_retries_without_registering_static_twice(self):
        resources = StorageResources()
        hass = self.hass(resources)
        with patch.object(resources, "async_create_item", side_effect=OSError("storage unavailable")):
            with self.assertLogs(frontend._LOGGER, level="ERROR"):
                await frontend.async_setup_card(hass)
        await frontend.async_setup_card(hass)
        hass.http.async_register_static_paths.assert_awaited_once()
        self.assertEqual(len(resources.items), 1)


#: Draws the card for one car, uses its controls, and prints what it showed and sent.
CARD_SCRIPT = r"""
const vm = require("node:vm"), fs = require("node:fs");
const registry = new Map(), preview = {}, sent = [];
class HTMLElement {
  attachShadow() {
    this.shadowRoot = {innerHTML: "", listeners: {}, activeElement: null,
      addEventListener(type, fn) { this.listeners[type] = fn; },
      querySelector: selector => selector === "[data-current-preview]" ? preview : null};
  }
  toggleAttribute() {}
}
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
  HTMLElement, window: {}, console: {info() {}}, queueMicrotask, URL,
  localStorage: {getItem: () => null},
  customElements: {get: k => registry.get(k), define: (k, v) => registry.set(k, v)}});
const card = new (registry.get("xpeng-vehicle-card"))();
const entity = (state, attributes = {}) => ({state, attributes, last_updated: new Date().toISOString()});
let refusal = null;
const hass = {config: {unit_system: {}}, themes: {}, locale: {language: "en"},
  services: {switch: {turn_on: {}, turn_off: {}}, number: {set_value: {}}},
  states: {
    "switch.xpeng_test_charging": entity("off"),
    "switch.xpeng_test_trunk_power": entity("off"),
    "number.xpeng_test_charge_current_limit": entity("16", {min: 6, max: 32, step: 1})},
  callService: async (domain, service, data, target) => {
    if (refusal) throw refusal;
    sent.push([`${domain}.${service}`, data, target.entity_id]);
  }};
card.setConfig({entity_prefix: "xpeng_test"});
card.hass = hass;
const draw = tab => { card._tab = tab; card._render(); return card.shadowRoot.innerHTML; };
const press = label => card._send([...card._actions.values()].find(a => a.label === label));
(async () => {
  const shown = {off: draw("controls")};
  await press("Start charging");
  hass.states["switch.xpeng_test_charging"].state = "on";
  shown.on = draw("controls");
  await press("Stop charging");
  shown.charging = draw("charging");
  const slider = {target: {dataset: {key: "charge_current_limit"}, value: "20"}};
  card.shadowRoot.listeners.input(slider);
  card.shadowRoot.listeners.change(slider);
  await new Promise(resolve => setImmediate(resolve));
  card._panel = "trunk_power";
  shown.trunk = draw("controls");
  await card._send([...card._actions.values()].find(
    a => a.key === "trunk_power" && a.service === "switch.turn_on"));
  const errors = [];
  for (refusal of [{message: "charging_start_rejected"},
                   {translation_key: "charging_start_rejected"}, {message: "No route"}]) {
    draw("controls");
    await press("Stop charging");
    errors.push(card.shadowRoot.innerHTML);
  }
  hass.locale.language = "sk";
  shown.slovak = draw("controls");
  console.log(JSON.stringify({shown, errors, sent, preview: preview.textContent}));
})();
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class CardScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        run = subprocess.run(["node", "-e", CARD_SCRIPT, str(frontend.CARD_PATH)],
                             capture_output=True, text=True, encoding="utf-8", timeout=30)
        assert run.returncode == 0, run.stderr
        cls.result = json.loads(run.stdout)

    def test_a_refusal_shows_a_sentence_and_not_its_translation_key(self):
        by_message, by_key, plain = self.result["errors"]
        for shown in (by_message, by_key):
            self.assertIn("Charging could not be started.", shown)
            self.assertNotIn("charging_start_rejected", shown)
        self.assertIn("No route", plain)

    def test_the_card_controls_charging_ac_current_and_trunk_power(self):
        shown = self.result["shown"]
        self.assertIn("Start charging", shown["off"])
        self.assertIn("Stop charging", shown["on"])
        self.assertIn("Trunk power", shown["trunk"])
        self.assertIn('data-key="charge_current_limit"', shown["charging"])
        self.assertEqual(self.result["preview"], "20")
        self.assertEqual(self.result["sent"], [
            ["switch.turn_on", {}, "switch.xpeng_test_charging"],
            ["switch.turn_off", {}, "switch.xpeng_test_charging"],
            ["number.set_value", {"value": 20}, "number.xpeng_test_charge_current_limit"],
            ["switch.turn_on", {}, "switch.xpeng_test_trunk_power"]])

    def test_the_card_speaks_the_language_of_the_user(self):
        shown = self.result["shown"]
        for english, slovak in (("Controls", "Ovl\u00e1danie"), ("Charging", "Nab\u00edjanie")):
            self.assertIn(f">{english}<", shown["on"])
            self.assertIn(f">{slovak}<", shown["slovak"])


if __name__ == "__main__":
    unittest.main()
