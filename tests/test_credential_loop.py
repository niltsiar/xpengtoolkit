#!/usr/bin/env python3
"""Token refreshes and mints of one entry, across every path that runs them."""
from __future__ import annotations

from _import_isolation import ImportIsolation

_IMPORTS = ImportIsolation()

import asyncio
import importlib
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

import _real_component as rc

xpeng = rc.install()
api = importlib.import_module("custom_components.xpeng.xpeng_api")
errors = importlib.import_module("custom_components.xpeng.xpeng_errors")

EXPIRED = {"code": 12010101, "msg": "Login status expired"}


class Cloud:
    """The XPENG API: accepts the newest access token and refuses older ones."""

    def __init__(self, test, valid="access-1"):
        self.valid, self.refreshes, self.refusal = valid, 0, None
        for name in ("create_mqtt_account", "refresh_login_tokens", "get_vehicles"):
            patcher = mock.patch.object(api, name, getattr(self, name))
            patcher.start()
            test.addCleanup(patcher.stop)
        # Every other endpoint has nothing to say.
        patcher = mock.patch.object(api, "get_authenticated_data", return_value=None)
        patcher.start()
        test.addCleanup(patcher.stop)

    def create_mqtt_account(self, config, tenant, tokens):
        if tokens["accessToken"] != self.valid:
            raise errors.LoginExpiredError(12010101)
        return rc.account(password=f"secret-{self.valid}")

    def refresh_login_tokens(self, config, tenant, tokens):
        self.refreshes += 1
        time.sleep(0.05)
        if self.refusal:
            raise self.refusal
        self.valid = f"renewed-{self.refreshes}"
        return {**tokens, "accessToken": self.valid}

    def get_vehicles(self, config, tenant, tokens):
        if tokens["accessToken"] != self.valid:
            return EXPIRED
        return [{"vin": rc.VIN, "vehicleTypeCode": "F57a", "nickName": "garage car"}]


class LoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        importlib.import_module("custom_components.xpeng.login_state")._STATES.clear()
        rc.ISSUES.clear()

    def card(self):
        return any(issue.startswith("reauth_required") for _, issue in rc.ISSUES)

    async def rest_poll(self, hass):
        action = rc.timer(hass, "_poll_rest_data")
        hass.timers.clear()
        await action(None)
        await rc.settle(hass)


class OneRefreshAtATimeTests(LoopTests):
    async def test_a_poll_that_waited_uses_the_tokens_of_the_other_refresh(self):
        cloud, entry = Cloud(self), rc.entry()
        hass = rc.Hass(entry)
        async with rc.running(xpeng, hass, entry):
            cloud.valid = "retired"
            barrier = threading.Barrier(2)

            def together(function, *args):
                barrier.wait()
                return function(entry, *args)

            minted, polled = await asyncio.gather(
                hass.async_add_executor_job(together, xpeng._refresh_creds_sync),
                hass.async_add_executor_job(together, xpeng._fetch_rest_data_sync, rc.VIN),
            )
            await asyncio.sleep(0)
        self.assertEqual(cloud.refreshes, 1)
        self.assertEqual(minted["password"], "secret-renewed-1")
        self.assertEqual(polled["nick_name"], "garage car")
        self.assertEqual(entry.data["login_tokens"]["accessToken"], "renewed-1")

    async def test_renewed_tokens_are_saved_although_the_mint_then_fails(self):
        cloud, entry = Cloud(self), rc.entry()
        hass = rc.Hass(entry)
        async with rc.running(xpeng, hass, entry):
            cloud.valid = "retired"
            refused = [errors.LoginExpiredError(12010101), ConnectionError("timed out")]
            with mock.patch.object(api, "create_mqtt_account", side_effect=refused):
                with self.assertRaises(ConnectionError):
                    await hass.async_add_executor_job(xpeng._refresh_creds_sync, entry)
            await asyncio.sleep(0)
        self.assertEqual(entry.data["login_tokens"]["accessToken"], "renewed-1")

    async def test_a_pair_imported_during_a_refresh_is_not_overwritten(self):
        cloud, entry = Cloud(self), rc.entry()
        hass = rc.Hass(entry)
        async with rc.running(xpeng, hass, entry):
            cloud.valid = "retired"
            minted = await hass.async_add_executor_job(xpeng._refresh_creds_sync, entry)
            entry.data["login_tokens"] = rc.tokens(access="imported")
            await asyncio.sleep(0)
            xpeng._write_minted_to_entry(hass, entry, {}, minted)
        self.assertEqual(entry.data["login_tokens"]["accessToken"], "imported")


