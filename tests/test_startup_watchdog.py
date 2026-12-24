"""Exercise identity I/O threading and watchdog diagnostics without HA or a car."""
from __future__ import annotations

import ast
import asyncio
import importlib
import importlib.util
import json
import logging
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _component
import _real_component as rc

SOURCE = (_component.component_dir() / "__init__.py").read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def functions(*names):
    """Execute the real function bodies without importing HA's package setup."""
    nodes = [node for node in ast.walk(TREE)
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
             and node.name in names]
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[
        ast.alias(name="annotations")], level=0), *nodes], type_ignores=[])
    namespace = {"__package__": "custom_components.xpeng", "_LOGGER": logging.getLogger("xpeng.test")}
    exec(compile(ast.fix_missing_locations(module), "<xpeng_init>", "exec"), namespace)
    return namespace


class IdentityIOTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop_thread = threading.get_ident()
        self.reads = []
        self.writes = []
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tenant = Path(self.tmp.name) / "tenant.json"
        self.tokens = Path(self.tmp.name) / "tokens.json"
        self.api = ModuleType("custom_components.xpeng.xpeng_api")

        def read(path):
            self.assertNotEqual(threading.get_ident(), self.loop_thread)
            self.reads.append(Path(path).name)
            return json.loads(Path(path).read_text(encoding="utf-8"))

        self.api.load_tenant_cache = read
        self.api.load_login_tokens = read
        self.api.deserialize_tenant = lambda data: dict(data)
        self.api.mint_device_id = lambda: "minted-device"
        self.api.DEVICE_ID_MAX_LENGTH = 32
        self.patcher = patch.dict(sys.modules, {self.api.__name__: self.api})
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.ns = functions("_available_tenants", "_tenant_device_id", "_tokens_device_id",
                            "_async_resolve_configured_device_id", "_warn_on_device_id_mismatch")
        self.ns.update(CONF_TENANT_DATA="tenant_data", CONF_TOKEN_FILE="token_file",
                       CONF_CONFIGURED_DEVICE_ID="configured_device_id")

        async def executor(fn, *args):
            return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

        def update(entry, **kwargs):
            self.assertEqual(threading.get_ident(), self.loop_thread)
            self.writes.append(kwargs)
            entry.options = kwargs["options"]

        self.hass = SimpleNamespace(async_add_executor_job=executor,
                                    config_entries=SimpleNamespace(async_update_entry=update))
        self.entry = SimpleNamespace(entry_id="test", data={}, options={"unchanged": True})

    async def resolve(self, configured=""):
        return await self.ns["_async_resolve_configured_device_id"](
            self.hass, self.entry, str(self.tenant), configured)

    async def test_tenant_read_is_off_loop_and_entry_write_is_on_loop(self):
        self.tenant.write_text(json.dumps({"deviceId": "tenant-device"}), encoding="utf-8")
        self.assertEqual(await self.resolve(), "tenant-device")
        self.assertEqual(self.reads, ["tenant.json"])
        self.assertEqual(self.entry.options, {"unchanged": True, "configured_device_id": "tenant-device"})
        self.assertEqual(len(self.writes), 1)

    async def test_existing_option_wins_and_mismatch_is_still_reported(self):
        self.tenant.write_text(json.dumps({"deviceId": "other-device"}), encoding="utf-8")
        with self.assertLogs("xpeng.test", level="WARNING") as logs:
            self.assertEqual(await self.resolve("configured-device"), "configured-device")
        self.assertIn("Device id mismatch", " ".join(logs.output))
        self.assertEqual(self.writes, [])

    async def test_entry_tenant_keeps_priority_over_file_and_tokens(self):
        self.entry.data["tenant_data"] = {"deviceId": "entry-device"}
        self.tenant.write_text(json.dumps({"deviceId": "file-device"}), encoding="utf-8")
        self.entry.options["token_file"] = str(self.tokens)
        with self.assertLogs("xpeng.test", level="WARNING"):
            self.assertEqual(await self.resolve(), "entry-device")
        self.assertEqual(self.reads, ["tenant.json"])

    async def test_token_fallback_also_reads_off_loop(self):
        self.tokens.write_text(json.dumps({"mqttAccount": {"clientId": "xmart:app:123:" + "a" * 32}}), encoding="utf-8")
        self.entry.options["token_file"] = str(self.tokens)
        self.assertEqual(await self.resolve(), "a" * 32)
        self.assertEqual(self.reads, ["tenant.json", "tokens.json"])

    async def test_missing_or_broken_files_allow_first_run_to_mint(self):
        self.entry.options["token_file"] = str(self.tokens)
        for contents in (None, "broken json"):
            if contents is not None:
                self.tenant.write_text(contents, encoding="utf-8")
                self.tokens.write_text(contents, encoding="utf-8")
            self.assertEqual(await self.resolve(), "minted-device")


class TheRealEntry(rc.CarCase):
    async def test_setup_keeps_the_resolved_identity_in_the_options(self):
        entry = rc.entry()
        del entry.options["configured_device_id"]
        await self.start(entry_=entry)
        self.assertEqual(entry.options["configured_device_id"], rc.DEVICE_ID)

    async def test_only_a_start_of_home_assistant_wakes_the_car_within_the_cap(self):
        entry = rc.entry()
        hass = rc.Hass(entry)
        starts = []
        for running, allow_wake in (
            (True, True), (False, False), (False, True), (False, True), (False, True),
        ):
            hass.is_running, entry.options["allow_wake"] = running, allow_wake
            self.sent.clear()
            _, data, _ = await self.start(hass, entry)
            starts.append((self.requests(), data["coordinator"].poll_status["parked_wakes_today"]))
        self.assertEqual(starts, [
            (["query"], 0), (["query"], 0), (["wake"], 1), (["wake"], 2), (["query"], 2)])

    async def test_the_button_the_switch_and_the_lock_count_as_user(self):
        hass, data, client = await self.start(entry_=rc.entry(command_mode="full"))
        button, lock, switch = (importlib.import_module(f"custom_components.xpeng.{name}")
                                for name in ("button", "lock", "switch"))
        buttons = []
        await button.async_setup_entry(hass, data["entry"], buttons.extend)
        coordinator = data["coordinator"]
        for count, (entity, action) in enumerate((
            (next(b for b in buttons if b._attr_unique_id.endswith("_wake_vehicle")), "async_press"),
            (switch.XPengSentinelSwitch(coordinator, client), "async_turn_on"),
            (lock.XPengLock(coordinator, client), "async_lock"),
        ), 1):
            with self.subTest(type(entity).__name__), \
                    patch("asyncio.sleep", AsyncMock()):
                entity.hass, entity.entity_id = hass, "xpeng.entity"
                entity.async_write_ha_state = lambda: None
                await getattr(entity, action)()
                self.assertEqual(self.requests().count("wake"), count)
                self.assertEqual(coordinator.poll_status["force_uploads_today"], count)
                self.assertEqual(coordinator.poll_status["last_force_upload_reason"], "user")


