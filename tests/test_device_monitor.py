"""DeviceMonitor behaviour against fake tinytuya devices (no network)."""

from __future__ import annotations

import socket
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.config import AppConfig
from src.device import (
    DeviceMonitor,
    HEARTBEAT_SECONDS,
)


class FakeDevice:
    def __init__(self, frames=()) -> None:
        # Raw frames _receive() yields; when empty it behaves like a closed
        # connection.
        self.frames = list(frames)
        self.socket = None
        self.closed = 0
        self.heartbeats = 0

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