class ReauthCardTests(LoopTests):
    async def test_a_poll_without_an_answer_raises_no_card(self):
        cloud, entry = Cloud(self), rc.entry()
        hass = rc.Hass(entry)
        async with rc.running(xpeng, hass, entry) as live:
            cloud.valid, cloud.refusal = "retired", ConnectionError("timed out")
            live["refresh_state"]["login_refused_at"] = time.time() - 3600
            await self.rest_poll(hass)
            self.assertFalse(self.card())

    async def test_a_refused_login_gets_a_card_after_the_grace_and_loses_it_again(self):
        cloud, entry = Cloud(self), rc.entry()
        hass = rc.Hass(entry)
        async with rc.running(xpeng, hass, entry) as live:
            cloud.valid, cloud.refusal = "retired", errors.LoginExpiredError(12010202)
            await self.rest_poll(hass)
            self.assertFalse(self.card(), "the renewal had no time yet")
            live["refresh_state"]["login_refused_at"] = (
                time.time() - xpeng.REAUTH_MIN_FAILING_SECONDS)
            await self.rest_poll(hass)
            self.assertTrue(self.card())
            cloud.valid = "access-1"
            await self.rest_poll(hass)
            self.assertFalse(self.card())

    async def auth_failure_past_the_grace(self, refusal):
        rc.ISSUES.clear()
        cloud, entry = Cloud(self), rc.entry()
        hass = rc.Hass(entry)
        async with rc.running(xpeng, hass, entry) as live:
            cloud.valid, cloud.refusal = "retired", refusal
            state = live["refresh_state"]
            state.update(consecutive_failures=9, last_attempt=-1e9,
                         first_failure_at=time.time() - 3600)
            await xpeng._handle_auth_failure(
                hass, entry, live["mqtt_client"], rc.VIN, state)
            return self.card()

    async def test_a_refused_broker_login_raises_a_card_only_when_xpeng_refuses_too(self):
        self.assertFalse(await self.auth_failure_past_the_grace(ConnectionError("503")))
        self.assertTrue(
            await self.auth_failure_past_the_grace(errors.LoginExpiredError(12010202)))

    async def test_each_entry_has_its_own_card_and_the_shared_one_goes(self):
        Cloud(self)
        first, second = rc.entry(), rc.entry(entry_id="entry-2")
        hass = rc.Hass(first, second)
        xpeng._raise_reauth_repair(hass, second, "login_expired")
        rc.ISSUES.add(("xpeng", "reauth_required"))
        async with rc.running(xpeng, hass, first):
            pass
        self.assertEqual(rc.ISSUES, {("xpeng", "reauth_required_entry-2")})


class TokenFileTests(LoopTests):
    async def test_an_entry_that_reads_its_tokens_from_a_file_recovers(self):
        with tempfile.TemporaryDirectory() as folder:
            paths = {name: os.path.join(folder, name) for name in ("token_file", "tenant_file")}
            for name, content in (("token_file", {"json": rc.tokens()}),
                                  ("tenant_file", rc.tenant())):
                with open(paths[name], "w", encoding="utf-8") as handle:
                    json.dump(content, handle)
            entry = rc.entry(**paths)
            del entry.data["login_tokens"], entry.data["tenant_data"]
            cloud, hass = Cloud(self), rc.Hass(entry)
            async with rc.running(xpeng, hass, entry) as live:
                cloud.valid = "retired"
                live["refresh_state"]["last_attempt"] = -1e9
                await xpeng._handle_auth_failure(
                    hass, entry, live["mqtt_client"], rc.VIN, live["refresh_state"])
                self.assertEqual(
                    live["mqtt_client"].stage_credentials.call_args.kwargs["password"],
                    "secret-renewed-1")
            self.assertEqual(
                api.load_login_tokens(paths["token_file"])["accessToken"], "renewed-1")
            self.assertEqual(stat.S_IMODE(os.stat(paths["token_file"]).st_mode), 0o600)
            self.assertEqual(sorted(os.listdir(folder)), ["tenant_file", "token_file"])

    def test_a_file_that_cannot_be_replaced_is_written_in_place(self):
        # A token file that is mounted alone into a container.
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "tokens.json")
            api.save_private_json(path, {"json": 1})
            with mock.patch.object(api.os, "replace", side_effect=OSError(16, "busy")):
                api.save_private_json(path, {"json": 2})
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), {"json": 2})
            self.assertEqual(os.listdir(folder), ["tokens.json"])

    def test_a_refresh_that_gives_the_same_access_token_ends_the_chain(self):
        state = importlib.import_module("custom_components.xpeng.login_state").LoginState()
        held = rc.tokens()
        state.replace(held, {**held, "refreshToken": "next"})
        self.assertIs(state.newest(held), held)

    def test_a_failed_write_keeps_the_old_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "tokens.json")
            api.save_private_json(path, {"json": 1})
            with self.assertRaises(TypeError):
                api.save_private_json(path, {"json": object()})
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), {"json": 1})
            self.assertEqual(os.listdir(folder), ["tokens.json"])


