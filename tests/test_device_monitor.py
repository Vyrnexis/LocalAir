"""DeviceMonitor behaviour against fake tinytuya devices (no network)."""

from __future__ import annotations

import socket
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.config import AppConfig
from src.device import (
    ConnectionStatus,
    DeviceMonitor,
    HEARTBEAT_SECONDS,
)

GOOD = {"dps": {"1": 215, "2": 48}}
ERR_904 = {"Error": "Unexpected Payload from Device", "Err": "904"}


class FakeDevice:
    def __init__(self, statuses=(), frames=()) -> None:
        self.statuses = list(statuses)
        # Raw frames _receive() yields; when empty it behaves like a closed
        # connection.
        self.frames = list(frames)
        self.socket = None
        self.raw_recv = []
        self.status_calls = 0
        self.closed = 0
        self.heartbeats = 0

    def status(self):
        self.status_calls += 1
        return self.statuses.pop(0)

    def close(self) -> None:
        self.closed += 1
        self.socket = None

    def heartbeat(self, nowait=True) -> None:
        self.heartbeats += 1

    def _receive(self):
        if not self.frames:
            raise ConnectionError("closed")
        return self.frames.pop(0)

    def _process_message(self, message):
        return message.decoded


class DeviceMonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.readings = []
        self.monitor = DeviceMonitor(AppConfig(), self.readings.append)

    def test_transient_904_is_retried_on_a_fresh_connection(self) -> None:
        device = FakeDevice([ERR_904, GOOD])
        with self.assertLogs("localair.device", "WARNING"):
            ok = self.monitor._poll_sensor(device)

        self.assertTrue(ok)
        self.assertEqual(device.closed, 1)
        self.assertEqual(len(self.readings), 1)
        self.assertIs(
            self.readings[0].connection_status, ConnectionStatus.CONNECTED
        )
        self.assertEqual(self.readings[0].temperature_c, 21.5)

    def test_none_status_is_transient(self) -> None:
        device = FakeDevice([None, GOOD])
        with self.assertLogs("localair.device", "WARNING"):
            self.assertTrue(self.monitor._poll_sensor(device))
        self.assertEqual(len(self.readings), 1)

    def test_two_failures_report_one_error_reading(self) -> None:
        device = FakeDevice([ERR_904, ERR_904])
        with self.assertLogs("localair.device", "WARNING"):
            ok = self.monitor._poll_sensor(device)

        self.assertFalse(ok)
        self.assertEqual(len(self.readings), 1)
        self.assertIs(self.readings[0].connection_status, ConnectionStatus.ERROR)
        self.assertEqual(device.status_calls, 2)

    def test_partial_dps_is_filled_from_cache(self) -> None:
        device = FakeDevice([GOOD, {"dps": {"201": "echo"}}])
        self.assertTrue(self.monitor._poll_sensor(device))
        self.assertTrue(self.monitor._poll_sensor(device))

        self.assertEqual(len(self.readings), 2)
        self.assertEqual(self.readings[1].temperature_c, 21.5)
        self.assertEqual(self.readings[1].humidity_percent, 48)

    def test_partial_dps_without_cache_is_an_error(self) -> None:
        device = FakeDevice([{"dps": {"1": 200}}])
        self.assertFalse(self.monitor._poll_sensor(device))

    def test_pushed_frame_while_idle_updates_cache(self) -> None:
        self.monitor._absorb({"dps": {"1": 230, "2": 40}})
        device = FakeDevice([{"dps": {"201": "echo"}}])
        self.assertTrue(self.monitor._poll_sensor(device))
        self.assertEqual(self.readings[0].temperature_c, 23.0)

    def test_heartbeat_is_sent_when_idle(self) -> None:
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        device = FakeDevice()
        device.socket = ours
        self.monitor._last_sent = time.monotonic() - HEARTBEAT_SECONDS - 1

        self.monitor._idle(device)

        self.assertEqual(device.heartbeats, 1)
        self.assertEqual(device.closed, 0)

    def test_empty_ack_keeps_the_connection(self) -> None:
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        ack = SimpleNamespace(payload=b"", decoded=None)
        device = FakeDevice(frames=[ack])
        device.socket = ours
        theirs.send(b"x")
        self.monitor._last_sent = time.monotonic()

        self.monitor._idle(device)

        self.assertEqual(device.closed, 0)

    def test_pushed_frame_updates_the_sensor_cache(self) -> None:
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        push = SimpleNamespace(payload=b"x", decoded={"dps": {"1": 230}})
        device = FakeDevice(frames=[push])
        device.socket = ours
        theirs.send(b"x")
        self.monitor._last_sent = time.monotonic()

        self.monitor._idle(device)

        self.assertEqual(device.closed, 0)
        self.assertEqual(self.monitor._dps.get("1"), 230)

    def test_no_heartbeat_before_interval(self) -> None:
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        device = FakeDevice()
        device.socket = ours
        self.monitor._last_sent = time.monotonic()

        self.monitor._idle(device)

        self.assertEqual(device.heartbeats, 0)

    def test_idle_without_socket_does_not_reconnect(self) -> None:
        device = FakeDevice()
        device.socket = None
        with patch.object(self.monitor.stop_event, "wait") as wait:
            self.monitor._idle(device)
        wait.assert_called_once_with(0.25)
        self.assertEqual(device.heartbeats, 0)


if __name__ == "__main__":
    unittest.main()
