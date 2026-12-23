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

    async def test_a_public_http_address_for_evconduit_is_refused(self):
        with self.assertRaises(api.web.HTTPBadRequest) as caught:
            await self.view.post(_Request({"evconduit_url": "http://backend.evconduit.com"}))
        self.assertIn("https://", caught.exception.reason)
        self.assertEqual(self.hass.config_entries.reloads, [])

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

    async def test_with_two_cars_a_save_changes_the_car_the_panel_shows(self):
        idle = _Entry("A", {CONST.CONF_CARDATA_ENABLED: False})
        recording = _Entry("B", {CONST.CONF_CARDATA_ENABLED: True})
        hass = _Hass([idle, recording])
        hass.load(idle)
        hass.load(recording)
        hass.data[CONST.DOMAIN]["B"][api.DATA_KEY] = types.SimpleNamespace(vin="B")
        self.assertEqual(api.recorder_for(hass).vin, "B")
        await api.CardataSettingsView(hass).post(_Request({"enabled": False}))
        await _settle()
        self.assertFalse(recording.options[CONST.CONF_CARDATA_ENABLED])
        self.assertEqual(idle.options, {CONST.CONF_CARDATA_ENABLED: False})
        self.assertEqual(hass.config_entries.reloads, ["B"])


class _Part:
    name = "file"
    filename = "export.zip"

    def __init__(self, chunks, error=None):
        self._chunks = list(chunks)
        self._error = error

    async def read_chunk(self, size):
        if self._chunks:
            return self._chunks.pop(0)
        if self._error is not None:
            raise self._error
        return b""


class _Upload(_Request):
    def __init__(self, part):
        super().__init__()
        self._parts = [part]

    async def multipart(self):
        upload = self

        class _Reader:
            async def next(self):
                return upload._parts.pop(0) if upload._parts else None

        return _Reader()


class UploadTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.submitted: list[str] = []
        importer = types.SimpleNamespace(
            directory=self.tmp.name, submit=self.submitted.append
        )
        self.hass = _Hass()
        self.hass.data[CONST.DOMAIN]["E1"] = {"cardata_import": importer}
        self.view = api.CardataImportView(self.hass)
        self.uploads = pathlib.Path(self.tmp.name) / ".uploads"

    def tearDown(self):
        self.tmp.cleanup()

    async def _post(self, part):
        from aiohttp import web

        with self.assertRaises(web.HTTPException) as caught:
            await self.view.post(_Upload(part))
        return caught.exception

    async def test_an_upload_over_the_limit_leaves_no_temp_file(self):
        from unittest import mock

        importer = sys.modules["custom_components.xpeng.cardata_importer"]
        with mock.patch.object(importer, "MAX_UPLOAD_BYTES", 10):
            error = await self._post(_Part([b"PK" * 4, b"PK" * 4]))
        self.assertEqual(error.status, 413)
        self.assertEqual(list(self.uploads.iterdir()), [])

    async def test_a_dropped_upload_leaves_no_temp_file(self):
        error = await self._post(_Part([b"PK" * 4], ConnectionResetError("peer gone")))
        self.assertEqual(error.status, 400)
        self.assertEqual(list(self.uploads.iterdir()), [])
        self.assertEqual(self.submitted, [])

    async def test_a_cancelled_upload_leaves_no_temp_file(self):
        # aiohttp cancels the handler when the client goes away mid-upload.
        part = _Part([b"PK" * 4], asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await self.view.post(_Upload(part))
        self.assertEqual(list(self.uploads.iterdir()), [])
        self.assertEqual(self.submitted, [])

    async def test_a_complete_upload_is_queued(self):
        response = await self.view.post(_Upload(_Part([b"PK" * 4])))
        self.assertEqual(response.status, 202)
        self.assertEqual(self.submitted, [f"{self.tmp.name}/export.zip"])
        self.assertEqual(list(self.uploads.iterdir()), [])


class PanelTest(unittest.IsolatedAsyncioTestCase):
    """The sidebar entry follows every loaded car, not the one set up last."""

    def setUp(self):
        PANELS.clear()
        REMOVED.clear()

    def _hass(self, *recording: bool):
        entries = [
            _Entry(f"E{index}", {CONST.CONF_CARDATA_ENABLED: on})
            for index, on in enumerate(recording)
        ]
        hass = _Hass(entries)

        async def _static_paths(paths):
            return None

        hass.http = types.SimpleNamespace(async_register_static_paths=_static_paths)
        return hass, entries

    def _shown(self, hass) -> bool:
        return bool((hass.data.get(panel._DATA_KEY) or {}).get("panel_registered"))

    async def test_a_car_without_recording_keeps_the_other_cars_panel(self):
        hass, (recording, idle) = self._hass(True, False)
        hass.load(recording)
        await panel.async_sync_panel(hass)
        hass.load(idle)
        await panel.async_sync_panel(hass)
        self.assertEqual(len(PANELS), 1)
        self.assertEqual(REMOVED, [])
        self.assertTrue(self._shown(hass))

    async def test_the_panel_stays_while_another_loaded_car_records(self):
        hass, (first, second) = self._hass(True, True)
        hass.load(first)
        hass.load(second)
        await panel.async_sync_panel(hass)
        hass.data[CONST.DOMAIN].pop(first.entry_id)
        await panel.async_sync_panel(hass)
        self.assertEqual(REMOVED, [])
        self.assertTrue(self._shown(hass))

    async def test_the_panel_goes_with_the_last_loaded_car_that_records(self):
        hass, (recording, idle) = self._hass(True, False)
        hass.load(recording)
        hass.load(idle)
        await panel.async_sync_panel(hass)
        hass.data[CONST.DOMAIN].pop(recording.entry_id)
        await panel.async_sync_panel(hass)
        self.assertEqual(REMOVED, [panel.PANEL_URL])
        self.assertFalse(self._shown(hass))

    async def test_the_panel_comes_back_when_the_recording_car_reloads(self):
        hass, (recording,) = self._hass(True)
        hass.load(recording)
        await panel.async_sync_panel(hass)
        hass.data[CONST.DOMAIN].pop(recording.entry_id)
        await panel.async_sync_panel(hass)
        hass.load(recording)
        await panel.async_sync_panel(hass)
        self.assertEqual(len(PANELS), 2)
        self.assertEqual(REMOVED, [panel.PANEL_URL])
        self.assertTrue(self._shown(hass))

    async def test_the_panel_is_for_administrators_only(self):
        hass, (recording,) = self._hass(True)
        hass.load(recording)
        await panel.async_sync_panel(hass)
        self.assertIs(PANELS[0]["require_admin"], True)


class AdminOnlyTest(unittest.IsolatedAsyncioTestCase):
    """Trips, charge locations and the VIN are location history."""

    async def test_every_view_refuses_anyone_but_an_administrator(self):
        from aiohttp import web

        anonymous = _Request({})
        del anonymous["hass_user"]
        view_methods = [
            (view_class, method)
            for view_class in api.VIEWS
            for method in ("get", "post")
            if hasattr(view_class, method)
        ]
        self.assertGreaterEqual(len(view_methods), len(api.VIEWS))
        for view_class, method in view_methods:
            handler = getattr(view_class(_Hass()), method)
            for request in (_Request({}, admin=False), anonymous):
                with self.subTest(view=view_class.__name__, method=method):
                    with self.assertRaises(web.HTTPForbidden):
                        await handler(request)


importlib.import_module("custom_components.xpeng.cardata_importer")

_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main(verbosity=2)