class RestPollTests(LoopTests):
    def answers(self, answer):
        """Every endpoint but the vehicle list gives this answer; count the calls."""
        patcher = mock.patch.object(api, "get_authenticated_data", **answer)
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def fetch(self, entry):
        return await asyncio.to_thread(xpeng._fetch_rest_data_sync, entry, rc.VIN)

    async def test_a_poll_that_ends_after_the_unload_changes_nothing(self):
        cloud, entry = Cloud(self), rc.entry()
        hass = rc.Hass(entry)
        async with rc.running(xpeng, hass, entry) as live:
            poll = rc.timer(hass, "_poll_rest_data")
            arrived, unloaded = threading.Event(), threading.Event()

            def slow_vehicles(*args):
                arrived.set()
                unloaded.wait(5)
                return cloud.get_vehicles(*args)

            with mock.patch.object(api, "get_vehicles", slow_vehicles):
                running = asyncio.create_task(poll(None))
                await asyncio.to_thread(arrived.wait, 5)
                await xpeng.async_unload_entry(hass, entry)
                hass.timers.clear()
                with mock.patch.object(live["coordinator"], "set_rest_data") as stored:
                    unloaded.set()
                    await running
            stored.assert_not_called()
            self.assertEqual(hass.timers, [])

    async def test_a_dead_connection_ends_the_poll_early(self):
        Cloud(self)
        offline = errors.XPengUnreachableError("timed out")
        calls = self.answers({"side_effect": offline})
        self.assertEqual((await self.fetch(rc.entry()))["nick_name"], "garage car")
        self.assertEqual(calls.call_count, 2)
        with mock.patch.object(api, "get_vehicles", side_effect=offline):
            self.assertIsNone(await self.fetch(rc.entry()))
        self.assertEqual(calls.call_count, 2)

    async def test_one_silent_endpoint_does_not_stop_the_others(self):
        Cloud(self)
        self.answers({"side_effect": lambda *args, **kwargs: {"osVersion": "5.12"}})
        with mock.patch.object(api, "get_xcombos",
                               side_effect=errors.XPengUnreachableError("timed out")):
            data = await self.fetch(rc.entry())
        self.assertEqual(data["ota_version_info"], {"osVersion": "5.12"})

    async def test_an_error_body_is_not_data(self):
        Cloud(self)
        self.answers({"return_value": {"code": 500, "data": None, "msg": "busy"}})
        self.assertEqual(
            set(await self.fetch(rc.entry())), {"vehicle_type_code", "nick_name"})
        self.assertIsNone(await asyncio.to_thread(
            xpeng._fetch_widget_state_sync, rc.entry(), rc.VIN, "F57a"))

    async def test_an_answer_with_nothing_new_is_still_data(self):
        Cloud(self)
        for code in (200, 0):
            self.answers({"return_value": {"code": code, "data": None}})
            self.assertIn("ota_upgrade_info", await self.fetch(rc.entry()))

    def test_a_transport_error_is_told_apart_from_an_answer(self):
        with mock.patch.object(api, "build_authenticated_headers", return_value=({}, {})):
            for answer, unreachable in (({"error": "URLError: down"}, True),
                                        ({"status": 502, "body": "<html>"}, False)):
                with mock.patch.object(api, "_send_api_request", return_value=answer):
                    with self.assertRaises(ConnectionError) as raised:
                        api.get_authenticated_data(None, {}, {}, "/path")
                self.assertEqual(
                    isinstance(raised.exception, errors.XPengUnreachableError), unreachable)

    def test_the_tls_context_is_built_again_only_when_a_certificate_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            certificate = os.path.join(folder, "client-cert-0.pem")
            with mock.patch.object(api, "send_request", return_value={}) as sent, \
                    mock.patch.object(api, "make_ssl_context",
                                      side_effect=lambda **settings: object()):
                for stamp in (1, 1, 2):
                    open(certificate, "w", encoding="utf-8").close()
                    os.utime(certificate, (stamp, stamp))
                    api._send_api_request({"CertDir": folder}, "url", "GET", "", {})
        first, second, third = (call.args[4] for call in sent.call_args_list)
        self.assertIs(first, second)
        self.assertIsNot(second, third)


class LogTests(LoopTests):
    async def test_no_password_and_no_vehicle_list_reach_the_log(self):
        cloud, entry = Cloud(self), rc.entry()
        hass = rc.Hass(entry)
        with self.assertLogs("custom_components.xpeng", "DEBUG") as log:
            async with rc.running(xpeng, hass, entry) as live:
                await self.rest_poll(hass)
                live["refresh_state"]["last_attempt"] = -1e9
                await xpeng._handle_auth_failure(
                    hass, entry, live["mqtt_client"], rc.VIN, live["refresh_state"])
        text = "\n".join(log.output)
        self.assertIn("Got fresh credentials", text)
        self.assertNotIn("secret-", text)
        self.assertNotIn("garage car", text)


_IMPORTS.finish(globals())

if __name__ == "__main__":
    unittest.main()
