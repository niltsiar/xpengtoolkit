#!/usr/bin/env python3
"""The XPENG Data HTTP views and sidebar panel against a stubbed Home Assistant.

    python3 tests/test_cardata_api.py

The views and the panel module import only a small Home Assistant surface (the
view base class, ``panel_custom``, ``frontend``), so this stubs that surface and
drives the real handlers with fake requests. The entry update listener is the
real one, read out of ``__init__.py``.
"""
from __future__ import annotations

from _import_isolation import ImportIsolation
_IMPORTS = ImportIsolation()

import __future__
import ast
import asyncio
import importlib.util
import logging
import pathlib
import sys
import types
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402

PKG = _component.component_dir()


def _literals(path: pathlib.Path, prefixes: tuple[str, ...]) -> dict:
    values = {}
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name = node.target.id
            if name.startswith(prefixes) and node.value is not None:
                values[name] = ast.literal_eval(node.value)
    return values


def _module(name: str, **attrs) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    sys.modules[name] = module
    return module


class _View:
    requires_auth = True


class _StaticPathConfig:
    def __init__(self, url, path, cache_headers):
        self.url, self.path, self.cache_headers = url, path, cache_headers


PANELS: list[dict] = []
REMOVED: list[str] = []


async def _register_panel(hass, **kwargs):
    PANELS.append(kwargs)


def _remove_panel(hass, url, warn_if_unknown=True):
    REMOVED.append(url)


_module("homeassistant")
_module("homeassistant.core", HomeAssistant=object)
components = _module("homeassistant.components")
components.http = _module(
    "homeassistant.components.http",
    HomeAssistantView=_View, StaticPathConfig=_StaticPathConfig,
)
components.panel_custom = _module(
    "homeassistant.components.panel_custom", async_register_panel=_register_panel
)
components.frontend = _module(
    "homeassistant.components.frontend", async_remove_panel=_remove_panel
)
_module("custom_components").__path__ = []
_module("custom_components.xpeng").__path__ = [str(PKG)]
CONST = _module(
    "custom_components.xpeng.const",
    **_literals(PKG / "const.py", ("DOMAIN", "CONF_CARDATA", "DEFAULT_CARDATA")),
)


def _load(name: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(
        f"custom_components.xpeng.{name}", PKG / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


api = _load("cardata_api")
panel = _load("cardata_panel")


def _update_listener():
    """``_async_update_listener`` exactly as ``__init__.py`` defines it."""
    source = (PKG / "__init__.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    node = next(
        n for n in tree.body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_async_update_listener"
    )
    namespace = {"DOMAIN": CONST.DOMAIN, "_LOGGER": logging.getLogger(__name__)}
    code = compile(
        ast.Module(body=[node], type_ignores=[]), "__init__.py", "exec",
        flags=__future__.annotations.compiler_flag,
    )
    exec(code, namespace)  # noqa: S102 - the integration's own source
    return namespace["_async_update_listener"]


class _Entry:
    def __init__(self, entry_id, options=None):
        self.entry_id = entry_id
        self.options = dict(options or {})
        self.update_listeners = [_update_listener()]


class _ConfigEntries:
    """The parts of HA's ConfigEntries the views use, with HA's listener rule."""

    def __init__(self, hass, entries):
        self.hass = hass
        self.entries = entries
        self.reloads: list[str] = []

    def async_entries(self, domain):
        return list(self.entries)

    def async_update_entry(self, entry, *, options):
        if options == entry.options:
            return False
        entry.options = dict(options)
        for listener in entry.update_listeners:
            asyncio.get_running_loop().create_task(listener(self.hass, entry))
        return True

    async def async_reload(self, entry_id):
        self.reloads.append(entry_id)
        await asyncio.sleep(0)


class _Hass:
    def __init__(self, entries=()):
        self.data: dict = {CONST.DOMAIN: {}}
        self.config_entries = _ConfigEntries(self, list(entries))

    async def async_add_executor_job(self, fn, *args):
        return fn(*args)

    def load(self, entry):
        self.data[CONST.DOMAIN][entry.entry_id] = {"refresh_state": {}}


class _Request(dict):
    def __init__(self, body=None, *, admin=True):
        super().__init__(hass_user=types.SimpleNamespace(is_admin=admin))
        self._body = body

    async def json(self):
        return self._body


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


class SettingsSaveTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.entry = _Entry("E1", {CONST.CONF_CARDATA_ENABLED: True})
        self.hass = _Hass([self.entry])
        self.hass.load(self.entry)
        self.view = api.CardataSettingsView(self.hass)

    async def test_a_changed_setting_reloads_the_entry_once(self):
        await self.view.post(_Request({"rate": 0.3}))
        await _settle()
        self.assertEqual(self.entry.options[CONST.CONF_CARDATA_RATE], 0.3)
        self.assertEqual(self.hass.config_entries.reloads, ["E1"])

    async def test_an_unchanged_save_leaves_the_next_options_change_its_reload(self):
        await self.view.post(_Request({"enabled": True}))
        await _settle()
        self.assertEqual(self.hass.config_entries.reloads, ["E1"])
        # The options flow changes something: the listener must still reload.
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, CONST.CONF_CARDATA_RATE: 0.2}
        )
        await _settle()
        self.assertEqual(self.hass.config_entries.reloads, ["E1", "E1"])


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main(verbosity=2)
