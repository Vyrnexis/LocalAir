"""DeviceMonitor behaviour against fake tinytuya devices (no network)."""

from __future__ import annotations

import queue
import socket
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.config import AppConfig
from src.device import (
    CommandResult,
    ConnectionStatus,
    DeviceMonitor,
    HEARTBEAT_SECONDS,
)

GOOD = {"dps": {"1": 215, "2": 48}}
ERR_904 = {"Error": "Unexpected Payload from Device", "Err": "904"}


class FakeDevice:
    def __init__(self, statuses=(), set_value_result=None, frames=()) -> None:
        self.statuses = list(statuses)
        # Raw frames _receive() yields; when empty it behaves like a closed
        # connection.
        self.frames = list(frames)
        self.set_value_result = set_value_result
        self.socket = None
        self.raw_recv = []
        self.status_calls = 0
        self.closed = 0
        self.heartbeats = 0
        self.set_value_calls = []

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

    def set_value(self, index, value, nowait=False):
        self.set_value_calls.append((index, nowait))
        return self.set_value_result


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

    def test_ir_error_dict_fails_the_command(self) -> None:
        error = {"Error": "Network Error: Unable to Connect", "Err": "901"}
        device = FakeDevice(set_value_result=error)
        replies: queue.Queue = queue.Queue()
        self.monitor.actions.put(
            ("send", "Power Off", replies, time.monotonic() + 10)
        )
        self.monitor.actions.put(("stop", None, None, None))
        device.status = lambda: GOOD
        self._run_loop(device)

        result = replies.get_nowait()
        self.assertIsInstance(result, CommandResult)
        self.assertFalse(result.ok)
        # One retry on a fresh connection, then give up.
        self.assertEqual(len(device.set_value_calls), 2)
        self.assertGreaterEqual(device.closed, 1)

    def test_ir_success_is_reported(self) -> None:
        device = FakeDevice()
        device.status = lambda: GOOD
        replies: queue.Queue = queue.Queue()
        self.monitor.actions.put(
            ("send", "Power Off", replies, time.monotonic() + 10)
        )
        self.monitor.actions.put(("stop", None, None, None))
        self._run_loop(device)

        self.assertTrue(replies.get_nowait().ok)
        self.assertEqual(device.set_value_calls, [("201", True)])

    def test_expired_queued_send_is_skipped(self) -> None:
        device = FakeDevice()
        device.status = lambda: GOOD
        replies: queue.Queue = queue.Queue()
        self.monitor.actions.put(
            ("send", "Power Off", replies, time.monotonic() - 1)
        )
        self.monitor.actions.put(("stop", None, None, None))
        self._run_loop(device)

        self.assertEqual(device.set_value_calls, [])
        self.assertFalse(replies.get_nowait().ok)

    def test_half_closed_socket_is_reopened_before_ir_send(self) -> None:
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        device = FakeDevice()
        device.socket = ours
        theirs.send(b"x")  # readable, but _receive() finds the peer closed
        with patch("src.device.time.sleep"):
            self.monitor._send_local_ir(device, "Power Off")
        self.assertEqual(device.closed, 1)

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

    # Drive _connected_loop with the real device class, its I/O replaced by
    # the fake so IR encoding still runs for real.
    def _run_loop(self, device) -> None:
        from tinytuya.Contrib.IRRemoteControlDevice import (
            IRRemoteControlDevice as Real,
        )

        self.monitor.config = AppConfig(
            device_id="id", ip_address="192.0.2.1", local_key="k" * 16
        )
        patches = [
            patch.object(Real, name, lambda _self, *a, _n=name, **k: getattr(device, _n)(*a, **k))
            for name in (
                "status", "close", "heartbeat", "_receive",
                "_process_message", "set_value",
            )
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        with patch("src.device.time.sleep"):
            self.monitor._connected_loop()


if __name__ == "__main__":
    unittest.main()
