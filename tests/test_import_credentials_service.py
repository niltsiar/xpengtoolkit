"""The unattended path: xpeng.import_credentials must be as strict as the card.

A scheduled renewal calls this service, so it has to validate the same way the
Repairs flow does - and it must not leak the credentials it handles.
"""
from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import importlib
import json
import pathlib
import tempfile
import time
import types
import unittest
from unittest import mock

import _real_component as rc

COMP = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "xpeng"
SOURCE = (COMP / "credential_import.py").read_text(encoding="utf-8")

xpeng = rc.install()
api = importlib.import_module("custom_components.xpeng.xpeng_api")
config_flow = importlib.import_module("custom_components.xpeng.config_flow")
google = importlib.import_module("custom_components.xpeng.google_login")
sensor = importlib.import_module("custom_components.xpeng.sensor")

TOKENS = json.dumps(rc.tokens(access="imported"))
TENANT = json.dumps(rc.tenant())


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(mock.patch(
            "custom_components.xpeng.frontend.async_setup_card", mock.AsyncMock()))
        self.enterContext(mock.patch.object(
            api, "create_mqtt_account", return_value=rc.account()))
        self.enterContext(mock.patch.object(
            api, "get_authenticated_data", return_value=None))

    async def call(self, hass, **data):
        await xpeng.async_setup(hass, {})
        return await hass.services.handlers["import_credentials"](
            types.SimpleNamespace(data=data, context=types.SimpleNamespace(user_id=None)))

    async def test_the_service_is_registered_once_with_its_fields_and_a_response(self):
        hass = rc.Hass()
        with mock.patch.object(
                hass.services, "async_register", wraps=hass.services.async_register) as register:
            await xpeng.async_setup(hass, {})
            await xpeng.async_setup(hass, {})
        register.assert_called_once()
        options = register.call_args.kwargs
        self.assertEqual(options["supports_response"], "only")
        self.assertEqual({marker.key for marker in options["schema"].schema}, {
            "tokens_json", "tokens_path", "tenant_json", "tenant_path", "entry_id", "vin"})

    async def test_each_half_is_required_as_contents_or_as_a_path(self):
        entry = rc.entry()
        for reason, data in (
            ("invalid_tokens", {"tenant_json": TENANT}),
            ("invalid_tenant", {"tokens_json": TOKENS}),
            ("invalid_tokens_path", {"tokens_path": "/missing", "tenant_json": TENANT}),
            ("invalid_tenant_path", {"tokens_json": TOKENS, "tenant_path": "/missing"}),
        ):
            with self.subTest(reason), \
                    self.assertRaisesRegex(rc.HomeAssistantError, f": {reason}$"):
                await self.call(rc.Hass(entry), **data)
        self.assertEqual(entry.data["login_tokens"]["accessToken"], "access-1")
        with tempfile.TemporaryDirectory() as folder:
            paths = {}
            for field, text in (("tokens_path", TOKENS), ("tenant_path", TENANT)):
                paths[field] = f"{folder}/{field}"
                pathlib.Path(paths[field]).write_text(text, encoding="utf-8")
            await self.call(rc.Hass(entry), **paths)
        self.assertEqual(entry.data["login_tokens"]["accessToken"], "imported")
        self.assertEqual(entry.data["tenant_data"], rc.tenant())

    async def test_a_renewal_reaches_the_running_client_without_a_reload(self):
        """A renewal is the same car, so tearing every entity down buys nothing."""
        entry = rc.entry()
        hass = rc.Hass(entry)
        async with rc.running(xpeng, hass, entry) as live:
            client, coordinator = live["mqtt_client"], live["coordinator"]
            client.reset_mock()
            coordinator.credential_timestamp = None
            started = time.time()
            with self.assertLogs("custom_components.xpeng", "DEBUG") as logs:
                answer = await self.call(hass, tokens_json=TOKENS, tenant_json=TENANT)
            self.assertEqual(client.stage_credentials.call_args.kwargs["password"], "minted")
            client.reconnect.assert_called_once()
            self.assertGreaterEqual(entry.data["last_renewal"], started)
            self.assertAlmostEqual(
                coordinator.last_renewal.timestamp(), entry.data["last_renewal"], places=3)
            self.assertIsNotNone(coordinator.credential_timestamp)
            # Home Assistant tells the update listener about the changed entry.
            await xpeng._async_update_listener(hass, entry)
            self.assertEqual(hass.config_entries.reloads, [])
            # The next change is not a renewal.
            await xpeng._async_update_listener(hass, entry)
            self.assertEqual(hass.config_entries.reloads, ["entry-1"])

        self.assertEqual(
            set(answer), {"entry_id", "vin", "device_id", "account", "client_id"})
        for secret in ("imported", "minted", *rc.tenant()["keys"].values()):
            self.assertNotIn(secret, json.dumps(answer) + "".join(logs.output))

    async def test_a_pair_of_another_device_is_adopted_with_a_reload(self):
        entry = rc.entry()
        hass = rc.Hass(entry)
        async with rc.running(xpeng, hass, entry) as live:
            live["mqtt_client"].reset_mock()
            await self.call(
                hass, tokens_json=TOKENS, tenant_json=json.dumps(rc.tenant("f" * 32)))
            self.assertEqual(entry.options["configured_device_id"], "f" * 32)
            self.assertEqual(hass.config_entries.reloads, ["entry-1"])
            live["mqtt_client"].stage_credentials.assert_not_called()


