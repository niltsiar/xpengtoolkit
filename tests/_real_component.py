"""Load the real integration package against a small Home Assistant stand-in.

For behavior that crosses modules (a form, the import service, the credential
loop and the entry). Use it inside an ``ImportIsolation`` block.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import enum
import importlib
import json
import sys
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from _import_isolation import ImportIsolation

ROOT = Path(__file__).resolve().parent.parent
VIN = "L1NNSGHA1SB000001"
DEVICE_ID = "0123456789abcdef0123456789abcdef"


class _AutoMeta(type):
    """``SensorDeviceClass.BATTERY`` answers ``"battery"``."""

    def __getattr__(cls, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return name.lower()


def _auto(name):
    return _AutoMeta(name, (), {
        "__init__": lambda self, *args, **kwargs: None,
        "__class_getitem__": classmethod(lambda cls, item: cls),
    })


@dataclasses.dataclass(frozen=True, kw_only=True)
class _Description:
    key: str
    translation_key: str | None = None
    icon: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    native_unit_of_measurement: str | None = None
    options: list | None = None
    entity_category: str | None = None


class HomeAssistantError(Exception):
    def __init__(self, *args, **kwargs):
        super().__init__(*args)
        self.translation_key = kwargs.get("translation_key")


class Unauthorized(HomeAssistantError):
    pass


class AbortFlow(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class _Flow:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()

    def __init__(self):
        self.context = {}

    def async_show_form(self, **form):
        return {"type": "form", "errors": {}, **form}

    def async_create_entry(self, **entry):
        return {"type": "create_entry", **entry}

    def async_abort(self, *, reason):
        return {"type": "abort", "reason": reason}

    async def async_set_unique_id(self, unique_id):
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        if any(entry.data.get("vin") == self.unique_id
               for entry in self.hass.config_entries.entries.values()):
            raise AbortFlow("already_configured")


class _Coordinator:
    __class_getitem__ = classmethod(lambda cls, item: cls)

    def __init__(self, hass=None, *args, **kwargs):
        self.hass, self.data = hass, None

    def async_add_listener(self, *args):
        return lambda: None

    def async_set_updated_data(self, data):
        self.data = data

    def async_update_listeners(self):
        pass


class _CoordinatorEntity:
    __class_getitem__ = classmethod(lambda cls, item: cls)

    def __init__(self, coordinator, *args):
        self.coordinator = coordinator


class _Store:
    """Keeps its file in ``hass.stored``, so a second setup reads it back."""

    def __init__(self, hass, version, key, **kwargs):
        self.files, self.key = hass.stored, key

    async def async_load(self):
        return self.files.get(self.key)

    async def async_save(self, data):
        self.files[self.key] = data

    def async_delay_save(self, *args):
        pass


#: (domain, issue_id) of every Repairs card that is up.
ISSUES: set = set()


def _call_later(hass, delay, action):
    timer = (delay, action)
    hass.timers.append(timer)
    return lambda: timer in hass.timers and hass.timers.remove(timer)


def _track_interval(hass, action, interval, **kwargs):
    tick = (interval.total_seconds(), action)
    hass.intervals.append(tick)
    return lambda: tick in hass.intervals and hass.intervals.remove(tick)


class _Undefined:
    pass


class _Marker:
    def __init__(self, key, default=_Undefined, description=None):
        self.key, self.default, self.description = key, default, description or {}


class _Required(_Marker):
    pass


class _Schema:
    def __init__(self, fields, extra=None):
        self.schema, self.extra = fields, extra

    def __call__(self, data):
        """What a step receives: the submitted fields plus the schema defaults."""
        known = {marker.key for marker in self.schema}
        if self.extra != "remove_extra" and set(data) - known:
            raise ValueError(f"not a valid option: {sorted(set(data) - known)}")
        missing = {marker.key for marker in self.schema if isinstance(marker, _Required)
                   and marker.default is _Undefined} - set(data)
        if missing:
            raise ValueError(f"required key not provided: {sorted(missing)}")
        data = {key: value for key, value in data.items() if key in known}
        filled = {
            marker.key: marker.default() if callable(marker.default) else marker.default
            for marker in self.schema if marker.default is not _Undefined
        }
        return {**filled, **data}


_MODULES = {
    "homeassistant": {},
    "homeassistant.auth": {},
    "homeassistant.auth.permissions": {},
    "homeassistant.auth.permissions.const": {"POLICY_CONTROL": "control"},
    "homeassistant.components": {},
    "homeassistant.components.binary_sensor": {
        "BinarySensorEntityDescription": _Description},
    "homeassistant.components.button": {},
    "homeassistant.components.calendar": {},
    "homeassistant.components.climate": {"ClimateEntityFeature": enum.IntFlag(
        "ClimateEntityFeature",
        "TARGET_TEMPERATURE PRESET_MODE TURN_OFF TURN_ON")},
    "homeassistant.components.climate.const": {},
    "homeassistant.components.cover": {
        "CoverEntityFeature": enum.IntFlag("CoverEntityFeature", "OPEN CLOSE")},
    "homeassistant.components.device_tracker": {},
    "homeassistant.components.device_tracker.const": {},
    "homeassistant.components.http": {},
    "homeassistant.components.image": {},
    "homeassistant.components.lock": {},
    "homeassistant.components.number": {},
    "homeassistant.components.repairs": {"RepairsFlow": _Flow},
    "homeassistant.components.select": {},
    "homeassistant.components.sensor": {"SensorEntityDescription": _Description},
    "homeassistant.components.switch": {},
    "homeassistant.config_entries": {
        "ConfigFlow": _Flow, "OptionsFlow": _Flow, "SOURCE_REAUTH": "reauth"},
    "homeassistant.const": {"__version__": "0"},
    "homeassistant.core": {"callback": lambda function: function},
    "homeassistant.data_entry_flow": {"AbortFlow": AbortFlow},
    "homeassistant.exceptions": {
        "HomeAssistantError": HomeAssistantError,
        "ServiceValidationError": type("ServiceValidationError", (HomeAssistantError,), {}),
        "Unauthorized": Unauthorized,
        "UnknownUser": type("UnknownUser", (Unauthorized,), {}),
    },
    "homeassistant.helpers": {},
    "homeassistant.helpers.aiohttp_client": {},
    "homeassistant.helpers.config_validation": {},
    "homeassistant.helpers.device_registry": {},
    "homeassistant.helpers.dispatcher": {
        "async_dispatcher_send": lambda hass, signal, *args: hass.signals.append(signal),
        "async_dispatcher_connect": lambda *args: lambda: None,
    },
    "homeassistant.helpers.entity_platform": {},
    "homeassistant.helpers.entity_registry": {},
    "homeassistant.helpers.event": {
        "async_call_later": _call_later,
        "async_track_time_interval": _track_interval,
    },
    "homeassistant.helpers.issue_registry": {
        "async_create_issue": lambda hass, domain, issue_id, **kwargs: ISSUES.add(
            (domain, issue_id)),
        "async_delete_issue": lambda hass, domain, issue_id: ISSUES.discard(
            (domain, issue_id)),
    },
    "homeassistant.helpers.selector": {
        "SelectSelector": lambda config: config,
        "SelectSelectorConfig": lambda **config: types.SimpleNamespace(**config),
    },
    "homeassistant.helpers.storage": {"Store": _Store},
    "homeassistant.helpers.update_coordinator": {
        "DataUpdateCoordinator": _Coordinator, "CoordinatorEntity": _CoordinatorEntity},
    "homeassistant.util": {},
    "homeassistant.util.dt": {
        "now": lambda: datetime.now(timezone.utc),
        "utcnow": lambda: datetime.now(timezone.utc),
    },
    "voluptuous": {
        "Schema": _Schema, "Optional": _Marker, "Required": _Required,
        "REMOVE_EXTRA": "remove_extra",
        "Undefined": _Undefined, "All": lambda *args, **kwargs: args[0]},
}


def install():
    """Install the stand-ins and return the real ``custom_components.xpeng``."""
    for name in [name for name in sys.modules if name.startswith("custom_components")]:
        del sys.modules[name]
    for name, attributes in _MODULES.items():
        module = types.ModuleType(name)
        module.__path__ = []
        module.__dict__.update(attributes)

        def fallback(attribute, module=module):
            if attribute.startswith("__"):
                raise AttributeError(attribute)
            value = _auto(attribute)
            setattr(module, attribute, value)
            return value

        module.__getattr__ = fallback
        sys.modules[name] = module
        parent, _, child = name.rpartition(".")
        if parent:
            setattr(sys.modules[parent], child, module)
    sys.modules["voluptuous"].UNDEFINED = _Undefined
    package = types.ModuleType("custom_components")
    package.__path__ = [str(ROOT / "custom_components")]
    sys.modules["custom_components"] = package
    component = importlib.import_module("custom_components.xpeng")
    # No test may reach the network, not even through a path it forgot to stub.
    importlib.import_module("custom_components.xpeng.xpeng_api").send_request = (
        lambda *args, **kwargs: {"error": "URLError: no network in tests"})
    return component


class Entry:
    def __init__(self, data=None, options=None, entry_id="entry-1", domain="xpeng"):
        self.data, self.options = dict(data or {}), dict(options or {})
        self.entry_id, self.domain, self.title = entry_id, domain, "XPENG"

    def add_update_listener(self, listener):
        return lambda: None

    def async_on_unload(self, function):
        pass

    def async_start_reauth(self, hass):
        pass


class _Entries:
    def __init__(self, entries):
        self.entries = {entry.entry_id: entry for entry in entries}
        self.reloads = []
        self.flow = types.SimpleNamespace(async_progress=lambda: [])

    def async_get_entry(self, entry_id):
        return self.entries.get(entry_id)

    def async_entry_for_domain_unique_id(self, domain, unique_id):
        return next((entry for entry in self.async_entries(domain)
                     if entry.data.get("vin") == unique_id), None)

    def async_entries(self, domain=None):
        return [entry for entry in self.entries.values() if entry.domain == domain]

    def async_update_entry(self, entry, *, data=None, options=None, **kwargs):
        entry.data = entry.data if data is None else dict(data)
        entry.options = entry.options if options is None else dict(options)

    async def async_reload(self, entry_id):
        self.reloads.append(entry_id)

    async def async_forward_entry_setups(self, entry, platforms):
        pass

    async def async_unload_platforms(self, entry, platforms):
        return True


class _Services:
    def __init__(self):
        self.handlers = {}

    def has_service(self, domain, service):
        return service in self.handlers

    def async_register(self, domain, service, handler, **kwargs):
        self.handlers[service] = handler

    def async_remove(self, domain, service):
        self.handlers.pop(service, None)


class _Bus:
    def __init__(self):
        self.listeners = {}

    def async_listen(self, event_type, listener):
        self.listeners.setdefault(event_type, []).append(listener)
        return lambda: self.listeners[event_type].remove(listener)

    def async_fire(self, event_type, data=None, **kwargs):
        for listener in list(self.listeners.get(event_type, [])):
            listener(types.SimpleNamespace(data=data or {}))


class Hass:
    """Runs executor jobs in real threads, so lock and thread rules are exercised."""

    def __init__(self, *entries, users=()):
        self.loop = asyncio.get_running_loop()
        self.config_entries = _Entries(entries)
        self.services, self.bus = _Services(), _Bus()
        self.data, self.timers, self.signals, self.tasks = {}, [], [], []
        self.intervals, self.stored = [], {}
        self.is_running = True
        self.http = mock.MagicMock()
        self.states = types.SimpleNamespace(get=lambda entity_id: None)
        self.config = types.SimpleNamespace(
            path=lambda *parts: "/".join(parts), components=set())
        self.users = {user.id: user for user in users}
        self.auth = types.SimpleNamespace(async_get_user=self._get_user)

    async def _get_user(self, user_id):
        return self.users.get(user_id)

    async def async_add_executor_job(self, function, *args):
        return await self.loop.run_in_executor(None, function, *args)

    def async_create_task(self, coroutine, *args, **kwargs):
        self.tasks.append(self.loop.create_task(coroutine))
        return self.tasks[-1]


@contextlib.asynccontextmanager
async def running(package, hass, entry, client=None):
    """The entry after its real setup, with a stand-in MQTT client by default."""
    client = client or mock.MagicMock(settling=False, device_id=DEVICE_ID)
    with mock.patch.object(package, "XPengMQTTClient", return_value=client), \
            mock.patch(f"{package.__name__}.frontend.async_setup_card", mock.AsyncMock()), \
            mock.patch(f"{package.__name__}.entity_layout.prepare_compact_registry"), \
            mock.patch(f"{package.__name__}.capability_registry.sync_capability_entities"), \
            mock.patch(f"{package.__name__}.cardata_panel.async_sync_panel", mock.AsyncMock()):
        assert await package.async_setup_entry(hass, entry)
        await settle(hass)
        yield hass.data["xpeng"][entry.entry_id]


async def live(test, package, **options):
    """A running entry: the cloud takes the login, the car accepts every command."""
    api = importlib.import_module(f"{package.__name__}.xpeng_api")
    for name, answer in (("create_mqtt_account", account()), ("get_vehicles", {}),
                         ("get_authenticated_data", None)):
        test.enterContext(mock.patch.object(api, name, return_value=answer))
    car = entry(**{"command_mode": "full", "legacy_entities": True, **options})
    hass = Hass(car)
    data = await test.enterAsyncContext(running(package, hass, car))
    data["mqtt_client"].send_command_wait.side_effect = (
        lambda vin, service_type, content, msg_type=2: {
            "service_type": service_type, "msg_type": 1, "msg_content": {"code": 200}})
    return hass, data


async def platform_entities(package, hass, platform):
    """What the real setup of a platform adds, by unique id without ``xpeng_<vin>_``."""
    module = importlib.import_module(f"{package.__name__}.{platform}")
    (car,) = hass.config_entries.async_entries("xpeng")
    registry = types.SimpleNamespace(async_get_entity_id=lambda *args: None)
    added = []
    with mock.patch("homeassistant.helpers.entity_registry.async_get",
                    return_value=registry):
        await module.async_setup_entry(hass, car, added.extend)
    for entity in added:
        entity.hass, entity.entity_id = hass, "xpeng.entity"
        entity.unique_id = entity._attr_unique_id
    entities = {entity.unique_id.removeprefix(f"xpeng_{VIN}_"): entity for entity in added}
    assert len(entities) == len(added), "two entities share one unique id"
    return entities


async def call_service(hass, service, **data):
    await hass.services.handlers[service](types.SimpleNamespace(
        data=data, context=types.SimpleNamespace(user_id=None)))


def commands(data):
    """The (service type, content) of each confirmed command that the car got."""
    return [call.args[1:3] for call in data["mqtt_client"].send_command_wait.call_args_list]


async def settle(hass):
    """Let the started tasks and their executor jobs finish."""
    while any(not task.done() for task in hass.tasks):
        await asyncio.gather(*hass.tasks)
    await asyncio.sleep(0)


def timer(hass, name):
    """The callback of the pending timer or interval with this function name."""
    return next(action for _, action in hass.timers + hass.intervals
                if action.__name__ == name)


def form_fields(form):
    """The markers of a shown form, by field name."""
    return {marker.key: marker for marker in form["data_schema"].schema}


def submit(form, answers=None):
    """What Home Assistant hands to the step for this form and these answers."""
    return form["data_schema"](answers or {})


def sign_in(case):
    """Answer every XPENG and Google call of a sign-in while this test runs."""
    api = importlib.import_module("custom_components.xpeng.xpeng_api")
    google = importlib.import_module("custom_components.xpeng.google_login")
    login = tokens(access="new")
    for module, name, answer in (
        (api, "fetch_tenant", api.deserialize_tenant(tenant())),
        (api, "login_get_state", {"xid": "x"}),
        (api, "login_send_code", {}),
        (api, "login_validate_code", {"xid": "x"}),
        (api, "login_password", login),
        (api, "create_mqtt_account", account()),
        (google, "exchange_code", "id-token"),
        (google, "google_auth_login", login),
        (google, "decode_id_token_claims", {"email": "a@b.c"}),
    ):
        case.enterContext(mock.patch.object(module, name, return_value=answer))


def tenant(device_id=DEVICE_ID):
    """A tenant as the onboarding tool writes it (the key is synthetic)."""
    return {"teeId": "tee", "version": 2, "deviceId": device_id,
            "keys": {"1": "AAECAwQFBgcICQoLDA0ODw=="}}


def entry(tokens_=None, entry_id="entry-1", **options):
    """An entry that was set up by a token import."""
    return Entry(
        {"client_id": f"xmart:app:999:{DEVICE_ID}", "password": "stored", "vin": VIN,
         "auth_method": "import", "login_tokens": tokens_ or tokens(),
         "tenant_data": tenant()},
        {"configured_device_id": DEVICE_ID, **options}, entry_id)


def tokens(vin=VIN, uid="999", access="access-1", **extra):
    pair = {"accessToken": access, "refreshToken": f"refresh-of-{access}", "uid": uid}
    if vin:
        pair["vin"] = vin
    return {**pair, **extra}


def account(uid="999", password="minted", device_id=DEVICE_ID, expires_in=90):
    import time

    return {"clientId": f"xmart:app:{uid}:{device_id}", "password": password,
            "serverSsl": "broker.example:8885",
            "expireTime": int((time.time() + expires_in) * 1000)}


class CarCase(unittest.IsolatedAsyncioTestCase):
    """The real setup on the real MQTT client; ``self.sent`` is what the car gets."""

    @classmethod
    def setUpClass(cls):
        imports = ImportIsolation()
        cls.addClassCleanup(imports.restore)
        cls.xpeng = install()
        cls.api = importlib.import_module("custom_components.xpeng.xpeng_api")

    def setUp(self):
        self.sent, self.connects, self.later, now = [], 0, 0.0, time.time
        self.enterContext(mock.patch("time.time", lambda: now() + self.later))
        self.mint = self.enterContext(mock.patch.object(
            self.api, "create_mqtt_account", side_effect=lambda *args: account()))
        self.rest = self.enterContext(mock.patch.object(
            self.api, "get_authenticated_data", return_value=None))

    def new_client(self):
        module = importlib.import_module("custom_components.xpeng.mqtt_client")
        client = module.XPengMQTTClient(
            client_id=f"xmart:app:999:{DEVICE_ID}", password="stored",
            server="broker.example:8885", user_id="999")

        def publish(topic, payload, qos):
            self.sent.append(json.loads(payload))
            return types.SimpleNamespace(rc=0)

        def connect():
            self.connects += 1
            client._client = mock.Mock(publish=publish)
            client._client.subscribe.return_value = (0, 1)
            client._on_connect(client._client, None, {}, 0)

        client.connect = connect
        return client

    async def start(self, hass=None, entry_=None):
        """(hass, entry data, client) of an entry that is set up until the test ends."""
        entry_ = entry_ or entry()
        hass, client = hass or Hass(entry_), self.new_client()
        data = await self.enterAsyncContext(running(self.xpeng, hass, entry_, client))
        return hass, data, client

    async def push(self, client, **content):
        """One state frame of the car, on the topic and in the shape XPENG uses."""
        client._on_message(None, None, types.SimpleNamespace(
            topic=client.recv_topic, qos=1, retain=False, payload=json.dumps({
                "service_type": 19, "msg_type": 1, "target_id": VIN,
                "msg_content": {"code": 200, **content}}).encode()))
        await asyncio.sleep(0)

    async def watch(self, hass, minutes, before=lambda: None):
        """One watchdog tick a minute, on a clock that runs ahead."""
        for _ in range(minutes):
            self.later += 60
            before()
            await timer(hass, "_silence_watchdog_locked")(None)

    def requests(self):
        """The state requests so far: "wake" (a forced upload) or "query" (passive)."""
        return ["wake" if message["msg_content"] == {"cmd_type": 2} else "query"
                for message in self.sent if message["service_type"] == 19]