ARM_FUNCTIONS = ("_motion_arm", "_force_upload", "_counts_today",
                 "_publish_force_upload_counts", "_save_watchdog_state", "_log_refusal",
                 "_rebuild_session", "_reconnect_and_query")
POLICY_NAMES = (
    "ESCALATE_AFTER_SECONDS", "ESCALATE_BACKOFF_SECONDS", "MOTION_ESCALATE_AFTER_SECONDS",
    "MOTION_ESCALATE_BACKOFF_SECONDS", "MOTION_EVIDENCE_MAX_AGE_SECONDS",
    "PARKED_WAKE_REASONS", "CAPPED_REASONS", "REFUSAL_LOG_INTERVAL_SECONDS",
    "should_escalate", "motion_refusal", "daily_cap_allows",
    "should_escalate_cloud_stall",
)


def watchdog_policy():
    spec = importlib.util.spec_from_file_location("watchdog_test_policy", _component.module_path("watchdog_policy.py"))
    policy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(policy)
    return policy


def polling_sensors():
    """sensor.py with the real poll_status and import-only HA stubs, loaded in isolation."""
    def module(name, **attrs):
        mod = ModuleType(name)
        mod.__dict__.update(attrs)
        sys.modules[name] = mod
        return mod

    def load(name, filename):
        spec = importlib.util.spec_from_file_location(name, _component.module_path(filename))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod

    class Auto:
        def __getattr__(self, name):
            return name

    class Entity:
        def __init__(self, coordinator):
            self.coordinator = coordinator
            self._vin = "TESTVIN"

    pkg = "custom_components.xpeng"
    with patch.dict(sys.modules):
        module("homeassistant")
        module("homeassistant.components")
        module("homeassistant.components.sensor", SensorDeviceClass=Auto(),
               SensorEntity=object, SensorStateClass=Auto())
        module("homeassistant.config_entries", ConfigEntry=object)
        module("homeassistant.const", EntityCategory=Auto(), UnitOfTemperature=Auto(),
               UnitOfTime=Auto())
        module("homeassistant.core", HomeAssistant=object, callback=lambda fn: fn)
        module("homeassistant.helpers")
        module("homeassistant.helpers.entity_registry")
        module("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
        module("homeassistant.helpers.event", async_track_time_change=object,
               async_track_time_interval=object)
        module("custom_components")
        module(pkg, __path__=[str(_component.component_dir())])
        module(f"{pkg}.const", DOMAIN="xpeng", SENSOR_DESCRIPTIONS=(),
               G6_REVERSE_SHIFT_CODE=3, VEHICLE_MODES={}, XPengSensorEntityDescription=object)
        module(f"{pkg}.coordinator", XPengDataCoordinator=object)
        module(f"{pkg}.entity", XPengEntity=Entity)
        load(f"{pkg}.poll_status", "poll_status.py")
        return load(f"{pkg}.sensor", "sensor.py")


def local_day(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()


class WatchdogHarness(unittest.IsolatedAsyncioTestCase):
    NOW = 100_000.0

    def build(self, *, parked=True, charging=False, connected=True, stale=350,
              motion_age=None, can_wake=True, park_during_save=False,
              energy_age=None, hint=False, last_reconnect_age=None, counts=None,
              motion_evidence=False, state_silence=350, last_escalation_age=None,
              widget_behind_age=None, cloud_stall_reconnect_age=None, extra=()):
        """The real tick and arm closures, with a car and a clock around them.

        ``extra`` names more closures to run in the same namespace.
        """
        clock = {"now": self.NOW}
        calls = []
        ns = functions("_silence_watchdog", *ARM_FUNCTIONS, *extra)
        policy = watchdog_policy()
        async def executor(fn, *args):
            return fn(*args)
        async def save(data):
            calls.append(("save", data))
            await asyncio.sleep(0)
            if park_during_save:
                ns["coordinator"].last_motion_at = 0.0
        poll = {}
        self.poll = poll
        evidence_at = self.NOW - motion_age if motion_age is not None else 0.0
        coordinator = SimpleNamespace(vehicle_parked=parked, is_charging=charging,
            last_motion_at=evidence_at, last_motion_arm_at=0.0,
            external_charging_hint=hint,
            energy_data_age_seconds=lambda: stale if energy_age is None else energy_age,
            motion_evidence_recent=lambda seconds=900: motion_evidence or (
                bool(newest := max(coordinator.last_motion_at,
                                   coordinator.last_odometer_advance_at))
                and clock["now"] - newest < seconds),
            last_odometer_advance_at=0.0,
            last_widget_behind_at=(
                0.0 if widget_behind_age is None else self.NOW - widget_behind_age
            ),
            command_policy=SimpleNamespace(can_wake=lambda: can_wake),
            set_poll_status=lambda **kwargs: poll.update(kwargs))
        ns.update(
            time=SimpleNamespace(time=lambda: clock["now"]), vin="TESTVIN", entry=object(),
            refresh_state={},
            watchdog_state={
                "tick_count": 0,
                "last_reconnect": (
                    0.0 if last_reconnect_age is None
                    else self.NOW - last_reconnect_age
                ),
                "last_escalation": (
                    0.0 if last_escalation_age is None
                    else self.NOW - last_escalation_age
                ),
                "escalations": 0,
                "day": local_day(self.NOW), "counts": dict(counts or {}), "refused_at": {},
                "cloud_stall_reconnect_at": (
                    0.0 if cloud_stall_reconnect_age is None
                    else self.NOW - cloud_stall_reconnect_age
                ),
            },
            dt_util=SimpleNamespace(now=lambda: datetime.fromtimestamp(clock["now"], timezone.utc)),
            SILENCE_THRESHOLD=300, RECONNECT_BACKOFF=600, PARKED_RECONNECT_BACKOFF=1800,
            **{name: getattr(policy, name) for name in POLICY_NAMES},
            poll_status=SimpleNamespace(is_escalated=lambda *args, **kwargs: False),
            coordinator=coordinator,
            mqtt_client=SimpleNamespace(connected=connected,
                last_state_msg_ts=self.NOW - state_silence,
                last_msg_ts=self.NOW - state_silence,
                last_meaningful_state_ts=self.NOW - stale,
                reconnect=lambda *args: calls.append(("reconnect",)) or True,
                send_query=lambda *args: calls.append(("query",)),
                send_command=lambda *args: calls.append(("command", *args)) or True),
            hass=SimpleNamespace(async_add_executor_job=executor), watchdog_store=SimpleNamespace(async_save=save),
            _refresh_creds_sync=lambda *args: None,
        )
        return ns, calls, clock

    async def tick(self, *, expect_logs=True, **kwargs):
        ns, calls, _ = self.build(**kwargs)
        if not expect_logs:
            # A quiet steady-state tick logs nothing at INFO, and assertLogs
            # treats that as a failure - not what a test about a silent state is
            # asserting.
            await ns["_silence_watchdog"](None)
            return [], calls
        with self.assertLogs("xpeng.test", level="INFO") as logs:
            await ns["_silence_watchdog"](None)
        self.assertFalse(any(r.levelno >= logging.ERROR for r in logs.records))
        return logs.records, calls


class WatchdogDiagnosticTests(WatchdogHarness):
    async def test_known_parked_reconnect_is_info_and_still_queries(self):
        logs, calls = await self.tick()
        recovery = [r for r in logs if "reconnecting" in r.getMessage()]
        self.assertEqual([r.levelno for r in recovery], [logging.INFO])
        self.assertIn(("reconnect",), calls)
        self.assertIn(("query",), calls)
        self.assertNotIn("cloud-side", " ".join(r.getMessage() for r in logs))

    async def test_a_wedged_cloud_reconnects_before_spending_a_wake(self):
        """Issue #34's follow-up: the cheap recovery comes first.

        The reporter's 21-hour stall showed the pattern: a reconnect at
        13:30:52 got a 283 B stub, and a force-upload a minute later got the full
        state. Both are needed - but the reconnect costs the car nothing, so the
        first cloud-stall opportunity of a stall goes on re-routing the session
        and the wake is held back for the next tick.
        """
        _logs, calls = await self.tick(
            stale=1900,
            state_silence=60,
            last_escalation_age=3600,
            widget_behind_age=60,
        )
        kinds = [call[0] for call in calls]
        self.assertIn("reconnect", kinds)
        self.assertNotIn("command", kinds, "the wake must wait for the reconnect")

    async def test_the_wake_follows_a_reconnect_that_did_not_help(self):
        """One reconnect per stall; after that the wake is allowed again."""
        _logs, calls = await self.tick(
            stale=1900,
            state_silence=60,
            last_escalation_age=3600,
            widget_behind_age=60,
            cloud_stall_reconnect_age=60,
        )
        kinds = [call[0] for call in calls]
        self.assertIn("command", kinds)

    async def test_a_stall_that_recovers_gets_its_reconnect_back(self):
        """Data flowing again clears the marker, so the next stall is cheap too."""
        _logs, calls = await self.tick(
            stale=60,
            state_silence=60,
            last_escalation_age=3600,
            widget_behind_age=60,
            cloud_stall_reconnect_age=60,
            expect_logs=False,
        )
        kinds = [call[0] for call in calls]
        self.assertNotIn("command", kinds)
        self.assertNotIn("reconnect", kinds)

    async def test_a_moving_car_reconnects_on_the_active_backoff(self):
        """Issue #35's remaining half: the reconnect is what unsticks a wedge.

        A car being driven with a frozen `instant.drive` block reads "parked", so
        the reconnect waited out PARKED_RECONNECT_BACKOFF (30 min) while the
        force-uploads could not punch through. Motion evidence is the same signal
        the cadence already trusts, so it decides the backoff too.
        """
        _logs, calls = await self.tick(
            parked=True, motion_evidence=True, last_reconnect_age=1200
        )
        self.assertIn(("reconnect",), calls)

    async def test_a_parked_car_keeps_the_long_backoff(self):
        """No motion evidence, no shortcut: 20 minutes is still inside 30."""
        _logs, calls = await self.tick(
            parked=True, motion_evidence=False, last_reconnect_age=1200
        )
        self.assertNotIn(("reconnect",), calls)

    async def test_active_unknown_and_disconnected_connections_still_warn(self):
        for kwargs in ({"parked": False}, {"parked": None}, {"charging": True}, {"connected": False}):
            logs, _ = await self.tick(**kwargs)
            self.assertTrue(any(r.levelno == logging.WARNING for r in logs), kwargs)

    async def test_recent_motion_diagnostic_acknowledges_uncertainty(self):
        logs, calls = await self.tick(stale=1860, motion_age=300)
        text = " ".join(r.getMessage() for r in logs)
        self.assertIn("motion evidence 5min old", text)
        self.assertIn("current motion is unconfirmed", text)
        self.assertNotIn("cannot wake", text)
        self.assertEqual(sum(c[0] == "command" for c in calls), 1)

    async def test_disabled_waking_logs_only_the_passive_action(self):
        logs, calls = await self.tick(stale=1860, motion_age=300, can_wake=False)
        text = " ".join(r.getMessage() for r in logs)
        self.assertNotIn("sending ONE force-upload", text)
        self.assertIn("waking is disabled", text)
        self.assertFalse(any(c[0] == "command" for c in calls))
        self.assertTrue(any(c[0] == "query" for c in calls))

    async def test_motion_age_describes_the_evidence_that_triggered_the_decision(self):
        logs, _ = await self.tick(stale=1860, motion_age=300, park_during_save=True)
        self.assertIn("motion evidence 5min old", " ".join(r.getMessage() for r in logs))

    async def test_widget_evidence_arms_without_waiting_for_a_tick(self):
        ns, calls, _ = self.build(stale=200, motion_age=30)
        with self.assertLogs("xpeng.test", level="INFO"):
            self.assertTrue(await ns["_motion_arm"]("widget"))
        self.assertEqual(sum(c[0] == "command" for c in calls), 1)
        self.assertEqual(ns["coordinator"].last_motion_arm_at, self.NOW)

    async def test_the_tick_and_the_widget_cannot_both_arm(self):
        ns, calls, _ = self.build(stale=200, motion_age=30)
        with self.assertLogs("xpeng.test", level="INFO"):
            await asyncio.gather(ns["_motion_arm"]("watchdog"), ns["_motion_arm"]("widget"))
        self.assertEqual(sum(c[0] == "command" for c in calls), 1)

    async def test_an_arm_is_not_spent_while_the_client_is_disconnected(self):
        ns, calls, _ = self.build(stale=200, motion_age=30, connected=False)
        self.assertFalse(await ns["_motion_arm"]("widget"))
        self.assertEqual(ns["watchdog_state"]["last_escalation"], 0.0)
        self.assertEqual(calls, [])

    async def test_fresh_evidence_shortens_the_disconnected_backoff(self):
        """Parked backs off 30 minutes; a car with fresh evidence is being driven."""
        _, parked_calls = await self.tick(connected=False, last_reconnect_age=700)
        self.assertNotIn(("reconnect",), parked_calls)
        _, driving_calls = await self.tick(connected=False, last_reconnect_age=700, motion_age=60)
        self.assertIn(("reconnect",), driving_calls)

    async def test_a_charging_hint_does_not_refuse_a_motion_arm(self):
        logs, calls = await self.tick(stale=200, motion_age=30, hint=True)
        self.assertEqual(sum(c[0] == "command" for c in calls), 1)
        self.assertNotIn("cause=hint", " ".join(r.getMessage() for r in logs if r.levelno == logging.WARNING))

    async def test_stale_is_charging_does_not_veto_a_rise(self):
        _, calls = await self.tick(stale=200, motion_age=30, charging=True, hint=False)
        self.assertTrue(any(c[0] == "command" for c in calls))

    async def test_disabled_wake_logs_the_refused_motion_arm(self):
        ns, calls, clock = self.build(stale=200, motion_age=30, can_wake=False)
        with self.assertLogs("xpeng.test", level="DEBUG") as logs:
            await ns["_motion_arm"]("widget")
            clock["now"] += 300
            ns["coordinator"].last_motion_at = clock["now"] - 30
            await ns["_motion_arm"]("watchdog")
        warnings = [r for r in logs.records if r.levelno == logging.WARNING]
        self.assertEqual(len(warnings), 1, "one WARNING for the whole episode")
        self.assertIn("cause=can_wake", warnings[0].getMessage())
        self.assertFalse(any(c[0] == "command" for c in calls))
        self.assertEqual(sum(c[0] == "query" for c in calls), 2)
        with self.assertLogs("xpeng.test", level="WARNING"):
            clock["now"] += 11 * 60
            ns["coordinator"].last_motion_at = clock["now"] - 30
            await ns["_motion_arm"]("widget")


class TheForceUploadsAreCountedAndCapped(WatchdogHarness):
    """Every force-upload goes through one sender; the parked class and motion are capped."""

    async def test_each_force_upload_is_counted_with_its_reason(self):
        ns, calls, _ = self.build()
        with self.assertLogs("xpeng.test", level="INFO") as logs:
            for reason in ("cold_start", "motion", "active", "active", "user"):
                self.assertTrue(await ns["_force_upload"](reason))
        self.assertEqual(ns["watchdog_state"]["counts"], {"cold_start": 1, "motion": 1, "active": 2, "user": 1})
        self.assertEqual(
            {k: self.poll[k] for k in ("force_uploads_today", "parked_wakes_today", "motion_arms_today", "last_force_upload_reason")},
            {"force_uploads_today": 5, "parked_wakes_today": 1, "motion_arms_today": 1, "last_force_upload_reason": "user"},
        )
        self.assertIn("Force upload: reason=motion sent=True today=2", [r.getMessage() for r in logs.records])
        saves = [c[1] for c in calls if c[0] == "save"]
        self.assertEqual(len(saves), 2, "only the capped reasons are written to the store")
        self.assertEqual(sorted(saves[-1]), ["counts", "day", "last_escalation"])

    async def test_every_reason_with_a_daily_cap_is_saved(self):
        for reason in ("stall", "motion", "parked_lock", "charge_evidence"):
            with self.subTest(reason=reason):
                ns, calls, _clock = self.build()
                await ns["_force_upload"](reason)
                saved = [data for kind, data in
                         (call for call in calls if call[0] == "save")]
                self.assertEqual([data["counts"] for data in saved], [{reason: 1}])

    async def test_a_publish_that_did_not_go_out_is_not_counted(self):
        ns, calls, _ = self.build()
        ns["mqtt_client"].send_command = lambda *args: False
        with self.assertLogs("xpeng.test", level="INFO") as logs:
            self.assertFalse(await ns["_force_upload"]("stall"))
        self.assertEqual(ns["watchdog_state"]["counts"], {})
        self.assertIn("Force upload: reason=stall sent=False today=0", [r.getMessage() for r in logs.records])

    async def test_the_counts_start_over_at_local_midnight(self):
        ns, _, clock = self.build(counts={"stall": 2})
        ns["dt_util"] = SimpleNamespace(
            now=lambda: datetime.fromtimestamp(clock["now"], timezone(timedelta(hours=11)))
        )
        ns["watchdog_state"]["day"] = ns["dt_util"].now().date().isoformat()
        self.assertEqual(ns["_counts_today"](), {"stall": 2})
        clock["now"] += 3600 * 24
        self.assertEqual(ns["_counts_today"](), {})
        self.assertEqual(ns["watchdog_state"]["day"], ns["dt_util"].now().date().isoformat())

    async def test_a_stall_past_the_parked_cap_is_refused_and_names_the_cause(self):
        logs, calls = await self.tick(stale=1860, counts={"cold_start": 1, "stall": 1})
        self.assertFalse(any(c[0] == "command" for c in calls))
        causes = [r.getMessage() for r in logs if r.levelno == logging.WARNING]
        self.assertTrue(any("reason=stall cause=cap" in m for m in causes), causes)

    async def test_a_motion_arm_past_the_daily_cap_is_refused_and_names_the_cause(self):
        logs, calls = await self.tick(stale=200, motion_age=30, counts={"motion": 24})
        self.assertFalse(any(c[0] == "command" for c in calls))
        causes = [r.getMessage() for r in logs if r.levelno == logging.WARNING]
        self.assertTrue(any("reason=motion cause=cap" in m for m in causes), causes)

    async def test_motion_arms_do_not_spend_the_parked_cap(self):
        ns, _, _ = self.build(stale=200, motion_age=30, counts={"motion": 23})
        with self.assertLogs("xpeng.test", level="INFO"):
            self.assertTrue(await ns["_motion_arm"]("widget"))
        self.assertEqual(ns["watchdog_state"]["counts"], {"motion": 24})
        self.assertTrue(ns["daily_cap_allows"]("stall", ns["watchdog_state"]["counts"]))

    async def test_a_backoff_refusal_names_the_cause_once(self):
        ns, _, clock = self.build(stale=200, motion_age=30)
        ns["watchdog_state"]["last_escalation"] = self.NOW - 100
        with self.assertLogs("xpeng.test", level="DEBUG") as logs:
            self.assertFalse(await ns["_motion_arm"]("widget"))
            clock["now"] += 30
            ns["coordinator"].last_motion_at = clock["now"] - 10
            self.assertFalse(await ns["_motion_arm"]("widget"))
        warnings = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        self.assertEqual(len(warnings), 1)
        self.assertIn("cause=backoff", warnings[0])

    async def cloud_stall_minutes(self, hours, **kwargs):
        """Arm once a minute while the widget poll finds the widget behind every 5 min.

        Returns the harness and the minutes at which a force-upload went out.
        """
        ns, calls, clock = self.build(stale=31 * 60, **kwargs)
        sent = []
        with self.assertLogs("xpeng.test", level="DEBUG") as logs:
            for minute in range(hours * 60):
                if minute % 5 == 0:
                    ns["coordinator"].last_widget_behind_at = clock["now"]
                before = len(calls)
                await ns["_motion_arm"]("watchdog")
                if any(c[0] == "command" for c in calls[before:]):
                    sent.append(minute)
                clock["now"] += 60
        self.logs = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
        return ns, sent

    async def test_a_parked_car_with_a_behind_widget_gets_only_the_parked_wakes(self):
        ns, sent = await self.cloud_stall_minutes(6)
        self.assertEqual(len(sent), watchdog_policy().PARKED_WAKES_PER_DAY)
        self.assertEqual(ns["watchdog_state"]["counts"], {"stall": 1, "cloud_stall": 1})
        self.assertEqual(self.poll["parked_wakes_today"], 2)
        self.assertEqual(self.poll["cloud_stall_uploads_today"], 1)
        self.assertTrue(any("reason=cloud_stall cause=cap" in m for m in self.logs), self.logs)

    async def test_a_charging_car_recovers_from_a_cloud_stall_after_the_parked_wakes(self):
        for awake in ({"charging": True}, {"hint": True}):
            with self.subTest(**awake):
                ns, sent = await self.cloud_stall_minutes(
                    6, counts={"cold_start": 1, "stall": 1}, **awake
                )
                self.assertEqual(sent, [1, 31, 61, 91])
                self.assertEqual(
                    ns["watchdog_state"]["counts"],
                    {"cold_start": 1, "stall": 1, "cloud_stall": 4},
                )
                self.assertEqual(self.poll["cloud_stall_uploads_today"], 4)

    async def test_a_cloud_stall_is_not_spent_while_disconnected(self):
        ns, calls, _ = self.build(stale=31 * 60, connected=False)
        ns["watchdog_state"]["last_escalation"] = self.NOW - 3600
        ns["coordinator"].last_widget_behind_at = self.NOW - 60
        self.assertFalse(await ns["_motion_arm"]("watchdog"))
        self.assertEqual(ns["watchdog_state"]["last_escalation"], self.NOW - 3600)
        self.assertEqual(calls, [])

        ns["mqtt_client"].connected = True
        with self.assertLogs("xpeng.test", level="INFO"):
            # Once connected, the first chance spends the stall's one
            # reconnect, the next one the wake.
            self.assertFalse(await ns["_motion_arm"]("watchdog"))
            self.assertTrue(await ns["_motion_arm"]("watchdog"))
        self.assertEqual(
            [c[0] for c in calls if c[0] in ("reconnect", "command")],
            ["reconnect", "command"],
        )
        self.assertEqual(ns["watchdog_state"]["last_escalation"], self.NOW)
        self.assertEqual(ns["watchdog_state"]["counts"], {"cloud_stall": 1})

    def test_no_other_site_sends_the_force_upload(self):
        self.assertEqual(SOURCE.count('{"cmd_type": 2}, 2'), 1)

    async def test_the_polling_status_reports_the_counts_and_the_evidence(self):
        ns, _, clock = self.build()
        with self.assertLogs("xpeng.test", level="INFO"):
            for reason in ("motion", "motion", "motion", "stall", "cloud_stall",
                           "active", "active", "user"):
                self.assertTrue(await ns["_force_upload"](reason))
        coordinator = ns["coordinator"]
        coordinator.poll_status = dict(self.poll, mqtt_connected=True)
        coordinator.last_motion_evidence_at = self.NOW - 30
        coordinator.last_motion_evidence = "odometer 501 km is 5 km ahead"
        sensors = polling_sensors()
        attrs = sensors.XPengPollingStatusSensor(coordinator).extra_state_attributes
        self.assertEqual(
            {key: attrs[key] for key in (
                "force_uploads_today", "parked_wakes_today", "motion_arms_today",
                "cloud_stall_uploads_today", "last_force_upload_reason",
                "last_force_upload_at", "last_motion_evidence_at", "last_motion_evidence")},
            {"force_uploads_today": 8, "parked_wakes_today": 2, "motion_arms_today": 3,
             "cloud_stall_uploads_today": 1, "last_force_upload_reason": "user",
             "last_force_upload_at": sensors._iso(clock["now"]),
             "last_motion_evidence_at": sensors._iso(self.NOW - 30),
             "last_motion_evidence": "odometer 501 km is 5 km ahead"},
        )

    async def test_active_force_uploads_stop_after_fifteen_minutes_without_data(self):
        for energy_age, kind in ((899, "command"), (901, "query")):
            with self.subTest(energy_age=energy_age):
                calls = []
                ns = functions("_send_periodic_query")

                async def executor(fn, *args):
                    return fn(*args)

                async def force(reason):
                    calls.append(("command", reason))
                    return True

                coordinator = SimpleNamespace(
                    is_charging=True, vehicle_parked=False, external_charging_hint=False,
                    last_motion_at=0.0, last_odometer_advance_at=0.0, last_frame_at=None,
                    energy_data_age_seconds=lambda: energy_age, set_poll_status=lambda **kw: None)
                coordinator.motion_evidence_recent = lambda seconds=900: bool(
                    newest := max(coordinator.last_motion_at, coordinator.last_odometer_advance_at)
                ) and self.NOW - newest < seconds
                ns.update(
                    time=SimpleNamespace(time=lambda: self.NOW), vin="TESTVIN",
                    coordinator=coordinator,
                    poll_status=SimpleNamespace(
                        query_interval_seconds=lambda *a: 60.0,
                        force_upload_missed=lambda *a: None, FORCE_UPLOAD_MAX_MISSES=3,
                        is_active=lambda parked, charging, motion=False:
                            bool(charging) or parked is False or bool(motion)),
                    scan_interval=60, parked_scan_interval=3600,
                    query_timer_state={"last_sent": 0.0},
                    hass=SimpleNamespace(async_add_executor_job=executor),
                    mqtt_client=SimpleNamespace(send_query=lambda *a: calls.append(("query",))),
                    _force_upload=force,
                    ACTIVE_ENERGY_MAX_AGE_SECONDS=watchdog_policy().ACTIVE_ENERGY_MAX_AGE_SECONDS,
                )
                with self.assertLogs("xpeng.test", level="DEBUG"):
                    await ns["_send_periodic_query"](None)
                self.assertEqual(calls[0][0], kind)


class TheTripOf20261121(unittest.IsolatedAsyncioTestCase):
    """A wake burst ended in P, and the drive that followed was missed for km.

    Facts of the trip (UTC): the widget read odometer 29505 at 16:56:11; the
    wake burst ran 16:57:18-16:57:51 and ended with a P frame carrying its own
    drive block at 16:57:46; the widget read 29507 at 17:02 with timer 17:02:24,
    29509 at 17:07 and 29517 at 17:12. The real tick, arm and widget-poll
    closures run against the real coordinator and policy, on a fake clock.
    """

    UTC = timezone.utc

    def at(self, hour, minute, second=0):
        return datetime(2026, 11, 21, hour, minute, second, tzinfo=self.UTC).timestamp()

    async def test_trip_2026_11_21_rearms_at_the_first_rise_after_the_burst(self):
        import test_energy_guard as eg

        clock = {"now": self.at(16, 56, 11)}
        calls, delays = [], []

        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(clock["now"], tz)

        coord = eg._coordinator_with(eg._state(60, odo=29505))
        coord.max_odometer = 29505
        coord.last_motion_arm_at = 0.0
        coord.widget_token_expired = False
        coord.vehicle_type_code = "TYPE"
        coord.command_policy = SimpleNamespace(can_wake=lambda: True)
        coord.set_poll_status = lambda **kwargs: None
        coord.set_rest_data = lambda data: coord._merge_widget_state_if_mqtt_stale(
            data["widget_state"]
        )
        mqtt = SimpleNamespace(
            connected=True, last_state_msg_ts=0.0, last_msg_ts=0.0,
            last_meaningful_state_ts=0.0,
            reconnect=lambda *args: True, send_query=lambda *args: None,
            send_command=lambda *args: calls.append(clock["now"]) or True,
        )
        widgets = []
        policy = watchdog_policy()

        async def executor(fn, *args):
            return fn(*args)

        async def save(data):
            await asyncio.sleep(0)

        ns = functions("_silence_watchdog", "_poll_widget_fallback", *ARM_FUNCTIONS)
        ns.update(
            time=SimpleNamespace(time=lambda: clock["now"]), vin="TESTVIN", entry=object(),
            refresh_state={}, coordinator=coord, mqtt_client=mqtt,
            watchdog_state={"tick_count": 0, "last_reconnect": 0.0, "last_escalation": 0.0,
                "escalations": 0, "day": local_day(clock["now"]), "counts": {}, "refused_at": {},
                "cloud_stall_reconnect_at": 0.0},
            dt_util=SimpleNamespace(now=lambda: datetime.fromtimestamp(clock["now"], timezone.utc)),
            SILENCE_THRESHOLD=300, RECONNECT_BACKOFF=600, PARKED_RECONNECT_BACKOFF=1800,
            hass=SimpleNamespace(async_add_executor_job=executor),
            watchdog_store=SimpleNamespace(async_save=save),
            _refresh_creds_sync=lambda *args: None,
            poll_status=SimpleNamespace(is_escalated=lambda *a, **k: False),
            widget_timer_state={"cancel": None, "stopped": False, "busy": False},
            widget_fallback_interval=120, widget_raw_sink=None,
            async_call_later=lambda hass, delay, action: delays.append(delay),
            _fetch_widget_state_sync=lambda *args: widgets.pop(0),
            is_token_expired_response=lambda data: False,
            WIDGET_FAST_POLL_SECONDS=60,
            **{name: getattr(policy, name) for name in POLICY_NAMES},
        )

        def frame(minute, second, *, own_drive=False):
            clock["now"] = self.at(16, minute, second)
            data = eg._state(60, odo=29505)
            data.update(has_fresh_energy_data=True, has_drive_data=own_drive)
            self.assertTrue(coord.set_vehicle_data(data))
            mqtt.last_state_msg_ts = mqtt.last_meaningful_state_ts = clock["now"]

        def widget(odometer, timer_at):
            return {"odometer": {"total_mileage": odometer}, "timer": int(timer_at * 1000)}

        with patch.object(eg.coordinator, "datetime", FakeDatetime), \
                patch("time.time", lambda: clock["now"]), \
                self.assertLogs("xpeng.test", level="DEBUG"):
            # 16:56:11 the widget reads the same odometer: nothing to see.
            widgets.append(widget(29505, self.at(16, 56, 5)))
            await ns["_poll_widget_fallback"](None)
            self.assertEqual(coord.last_motion_at, 0.0)

            # The wake burst, ending with its own P frame.
            frame(57, 18)
            frame(57, 30)
            frame(57, 46, own_drive=True)
            frame(57, 51)
            self.assertEqual(coord.last_motion_at, 0.0)

            # Ticks until the next widget reads: no evidence, no arm.
            for minute in (58, 59):
                clock["now"] = self.at(16, minute)
                await ns["_motion_arm"]("watchdog")
            for minute in (0, 1, 2):
                clock["now"] = self.at(17, minute)
                await ns["_motion_arm"]("watchdog")
            self.assertEqual(calls, [])

            # Widget reads once a minute from 17:02:30 while the rise is open.
            readings = {
                (17, 2, 24): 29507, (17, 7, 24): 29509, (17, 12, 24): 29517,
            }
            odometer, timer_at = 29507, self.at(17, 2, 24)
            for minute in range(2, 13):
                clock["now"] = self.at(17, minute, 30)
                for (h, m, sec), value in readings.items():
                    if self.at(h, m, sec) <= clock["now"]:
                        odometer, timer_at = value, self.at(h, m, sec)
                widgets.append(widget(odometer, timer_at))
                await ns["_poll_widget_fallback"](None)
                clock["now"] = self.at(17, minute, 59)
                await ns["_motion_arm"]("watchdog")

        self.assertEqual(
            [datetime.fromtimestamp(t, self.UTC).strftime("%H:%M:%S") for t in calls],
            ["17:02:30", "17:07:30", "17:12:30"],
            "one arm at each new rise, five minutes apart, none from the same rise",
        )
        self.assertEqual(coord.last_motion_arm_at, self.at(17, 12, 30))
        self.assertEqual(set(delays[1:]), {60}, "the fast window stays open all the way")


class ThePushedOdometerGoesThroughTheWatchdog(unittest.IsolatedAsyncioTestCase):
    """Upstream's frame odometer evidence (#35) meets the fork's arm and reconnect.

    The real coordinator takes the frames; the real tick, arm and periodic query
    closures decide with the real policy and poll_status, on a fake clock. Each
    frame carries its own drive block P, which clears ``last_motion_at``; only
    the odometer advance sets it again.
    """

    START = 1_800_000_000.0

    def setUp(self):
        import test_energy_guard as eg

        self.eg = eg
        clock = self.clock = {"now": self.START}

        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(clock["now"], tz)

        for patcher in (patch.object(eg.coordinator, "datetime", FakeDatetime),
                        patch("time.time", lambda: clock["now"])):
            patcher.start()
            self.addCleanup(patcher.stop)
        coord = self.coord = eg._coordinator_with(eg._state(60, odo=29158))
        coord.max_odometer = 29158
        coord.last_motion_arm_at = 0.0
        coord.command_policy = SimpleNamespace(can_wake=lambda: True)
        coord.set_poll_status = lambda **kwargs: None
        self.arms, self.reconnects, self.uploads = [], [], []
        self.mqtt = SimpleNamespace(
            connected=True, last_state_msg_ts=self.START, last_msg_ts=self.START,
            last_meaningful_state_ts=self.START,
            reconnect=lambda *args: self.reconnects.append(self.minute()) or True,
            send_query=lambda *args: None,
            send_command=lambda *args: self.arms.append(self.minute()) or True,
        )
        spec = importlib.util.spec_from_file_location(
            "watchdog_test_poll_status", _component.module_path("poll_status.py"))
        self.poll_status = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.poll_status)
        policy = watchdog_policy()

        async def executor(fn, *args):
            return fn(*args)

        async def save(data):
            await asyncio.sleep(0)

        self.ns = functions("_silence_watchdog", "_send_periodic_query", *ARM_FUNCTIONS)
        self.ns.update(
            time=SimpleNamespace(time=lambda: clock["now"]), vin="TESTVIN", entry=object(),
            refresh_state={}, coordinator=coord, mqtt_client=self.mqtt,
            watchdog_state={"tick_count": 0, "last_reconnect": 0.0, "last_escalation": 0.0,
                "escalations": 0, "day": local_day(clock["now"]), "counts": {}, "refused_at": {}},
            dt_util=SimpleNamespace(now=lambda: datetime.fromtimestamp(clock["now"], timezone.utc)),
            SILENCE_THRESHOLD=300, RECONNECT_BACKOFF=600, PARKED_RECONNECT_BACKOFF=1800,
            hass=SimpleNamespace(async_add_executor_job=executor),
            watchdog_store=SimpleNamespace(async_save=save),
            _refresh_creds_sync=lambda *args: None,
            poll_status=self.poll_status,
            scan_interval=60, parked_scan_interval=3600,
            query_timer_state={"last_sent": self.START},
            ACTIVE_ENERGY_MAX_AGE_SECONDS=policy.ACTIVE_ENERGY_MAX_AGE_SECONDS,
            **{name: getattr(policy, name) for name in POLICY_NAMES},
        )

    def minute(self):
        return round((self.clock["now"] - self.START) / 60)

    def frame(self, odometer):
        data = self.eg._state(60, odo=odometer)
        data.update(has_fresh_energy_data=True, has_drive_data=True)
        self.assertTrue(self.coord.set_vehicle_data(data))
        self.mqtt.last_state_msg_ts = self.mqtt.last_meaningful_state_ts = self.clock["now"]

    async def drive(self, minutes, frames):
        """One watchdog tick a minute; ``frames`` maps a minute to its odometer."""
        with self.assertLogs("xpeng.test", level="DEBUG") as logs:
            for minute in range(minutes):
                self.clock["now"] = self.START + minute * 60
                if minute in frames:
                    self.frame(frames[minute])
                await self.ns["_silence_watchdog"](None)
        return [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]

    async def test_an_odometer_advance_during_silence_arms_once(self):
        await self.drive(15, {0: 29159})
        self.assertEqual(self.arms, [2])
        self.assertEqual(self.ns["watchdog_state"]["counts"], {"motion": 1})

    async def test_advances_inside_the_motion_backoff_do_not_rearm(self):
        warnings = await self.drive(7, {0: 29159, 3: 29160})
        self.assertEqual(self.arms, [2])
        self.assertTrue(any("reason=motion cause=backoff" in m for m in warnings), warnings)

    async def test_a_drive_of_p_frames_with_a_rising_odometer_arms_every_six_minutes(self):
        """Frames every 3 min hold the energy patience shut until 2 min after each."""
        await self.drive(30, {minute: 29159 + minute // 3 for minute in range(0, 30, 3)})
        self.assertEqual(self.arms, [2, 8, 14, 20, 26])

    def disconnect_after_a_p_frame(self, advance):
        """Disconnected, 700 s after the last reconnect, a minute after a P frame."""
        self.frame(29158 + advance)
        self.clock["now"] += 60
        self.frame(29158 + advance)
        self.assertEqual(self.coord.last_motion_at, 0.0, "the P frame cleared it")
        self.mqtt.connected = False
        self.clock["now"] += 60
        self.ns["watchdog_state"]["last_reconnect"] = self.clock["now"] - 700

    async def test_the_recorder_learns_which_blocks_the_frame_carried(self):
        data = self.eg._state(60, odo=29159)
        data.update(has_drive_data=False, has_interval_charge_data=False)
        self.assertTrue(self.coord.set_vehicle_data(data))
        self.assertFalse(self.coord.last_frame_has_drive_data)
        self.assertFalse(self.coord.last_frame_has_charge_power)
        self.assertNotIn("has_interval_charge_data", self.coord.last_full_data)

    async def test_odometer_evidence_alone_reconnects_on_the_active_backoff(self):
        self.disconnect_after_a_p_frame(1)
        with self.assertLogs("xpeng.test", level="WARNING"):
            await self.ns["_silence_watchdog"](None)
        self.assertEqual(self.reconnects, [2])

    async def test_without_an_advance_the_disconnected_car_keeps_the_parked_backoff(self):
        self.disconnect_after_a_p_frame(0)
        with self.assertNoLogs("xpeng.test", level="WARNING"):
            await self.ns["_silence_watchdog"](None)
        self.assertEqual(self.reconnects, [])

    async def test_motion_evidence_keeps_the_parked_query_interval(self):
        """Motion changes neither how often the parked timer asks nor what it sends."""

        async def force(reason):
            self.uploads.append((self.minute(), reason))
            return True

        self.ns["_force_upload"] = force
        self.mqtt.send_query = lambda *args: self.uploads.append((self.minute(), "passive"))
        self.frame(29159)
        self.assertIs(self.coord.vehicle_parked, True)
        with self.assertLogs("xpeng.test", level="DEBUG"):
            for minute in range(1, 15):
                self.clock["now"] = self.START + minute * 60
                self.assertTrue(self.coord.motion_evidence_recent())
                await self.ns["_send_periodic_query"](None)
            self.assertEqual(self.uploads, [])
            self.clock["now"] = self.START + 59 * 60
            self.frame(29160)
            self.clock["now"] = self.START + 60 * 60
            await self.ns["_send_periodic_query"](None)
        self.assertEqual(self.uploads, [(60, "passive")])

    async def queries_after_a_drive_ends_at_a_charger(self, charging):
        """A P frame with an odometer advance, a charging hint, then 20 timer ticks."""

        async def force(reason):
            self.uploads.append((self.minute(), reason))
            self.coord.last_frame_at = self.clock["now"]
            return True

        self.ns["_force_upload"] = force
        self.mqtt.send_query = lambda *args: self.uploads.append((self.minute(), "passive"))
        data = self.eg._state(60, odo=29159, charging=charging)
        data.update(has_fresh_energy_data=True, has_drive_data=True)
        self.assertTrue(self.coord.set_vehicle_data(data))
        self.coord.set_charging_hint(3600)
        self.assertIs(self.coord.vehicle_parked, True)
        self.assertIs(self.coord.is_charging, charging)
        with self.assertLogs("xpeng.test", level="DEBUG"):
            for minute in range(1, 21):
                self.clock["now"] = self.START + minute * 60
                if minute < 15:
                    self.assertTrue(self.coord.motion_evidence_recent())
                await self.ns["_send_periodic_query"](None)
        return self.uploads

    async def test_odometer_evidence_and_a_hint_do_not_force_a_parked_car(self):
        uploads = await self.queries_after_a_drive_ends_at_a_charger(charging=False)
        self.assertEqual(uploads, [(minute, "passive") for minute in range(1, 21)])

    async def test_a_charging_car_is_forced_while_its_energy_is_fresh(self):
        uploads = await self.queries_after_a_drive_ends_at_a_charger(charging=True)
        self.assertEqual(
            uploads,
            [(minute, "active") for minute in range(1, 15)]
            + [(minute, "passive") for minute in range(15, 21)],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
