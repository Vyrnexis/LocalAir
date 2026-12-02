"""DeviceMonitor behaviour against fake tinytuya devices (no network)."""

from __future__ import annotations

import socket
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.config import AppConfig
from src.device import DeviceMonitor


class FakeDevice:
    def __init__(self, frames=()) -> None:
        # Raw frames _receive() yields; when empty it behaves like a closed
        # connection.
        self.frames = list(frames)
        self.socket = None
        self.closed = 0

    def close(self) -> None:
        self.closed += 1
        self.socket = None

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

    def test_empty_ack_keeps_the_connection(self) -> None:
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        ack = SimpleNamespace(payload=b"", decoded=None)
        device = FakeDevice(frames=[ack])
        device.socket = ours
        theirs.send(b"x")

        self.monitor._idle(device)

        self.assertEqual(device.closed, 0)

    def test_idle_without_socket_does_not_reconnect(self) -> None:
        device = FakeDevice()
        device.socket = None
        with patch.object(self.monitor.stop_event, "wait") as wait:
            self.monitor._idle(device)
        wait.assert_called_once_with(0.25)


if __name__ == "__main__":
    unittest.main()
