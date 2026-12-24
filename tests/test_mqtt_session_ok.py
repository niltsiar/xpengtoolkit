#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""An ordinary MQTT drop is not a credential failure, and a first connect retries.

Measured on a live install (0.6.56), 2026-12-07 .. 2026-12-10:

* ``binary_sensor.<car>_credentials_valid`` went OFF for 30-150 s on every
  ``Keep alive timeout`` / network drop and came back ON once paho reconnected -
  13 times in one evening. Nothing was refused: with mint-on-demand nothing is
  minted while a session is live, so ``last_success_at`` was minutes old and the
  moment ``connected`` turned False the 3 x 45 s staleness bound reported
  "no successful refresh". Automations watching the sensor fired a
  "credentials restored" notice after every blip.
* After a Home Assistant restart before DNS was up, ``connect()`` raised
  ``[Errno -3] Try again`` before ``loop_start()`` ran, so paho never retried and
  the car stayed disconnected until the silence watchdog's next pass, 30 min later.

The fixes pinned here:

1. the broker accepting the credential (CONNACK success), and a live session ending
   without a refusal, call the session-ok callback - the same evidence a mint is;
2. ``connect()`` uses ``connect_async`` + ``loop_start``, so paho's
   ``loop_forever(retry_first_connection=True)`` retries the first connect.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import pathlib
import socket
import ssl
import sys
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _component  # noqa: E402
import _real_component as rc  # noqa: E402

MODULE_PATH = _component.module_path("mqtt_client.py")


def _stub_paho() -> None:
    try:
        import paho.mqtt.client  # noqa: F401

        return
    except ImportError:
        pass

    class _Any(types.ModuleType):
        def __getattr__(self, name):
            child = _Any(f"{self.__name__}.{name}")
            setattr(self, name, child)
            return child

    paho = _Any("paho")
    mqtt = _Any("paho.mqtt")
    client = _Any("paho.mqtt.client")
    mqtt.client = client
    paho.mqtt = mqtt
    sys.modules.setdefault("paho", paho)
    sys.modules.setdefault("paho.mqtt", mqtt)
    sys.modules.setdefault("paho.mqtt.client", client)


_stub_paho()
_spec = importlib.util.spec_from_file_location("mqtt_client_session_ok", MODULE_PATH)
assert _spec and _spec.loader
mqtt_client = importlib.util.module_from_spec(_spec)
sys.modules["mqtt_client_session_ok"] = mqtt_client
_spec.loader.exec_module(mqtt_client)


class _FakePaho:
    def __init__(self):
        self.subscribed: list[str] = []
        self.credentials: list[tuple[str, str]] = []

    def subscribe(self, topic, qos=0):
        self.subscribed.append(topic)
        return (0, len(self.subscribed))

    def username_pw_set(self, username, password=None):
        self.credentials.append((username, password))


def _client():
    c = mqtt_client.XPengMQTTClient(
        client_id="xmart:app:10225403:4dc51b29c3dee8b8ea6f7648ce407ffa",
        password="P1",
        server="iot-app-global.xiaopeng.com:8885",
        user_id="10225403",
    )
    c._client = _FakePaho()
    return c


class TestSessionOk(unittest.TestCase):
    def setUp(self):
        self.client = _client()
        self.calls = 0

        def _cb():
            self.calls += 1

        self.client.set_session_ok_callback(_cb)

    def test_connack_success_counts_as_success(self):
        self.client._on_connect(self.client._client, None, {}, 0)
        self.assertTrue(self.client._connected)
        self.assertEqual(self.calls, 1)

    def test_a_live_session_dropping_counts_as_success(self):
        self.client._on_connect(self.client._client, None, {}, 0)
        self.client._on_disconnect(
            self.client._client, None, None, "Keep alive timeout"
        )
        self.assertFalse(self.client._connected)
        # One for the CONNACK, one for the session that ended unrefused.
        self.assertEqual(self.calls, 2)

    def test_a_disconnect_without_a_session_is_not_success(self):
        """A failed attempt (never connected) must not stamp anything."""
        self.client._on_disconnect(
            self.client._client, None, None, "Unspecified error"
        )
        self.assertEqual(self.calls, 0)

    def test_a_refused_connect_is_not_success(self):
        self.client._on_connect(self.client._client, None, {}, 5)
        self.assertEqual(self.calls, 0)

    def test_a_raising_callback_never_breaks_the_client(self):
        def _boom():
            raise RuntimeError("diagnostic broke")

        self.client.set_session_ok_callback(_boom)
        self.client._on_connect(self.client._client, None, {}, 0)
        self.assertTrue(self.client._connected)

    def test_no_callback_is_fine(self):
        self.client.set_session_ok_callback(None)
        self.client._on_connect(self.client._client, None, {}, 0)
        self.client._on_disconnect(self.client._client, None, None, "x")


