from __future__ import annotations

import tempfile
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
from src.device import CommandResult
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