class IdentityMovedTests(unittest.TestCase):
    """The rule that separates a renewal from a pair for another car.

    Extracted and executed the way the coordinator helpers are already tested, so
    the decision is exercised without Home Assistant. False means "apply it to the
    running client" (no flap); True means reload, because the VIN is in every
    entity id and the tenant's device id is the key the pair is sealed with.
    """

    @staticmethod
    def _fn():
        import textwrap

        start = SOURCE.index("def _identity_moved(")
        end = start + SOURCE[start:].index("\nasync def ")
        namespace: dict = {}
        exec(
            compile(
                "CONF_VIN = 'vin'\nCONF_CONFIGURED_DEVICE_ID = 'configured_device_id'\n"
                + textwrap.dedent(SOURCE[start:end]),
                "<credential_import>",
                "exec",
            ),
            namespace,
        )
        return namespace["_identity_moved"]

    class _Entry:
        def __init__(self, data, options):
            self.data = data
            self.options = options

    def _entry(self, vin="XPENGVIN0000000000", device="dev-1"):
        return self._Entry({"vin": vin}, {"configured_device_id": device})

    def test_the_same_car_is_not_a_move(self):
        self.assertFalse(
            self._fn()(self._entry(), "XPENGVIN0000000000", "dev-1")
        )

    def test_a_different_vin_is_a_move(self):
        self.assertTrue(self._fn()(self._entry(), "OTHER123456789012", "dev-1"))

    def test_a_different_device_id_is_a_move(self):
        self.assertTrue(
            self._fn()(self._entry(), "XPENGVIN0000000000", "dev-2")
        )

    def test_an_entry_that_has_neither_yet_is_a_move(self):
        # Nothing to compare against: the pair is about to define the identity, so
        # take the reload rather than swap it under entities built without one.
        self.assertTrue(self._fn()(self._entry(vin="", device=""), "XPENGVIN0000000000", "dev-1"))

    def test_case_does_not_make_it_a_move(self):
        self.assertFalse(
            self._fn()(self._entry(vin="xpengvin0000000000"), "XPENGVIN0000000000", "dev-1")
        )

    def test_a_pair_with_no_identity_of_its_own_is_not_a_move(self):
        self.assertFalse(self._fn()(self._entry(), "", ""))


class LastRenewalClockTests(unittest.IsolatedAsyncioTestCase):
    """When a renewal last ran must be visible without anyone building anything.

    The automation in docs/UNATTENDED_RENEWAL.md is optional and needs a helper, a
    `rest_command` and a secret; `sensor.xpeng_<car>_last_renewal` needs none of that,
    but only if every path that installs a pair stamps it - which is what these pin.
    The app renews through `import_credentials` (see ServiceTests); the config flow
    covers a pasted pair, an email or Google login and a reauth of each.
    """

    COORD = (COMP / "coordinator.py").read_text(encoding="utf-8")

    def setUp(self):
        login = rc.tokens(access="new")
        for module, name, answer in (
            (api, "fetch_tenant", api.deserialize_tenant(rc.tenant())),
            (api, "login_get_state", {"xid": "x"}),
            (api, "login_send_code", {}),
            (api, "login_validate_code", {"xid": "x"}),
            (api, "login_password", login),
            (api, "create_mqtt_account", rc.account()),
            (google, "exchange_code", "id-token"),
            (google, "google_auth_login", login),
            (google, "decode_id_token_claims", {"email": "a@b.c"}),
        ):
            self.enterContext(mock.patch.object(module, name, return_value=answer))

    async def test_every_flow_side_arrival_stamps_it(self):
        pasted = {"tokens_json": TOKENS, "tenant_json": TENANT}
        redirect = {"redirect_url": "x:/cb?code=THECODE", "vin": rc.VIN}
        login = {"xpeng_email": "a@b.c", "xpeng_password": "p"}
        code = {"email_code": "1"}
        for method, steps in {
            "import": [("import_tokens", pasted)],
            "google": [("google", redirect)],
            "email": [("email_password", {**login, "vin": rc.VIN}), ("email_code", code)],
        }.items():
            for entry in (None, rc.entry()):
                with self.subTest(method, reauth=entry is not None):
                    flow = config_flow.XPengConfigFlow()
                    flow.hass, flow.context = rc.Hass(*([entry] if entry else [])), {}
                    if entry:
                        entry.data.update(auth_method=method, **login)
                        flow.context = {"entry_id": entry.entry_id}
                        await flow.async_step_reauth()
                        steps = [("reauth_confirm", code)] if method == "email" else steps
                    started = time.time()
                    for step, answers in steps:
                        result = await getattr(flow, f"async_step_{step}")(answers)
                    stored = entry.data if entry else result["data"]
                    self.assertGreaterEqual(stored.get("last_renewal", 0), started)

    async def test_the_stored_stamp_is_the_state_of_a_timestamp_sensor(self):
        entry = rc.entry()
        entry.data["last_renewal"] = 1700000000
        hass, entities = rc.Hass(entry), []
        with mock.patch.object(sensor, "_prune_removed_entities"):
            async with rc.running(xpeng, hass, entry):
                await sensor.async_setup_entry(hass, entry, entities.extend)
        (clock,) = [entity for entity in entities
                    if getattr(entity, "_attr_translation_key", None) == "last_renewal"]
        self.assertEqual(clock.native_value.timestamp(), 1700000000)
        self.assertEqual(clock._attr_device_class, "timestamp")