class _FastTime:
    """``time`` for mqtt_client only: connect()'s 10 s wait passes in about 1 s."""

    def __init__(self, monotonic=None):
        self._monotonic = monotonic

    def __getattr__(self, name):
        return getattr(time, name)

    def sleep(self, seconds):
        _REAL_SLEEP(0.01)

    def monotonic(self):
        return self._monotonic() if self._monotonic else time.monotonic()


_REAL_SLEEP = time.sleep


def _connect_failure_warnings(records):
    return [
        record.getMessage() for record in records
        if record.levelno == logging.WARNING and "could not connect" in record.getMessage()
    ]


class TestConnectFailuresAreLogged(unittest.TestCase):
    """connect_async gives a DNS, TCP or TLS error to paho, which only retries."""

    @unittest.skipUnless(
        getattr(mqtt_client.mqtt, "__file__", None), "needs the real paho-mqtt"
    )
    def test_a_refused_first_connect_warns_with_its_cause(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        client = mqtt_client.XPengMQTTClient(
            client_id="xmart:app:10225403:4dc51b29c3dee8b8ea6f7648ce407ffa",
            password="P1",
            server=f"127.0.0.1:{port}",
            user_id="10225403",
        )
        with mock.patch.object(
            mqtt_client, "build_tls_context", return_value=ssl.create_default_context()
        ), mock.patch.object(mqtt_client, "time", _FastTime()), self.assertLogs(
            mqtt_client._LOGGER, logging.WARNING
        ) as logs:
            try:
                client.connect()
                paho = client._client
                # paho's own thread reports the failure; on a loaded host that
                # can come after connect()'s shortened wait.
                deadline = time.monotonic() + 10
                while (
                    not _connect_failure_warnings(logs.records)
                    and time.monotonic() < deadline
                ):
                    _REAL_SLEEP(0.05)
            finally:
                client.disconnect()
        warnings = _connect_failure_warnings(logs.records)
        self.assertEqual(len(warnings), 1, logs.output)
        # A paho thread that outlives disconnect() must not log for this client.
        self.assertIsNone(paho.on_connect_fail)
        self.assertIn("refused", warnings[0].lower())

    def test_repeated_failures_warn_once_per_interval(self):
        client = _client()
        clock = [1000.0]

        def fail():
            try:
                raise OSError(-3, "Try again")
            except OSError:
                client._on_connect_fail(client._client, None)

        with mock.patch.object(
            mqtt_client, "time", _FastTime(lambda: clock[0])
        ), self.assertLogs(mqtt_client._LOGGER, logging.DEBUG) as logs:
            fail()
            clock[0] += 30
            fail()
            clock[0] += mqtt_client.CONNECT_FAIL_LOG_SECONDS
            fail()
        warnings = _connect_failure_warnings(logs.records)
        self.assertEqual(len(warnings), 2, logs.output)
        self.assertIn("Try again", warnings[0])

    def test_a_new_outage_after_a_connect_warns_at_once(self):
        client = _client()
        clock = [1000.0]

        def fail():
            try:
                raise OSError(-3, "Try again")
            except OSError:
                client._on_connect_fail(client._client, None)

        with mock.patch.object(
            mqtt_client, "time", _FastTime(lambda: clock[0])
        ), self.assertLogs(mqtt_client._LOGGER, logging.DEBUG) as logs:
            fail()
            clock[0] += 60
            client._on_connect(client._client, None, {}, 0)
            clock[0] += 60
            fail()
        self.assertEqual(len(_connect_failure_warnings(logs.records)), 2, logs.output)


class TestFirstConnectRetries(unittest.TestCase):
    def test_the_network_loop_starts_with_an_address_to_retry(self):
        """The refused connect above proves the retry; paho needs the address first."""
        client = mqtt_client.XPengMQTTClient(
            client_id="xmart:app:1:a", password="P1", server="broker.example:8885", user_id="1")
        with mock.patch.object(mqtt_client, "mqtt") as paho, \
                mock.patch.object(mqtt_client, "build_tls_context"), \
                mock.patch.object(mqtt_client, "time", _FastTime()):
            network = paho.Client.return_value
            network.loop_start.side_effect = lambda: client._on_connect(
                network, None, {}, 0 if network.connect_async.called else 5)
            client.connect()
        self.assertTrue(client.connected)
        network.connect_async.assert_called_once_with("broker.example", 8885, keepalive=60)


class TestWiring(rc.CarCase):
    async def test_an_accepted_connect_counts_as_a_credential_success(self):
        _, data, client = await self.start()
        data["refresh_state"].update(last_success_at=None, last_error="mint failed")
        client._on_connect(client._client, None, {}, 0)
        self.assertIsNone(data["refresh_state"]["last_success_at"], "left to the event loop")
        await asyncio.sleep(0)
        self.assertIsNotNone(data["refresh_state"]["last_success_at"])
        self.assertIsNone(data["refresh_state"]["last_error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
