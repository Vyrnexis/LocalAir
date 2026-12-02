from __future__ import annotations

import tempfile
import time
import tomllib
import unittest
from datetime import datetime
from unittest.mock import Mock, patch

from src.config import (
    AppConfig,
    ClimatePeriod,
    _toml_string,
    load_config,
    save_config,
)
from src.device import CommandResult, ConnectionStatus, DeviceReading
from src.web import LocalAirService


class Harness:
    def __init__(self, test: unittest.TestCase, hour: int = 12, minute: int = 0):
        self.clock = [datetime(2026, 1, 1, hour, minute).astimezone()]
        clock = self.clock

        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock[0]

        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        env = patch.dict("os.environ", {"LOCALAIR_DATA": directory.name})
        env.start()
        test.addCleanup(env.stop)
        fake = patch("src.web.datetime", FakeDatetime)
        fake.start()
        test.addCleanup(fake.stop)

    def service(self, periods=None, power="off", temperature="24"):
        save_config(
            AppConfig(
                ip_address="192.0.2.10",
                device_id="test-device",
                local_key="not-a-real-key",
                climate_enabled=True,
                climate_periods=periods
                or (ClimatePeriod(start="10:00", end="16:00"),),
                ac_state={"power": power, "temperature": temperature},
            )
        )
        service = LocalAirService()
        self.sent: list[str] = []
        service.monitor = Mock()
        service.monitor.send_ir.side_effect = lambda key: (
            self.sent.append(key) or CommandResult(True, "sent")
        )
        return service

    def reading(self, service, temperature):
        service.last_valid_reading = DeviceReading(
            temperature, 40, self.clock[0], ConnectionStatus.CONNECTED
        )


class StartupTests(unittest.TestCase):
    def test_no_reading_waits_during_grace_period(self) -> None:
        h = Harness(self)
        service = h.service(power="on")
        service._evaluate_climate()
        self.assertEqual(h.sent, [])
        self.assertEqual(service.climate.status, "Sensor unavailable")
        self.assertEqual(service.climate.detail, "Waiting for the first reading.")
        self.assertEqual(service.config.ac_state["power"], "on")

    def test_no_reading_after_grace_period_sends_off(self) -> None:
        h = Harness(self)
        service = h.service(power="on")
        service.started_at = (
            time.monotonic() - service.config.sensor_timeout_seconds - 1
        )
        service._evaluate_climate()
        self.assertEqual(h.sent, ["Power Off"])


class SettingsRaceTests(unittest.TestCase):
    def test_settings_save_mid_period_sends_nothing(self) -> None:
        h = Harness(self)
        service = h.service()
        h.reading(service, 25.0)
        service._evaluate_climate()
        self.assertEqual(len(h.sent), 1)
        service.update_settings({"history_retention_days": 45})
        service._evaluate_climate()
        self.assertEqual(len(h.sent), 1)
        self.assertEqual(service.config.history_retention_days, 45)
        service.monitor.update_config.assert_not_called()

    def test_connection_change_updates_monitor(self) -> None:
        h = Harness(self)
        service = h.service()
        service.update_settings({"ip_address": "192.0.2.99"})
        service.monitor.update_config.assert_called_once()

    def test_editing_active_period_temperature_resends_on(self) -> None:
        h = Harness(self)
        service = h.service()
        h.reading(service, 25.0)
        service._evaluate_climate()
        self.assertEqual(h.sent, ["cold 16°C auto"])
        service.update_settings(
            {
                "climate_periods": [
                    {"start": "10:00", "end": "16:00", "aircon_temperature": 20}
                ]
            }
        )
        service._evaluate_climate()
        self.assertEqual(h.sent, ["cold 16°C auto", "cold 20°C auto"])
        self.assertEqual(service.config.ac_state["temperature"], "20")
        service._evaluate_climate()
        self.assertEqual(len(h.sent), 2)

    def test_manual_temperature_change_is_not_overridden(self) -> None:
        h = Harness(self)
        service = h.service()
        h.reading(service, 25.0)
        service._evaluate_climate()
        service.send_ir("temp_up")
        before = list(h.sent)
        service._evaluate_climate()
        self.assertEqual(h.sent, before)

    def test_update_settings_keeps_newer_ac_state(self) -> None:
        h = Harness(self)
        service = h.service()
        stale = dict(service.config.ac_state)
        service._save_state({"power": "on", "temperature": "18"}, "test")
        self.assertNotEqual(stale, service.config.ac_state)
        service.update_settings({"history_retention_days": 12})
        self.assertEqual(
            service.config.ac_state, {"power": "on", "temperature": "18"}
        )
        self.assertEqual(
            load_config().ac_state, {"power": "on", "temperature": "18"}
        )


class TomlStringTests(unittest.TestCase):
    def test_control_characters_round_trip(self) -> None:
        h = Harness(self)
        raw = "a\x01b\x7fc\td\be\ff\r\ng\"h\\i\x1f\x00"
        self.assertEqual(tomllib.loads(f"v = {_toml_string(raw)}")["v"], raw)
        # Through a saved config (names are normalised on load, so only
        # check that the file still parses).
        name = "a\x01b\x7fc"
        h.service(periods=(ClimatePeriod(name=name),))
        self.assertEqual(load_config().climate_periods[0].name, name)


if __name__ == "__main__":
    unittest.main()