class StampParsingTests(unittest.TestCase):
    """The conversion itself, exercised without Home Assistant or a coordinator.

    `set_last_renewal` takes whatever the entry holds - an epoch written by an import,
    or nothing at all on an entry that predates the key - and a diagnostic entity must
    not be able to fail entry setup because of a malformed value.
    """

    class _Fake:
        last_renewal = "unset"

    @staticmethod
    def _setter():
        import textwrap
        from datetime import datetime, timezone

        source = LastRenewalClockTests.COORD
        start = source.index("    def set_last_renewal(")
        end = source.index("\n    def ", start + 10)
        namespace = {"datetime": datetime, "timezone": timezone}
        exec(
            compile(textwrap.dedent(source[start:end]), "<coordinator>", "exec"),
            namespace,
        )
        return namespace["set_last_renewal"]

    def test_an_epoch_becomes_an_aware_utc_datetime(self):
        from datetime import timezone

        fake = self._Fake()
        self._setter()(fake, 1700000000)
        self.assertEqual(fake.last_renewal.timestamp(), 1700000000)
        self.assertEqual(fake.last_renewal.tzinfo, timezone.utc)

    def test_nothing_means_unknown_and_junk_does_not_raise(self):
        setter = self._setter()
        for value in (None, "", "not-a-number", object()):
            fake = self._Fake()
            setter(fake, value)
            self.assertIsNone(fake.last_renewal, f"{value!r} should read as unknown")


class VinGuardTests(unittest.TestCase):
    """A pair for another car must not be installed into this entry (issue #11).

    The two-install failure this stops: a renewal app with the other car's
    `pair_dir` (or the wrong `entry_id`) imported a G9 pair into the X9 entry.
    The entry kept its own VIN, title and entity ids while carrying the other
    account's tokens, client id and device id, so the account sensor and
    `credentials_valid` started reporting the other car — and the response still
    looked right, because the VIN is read from the entry first.
    """

    @staticmethod
    def _fn():
        import textwrap

        start = SOURCE.index("def _vin_check(")
        end = SOURCE.index("\ndef _identity_moved(")
        namespace: dict = {}
        exec(
            compile(
                textwrap.dedent(SOURCE[start:end]),
                "<credential_import>",
                "exec",
            ),
            namespace,
        )
        return namespace["_vin_check"]

    def test_the_same_vin_in_any_case_is_not_a_mismatch(self):
        check = self._fn()
        self.assertIsNone(check("l1nnsgha1sb000001", "L1NNSGHA1SB000001"))

    def test_a_pair_for_another_car_names_both_vins(self):
        check = self._fn()
        self.assertEqual(
            check("L1NNSGHA1SB000001", "OTHER123456789012"),
            ("OTHER123456789012", "L1NNSGHA1SB000001"),
        )

    def test_a_pair_without_a_vin_is_not_refused(self):
        # An older capture carries no VIN; refusing it would break upgrades.
        check = self._fn()
        self.assertIsNone(check("L1NNSGHA1SB000001", ""))
        self.assertIsNone(check("", ""))

    def test_an_entry_without_a_vin_adopts_the_pair_vin(self):
        # Entries created before the field existed must keep working.
        check = self._fn()
        self.assertIsNone(check("", "L1NNSGHA1SB000001"))

    def test_the_caller_declared_vin_is_checked_too(self):
        check = self._fn()
        self.assertEqual(
            check("", "OTHER123456789012", "L1NNSGHA1SB000001"),
            ("OTHER123456789012", "L1NNSGHA1SB000001"),
        )
        self.assertIsNone(
            check("", "L1NNSGHA1SB000001", "l1nnsgha1sb000001")
        )


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main()
