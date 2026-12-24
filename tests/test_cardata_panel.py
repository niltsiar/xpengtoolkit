#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The XPENG Data sidebar panel survives a reload (issue #46).

Reported 2026-12-13 on 0.7.8: saving any integration option made the sidebar
entry disappear, and reloading the integration did not bring it back — only a
Core restart did. Two things combined:

* ``async_unload_entry`` removes the panel on every unload. Its comment says
  "config entry deleted, not a reload", but it cannot tell them apart: it
  excludes its own entry from the list of "remaining" entries, so a
  single-entry reload looks like "no enabled entries left".
* ``async_register_panel`` used to start with ``if hass.data.get(_DATA_KEY):
  return`` — a once-per-process guard. The state dict deliberately survives an
  unload (so the static paths are not registered twice), so the setup that
  follows a save returned immediately and never re-added the sidebar entry.

The fix is the ``panel_registered`` flag as the guard, which is what these tests
pin: enable -> remove (a reload) -> enable must register again, and the bundle's
static paths must still be registered exactly once.

    python3 tests/test_cardata_panel.py
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import importlib
import importlib.util
import json
import shutil
import subprocess
import sys
import types
import unittest
from unittest import mock

import _component
import _real_component as rc

rc.install()
cardata_api = importlib.import_module("custom_components.xpeng.cardata_api")

_component.assert_is_default_target()
PANEL_PATH = _component.module_path("cardata_panel.py")


class _Hass:
    """Just the attributes the panel module touches."""

    def __init__(self) -> None:
        self.data: dict = {}
        self.http = types.SimpleNamespace(async_register_static_paths=self._static)
        self.static_calls = 0
        entry = types.SimpleNamespace(entry_id="car", options={})
        self.entry = entry
        self.data["xpeng"] = {"car": {}}
        self.config_entries = types.SimpleNamespace(async_entries=lambda _domain: [entry])

    async def _static(self, paths) -> None:
        self.static_calls += 1

    async def async_add_executor_job(self, fn, *args):
        return fn(*args)


PANEL_JS = PANEL_PATH.parent / "www" / "cardata-panel.js"


#: Opens the detail pages of a trip and a charge, and prints what they did.
PANEL_SCRIPT = r"""
const vm = require("node:vm"), fs = require("node:fs");
const calls = [], tiles = [], registry = new Map();
class HTMLElement {
  attachShadow() {
    const found = {};
    this.shadowRoot = {innerHTML: "", appendChild() {}, contains: () => true,
      querySelectorAll: () => [], querySelector(selector) {
        const name = selector.match(/data-[a-z-]+/)[0];
        if (!this.innerHTML.includes(name)) return null;
        return found[name] ??= {value: "", addEventListener(type, fn) { this[type] = fn; }};
      }};
  }
}
const layer = {addTo() {}, fitBounds() {}, invalidateSize() {}, remove() {}};
const L = {map: () => layer, polyline: () => layer, circleMarker: () => layer,
  tileLayer(url, options) { tiles.push([url, options.attribution]); return layer; }};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), {
  HTMLElement, URLSearchParams, setTimeout() {}, window: {L, alert() {}},
  document: {createElement: () => ({dataset: {}})},
  fetch: async () => ({ok: true, text: async () => ""}),
  customElements: {get: k => registry.get(k), define: (k, v) => registry.set(k, v)}});
(async () => {
  const panel = new (registry.get("xpeng-cardata-panel"))();
  panel._meta = {enabled: true};
  panel._hass = {callApi: async (method, path, body) => {
    if (method === "POST") calls.push([path, body]);
    return path.includes("/trips") ? {track: [{lat: 1, lon: 2}, {lat: 3, lon: 4}]}
      : {cost: 3, manual_cost: true};
  }};
  const settle = () => new Promise(resolve => setImmediate(resolve));
  await panel._openDetail("trip", "trip-1");
  await settle();
  await panel._openDetail("charge", "charge-1");
  for (const typed of ["12.5", "0", "-1", ""]) {
    panel.shadowRoot.querySelector("[data-charge-cost]").value = typed;
    panel.shadowRoot.querySelector("[data-save-cost]").click();
    await settle();
  }
  panel.shadowRoot.querySelector("[data-charge-cost]").value = "9";
  panel.shadowRoot.querySelector("[data-clear-cost]").click();
  await settle();
  console.log(JSON.stringify({calls, tiles}));
})();
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class PanelScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        run = subprocess.run(["node", "-e", PANEL_SCRIPT, str(PANEL_JS)],
                             capture_output=True, text=True, timeout=30)
        assert run.returncode == 0, run.stderr
        cls.result = json.loads(run.stdout)

    def test_the_route_map_uses_a_tile_server_that_allows_it_and_credits_it(self):
        # Measured 2026-12-13: tile.openstreetmap.org answers an embedded page with
        # "Access blocked". The credits are a licence condition.
        ((url, attribution),) = self.result["tiles"]
        self.assertTrue(url.startswith("https://server.arcgisonline.com/"), url)
        self.assertIn("https://www.openstreetmap.org/copyright", attribution)
        self.assertIn("https://www.esri.com/", attribution)

    def test_the_charge_detail_saves_and_clears_the_real_cost(self):
        """Issue #58. An empty field and "Use the rate" both go back to the rate."""
        self.assertEqual([body for _, body in self.result["calls"]], [
            {"id": "charge-1", "cost": cost} for cost in (12.5, 0, None, None)])
        views = []
        cardata_api.async_register_views(types.SimpleNamespace(
            data={}, http=types.SimpleNamespace(register_view=views.append)))
        for path in {path for path, _ in self.result["calls"]}:
            self.assertTrue(hasattr(
                {view.url: view for view in views}[f"/api/{path}"], "post"))


class PanelLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.calls = {"register": 0, "remove": 0}
        calls = self.calls

        panel_custom = types.ModuleType("homeassistant.components.panel_custom")

        async def _register_panel(hass, **kwargs):
            calls["register"] += 1
            # Home Assistant raises when the URL path is already taken.
            if calls["register"] > 1 and not calls.get("removed_since"):
                raise ValueError("Overwriting panel xpeng-cardata")

        panel_custom.async_register_panel = _register_panel

        frontend = types.ModuleType("homeassistant.components.frontend")

        def _remove_panel(hass, url, warn_if_unknown=False):
            calls["remove"] += 1
            calls["removed_since"] = True

        frontend.async_remove_panel = _remove_panel

        http = types.ModuleType("homeassistant.components.http")
        http.StaticPathConfig = lambda *a, **k: object()

        components = types.ModuleType("homeassistant.components")
        components.__path__ = []
        self._modules = {
            "homeassistant": types.ModuleType("homeassistant"),
            "homeassistant.core": types.ModuleType("homeassistant.core"),
            "homeassistant.components": components,
            "homeassistant.components.panel_custom": panel_custom,
            "homeassistant.components.frontend": frontend,
            "homeassistant.components.http": http,
        }
        self._modules["homeassistant.core"].HomeAssistant = object
        self._patcher = mock.patch.dict(sys.modules, self._modules)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        # A fresh module per test: the state lives on hass.data, not the module,
        # but a fresh load keeps the tests independent of each other.
        package = types.ModuleType("xpeng_panel_test")
        package.__path__ = [str(PANEL_PATH.parent)]
        const = types.ModuleType("xpeng_panel_test.const")
        const.DOMAIN = "xpeng"
        const.CONF_CARDATA_ENABLED = "cardata_enabled"
        const.DEFAULT_CARDATA_ENABLED = False
        sys.modules.update({package.__name__: package, const.__name__: const})
        spec = importlib.util.spec_from_file_location(
            "xpeng_panel_test.cardata_panel", PANEL_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.panel = module

    async def _enable(self, hass):
        calls = self.calls
        calls["removed_since"] = False
        hass.entry.options["cardata_enabled"] = True
        await self.panel.async_sync_panel(hass)

    async def test_enabling_twice_registers_once(self):
        hass = _Hass()
        await self._enable(hass)
        await self._enable(hass)
        self.assertEqual(self.calls["register"], 1)

    async def test_a_reload_puts_the_panel_back(self):
        """The reported sequence: unload removes it, setup must add it again."""
        hass = _Hass()
        await self._enable(hass)
        await self.panel.async_remove_panel(hass)   # what async_unload_entry does
        await self._enable(hass)                    # the setup that follows
        self.assertEqual(self.calls["remove"], 1)
        self.assertEqual(self.calls["register"], 2)
        self.assertTrue(hass.data[self.panel._DATA_KEY]["panel_registered"])

    async def test_the_bundle_is_served_once_across_a_reload(self):
        """Static paths must not be registered twice - HA refuses that."""
        hass = _Hass()
        await self._enable(hass)
        await self.panel.async_remove_panel(hass)
        await self._enable(hass)
        self.assertEqual(hass.static_calls, 1)

    async def test_disabling_removes_without_registering(self):
        hass = _Hass()
        await self._enable(hass)
        hass.entry.options["cardata_enabled"] = False
        await self.panel.async_sync_panel(hass)
        self.assertEqual(self.calls["remove"], 1)
        self.assertEqual(self.calls["register"], 1)
        self.assertFalse(hass.data[self.panel._DATA_KEY]["panel_registered"])

    async def test_removing_twice_is_harmless(self):
        hass = _Hass()
        await self._enable(hass)
        await self.panel.async_remove_panel(hass)
        await self.panel.async_remove_panel(hass)
        self.assertEqual(self.calls["remove"], 1)


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main(verbosity=2)
