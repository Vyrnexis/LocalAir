"""Read the Tuya sensor and control the PIU14 over the local network."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from functools import lru_cache
import json
import logging
from pathlib import Path
import queue
import select
import threading
import time
from typing import Any

from .config import AppConfig


IR_COMMANDS = {
    "power",
    "temp_up",
    "temp_down",
}
PIU14_CODES_PATH = Path(__file__).with_name("piu14_ir_codes.json")
NOT_CONFIGURED = "Open Settings and enter the sensor's details."
log = logging.getLogger("localair.device")

# tinytuya errors that mean the connection (not the device) misbehaved.
TRANSIENT_ERRORS = {"901", "904", "905"}
SOCKET_TIMEOUT_SECONDS = 5
HEARTBEAT_SECONDS = 10.0
IR_SEND_TIMEOUT_SECONDS = 10.0
SENSOR_KEYS = ("1", "2")


def clamp_temperature(value: int) -> int:
    return min(30, max(16, value))


class ConnectionStatus(StrEnum):
    CONNECTED = "Connected"
    DISCONNECTED = "Disconnected"
    ERROR = "Error"


@dataclass(frozen=True, slots=True)
class DeviceReading:
    temperature_c: float | None
    humidity_percent: int | None
    timestamp: datetime
    connection_status: ConnectionStatus
    error_message: str | None = None

    @property
    def ok(self) -> bool:
        return self.connection_status is ConnectionStatus.CONNECTED


@dataclass(frozen=True, slots=True)
class CommandResult:
    ok: bool
    message: str


@dataclass(frozen=True, slots=True)
class ClimateDecision:
    status: str
    detail: str
    desired_power: str | None
    # Index of the active period, or None outside every period.
    period: int | None = None


# Decide the required AC state from the active period, sensor freshness, and
# hysteresis.
def decide_climate(
    config: AppConfig,
    reading: DeviceReading | None,
    power: str,
    now: datetime,
) -> ClimateDecision:
    if not config.climate_enabled:
        return ClimateDecision("Disabled", "Automation is off.", None)

    active = config.active_period(now)
    # Outside every period the AC is left to manual control; the service
    # sends one Off when a period ends.
    if active is None:
        upcoming = config.next_period(now)
        if upcoming is None:
            detail = "Every period is switched off. Manual control."
        else:
            index, period = upcoming
            detail = (
                f"{period.label(index)} starts at {period.start}. "
                "Manual control until then."
            )
        return ClimateDecision("Outside schedule", detail, None)

    index, period = active

    def decision(status: str, detail: str, desired: str) -> ClimateDecision:
        return ClimateDecision(status, detail, desired, index)

    if reading is None:
        return decision(
            "Sensor unavailable", "Waiting for a valid reading.", "off"
        )
    age = max(0.0, (now - reading.timestamp).total_seconds())
    if age > config.sensor_timeout_seconds:
        return decision(
            "Sensor unavailable",
            f"Last valid reading was {round(age)} seconds ago.",
            "off",
        )

    temperature = reading.temperature_c
    if temperature is None:
        return decision(
            "Sensor unavailable", "Waiting for a valid reading.", "off"
        )
    if temperature >= period.turn_on_at:
        return decision(
            "Cooling",
            f"Room is at or above {period.turn_on_at:g}°C.",
            "on",
        )
    if temperature <= period.turn_off_at:
        return decision(
            "Holding",
            f"Room reached {period.turn_off_at:g}°C or below.",
            "off",
        )
    return decision(
        "Cooling" if power == "on" else "Holding",
        f"Inside the {period.turn_off_at:g}–{period.turn_on_at:g}°C comfort band.",
        "on" if power == "on" else "off",
    )


def update_ac_state(state: dict[str, str], command: str) -> dict[str, str]:
    """Apply a transmitted command to the assumed AC state."""
    updated = dict(state)
    if command == "power":
        current = updated.get("power")
        if current in {"on", "off"}:
            updated["power"] = "off" if current == "on" else "on"
    elif command == "climate_on":
        updated["power"] = "on"
    elif command == "climate_off":
        updated["power"] = "off"
    elif command in {"temp_up", "temp_down"}:
        try:
            temperature = int(updated["temperature"])
        except (KeyError, ValueError):
            pass
        else:
            change = 1 if command == "temp_up" else -1
            updated["temperature"] = str(
                clamp_temperature(temperature + change)
            )
            updated["power"] = "on"
    return updated


# Select the complete-state PIU14 frame and success message for one action.
def local_ir_instruction(
    command: str,
    state: dict[str, str],
    climate_temperature: int | None = None,
) -> tuple[str, str]:
    if command == "climate_off" or (
        command == "power" and state.get("power") == "on"
    ):
        message = (
            "Climate control turned the AC off."
            if command == "climate_off"
            else "Power turned off."
        )
        return "Power Off", message

    if command == "climate_on":
        if climate_temperature is None:
            raise ValueError("Climate control needs an AC temperature.")
        temperature = climate_temperature
        message = f"Climate control cooling at {temperature}°C."
    else:
        try:
            temperature = int(state["temperature"])
        except (KeyError, ValueError):
            raise ValueError(
                "Sync the current temperature before controlling the AC."
            ) from None
        if command in {"temp_up", "temp_down"}:
            temperature += 1 if command == "temp_up" else -1
            temperature = clamp_temperature(temperature)
            message = f"Temperature set to {temperature}°C."
        elif command == "power":
            message = f"Power turned on at {temperature}°C."
        else:
            raise ValueError("Unknown IR command.")

    if not 16 <= temperature <= 30:
        raise ValueError("PIU14 temperature must be between 16°C and 30°C.")
    return f"cold {temperature}°C auto", message


@lru_cache(maxsize=1)
def _bundled_ir_codes() -> dict[str, Any]:
    return json.loads(PIU14_CODES_PATH.read_text(encoding="utf-8"))


# Load one bundled PIU14 code without exposing the raw signal in errors.
def load_local_ir_code(key_name: str) -> str:
    try:
        codes = _bundled_ir_codes()
        code = codes[key_name]
        if not isinstance(code, str) or not code or len(code) % 2:
            raise ValueError
        bytes.fromhex(code)
        return code
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise ValueError(f"Local IR code is unavailable for {key_name}.") from None


class TuyaDevice:
    """TinyTuya wrapper for reading the temperature/humidity device."""

    def get_status(self, config: AppConfig) -> DeviceReading:
        now = datetime.now().astimezone()
        if not config.sensor_configured:
            return self._failed_reading(
                now, ConnectionStatus.DISCONNECTED, NOT_CONFIGURED
            )

        try:
            import tinytuya

            device = tinytuya.Device(
                config.device_id, config.ip_address, config.local_key
            )
            device.set_version(config.protocol_version)
            device.set_socketTimeout(8)
            return self._parse_status(device.status(), now)
        except ImportError:
            return self._failed_reading(
                now,
                ConnectionStatus.ERROR,
                "TinyTuya is not installed.",
            )
        except (OSError, TimeoutError):
            return self._failed_reading(
                now,
                ConnectionStatus.DISCONNECTED,
                "Device did not respond. Check its address and network.",
            )
        except Exception as exc:
            return self._failed_reading(
                now,
                ConnectionStatus.ERROR,
                f"Could not read device ({type(exc).__name__}).",
            )

    @staticmethod
    def _parse_status(
        data: Any, timestamp: datetime
    ) -> DeviceReading:
        if data is None:
            return TuyaDevice._failed_reading(
                timestamp,
                ConnectionStatus.ERROR,
                "Device sent an empty response.",
            )
        if not isinstance(data, dict):
            return TuyaDevice._failed_reading(
                timestamp,
                ConnectionStatus.ERROR,
                "Device returned an error. Check its settings.",
            )
        if "Error" in data:
            return TuyaDevice._failed_reading(
                timestamp,
                ConnectionStatus.ERROR,
                TuyaDevice._tuya_error_message(data),
            )

        dps = data.get("dps")
        if not isinstance(dps, dict):
            return TuyaDevice._failed_reading(
                timestamp,
                ConnectionStatus.ERROR,
                "Device response did not contain sensor data.",
            )

        temperature_raw = dps.get("1", dps.get(1))
        humidity_raw = dps.get("2", dps.get(2))
        try:
            temperature = float(temperature_raw) / 10.0
            humidity = int(humidity_raw)
        except (TypeError, ValueError):
            return TuyaDevice._failed_reading(
                timestamp,
                ConnectionStatus.ERROR,
                "Device returned invalid sensor values.",
            )

        if not -50 <= temperature <= 100 or not 0 <= humidity <= 100:
            return TuyaDevice._failed_reading(
                timestamp,
                ConnectionStatus.ERROR,
                "Sensor values were outside the expected range.",
            )

        return DeviceReading(
            temperature_c=temperature,
            humidity_percent=humidity,
            timestamp=timestamp,
            connection_status=ConnectionStatus.CONNECTED,
        )

    @staticmethod
    def _failed_reading(
        timestamp: datetime,
        status: ConnectionStatus,
        message: str,
    ) -> DeviceReading:
        return DeviceReading(
            temperature_c=None,
            humidity_percent=None,
            timestamp=timestamp,
            connection_status=status,
            error_message=message,
        )

    @staticmethod
    def _tuya_error_message(data: dict[str, Any]) -> str:
        detail = data.get("Error") or data.get("Err") or data.get("error")
        if detail is None:
            return "Device error. Check settings."
        text = str(detail).strip()
        if not text:
            return "Device error. Check settings."

        lowered = text.lower()
        if "unexpected payload" in lowered:
            return "Unexpected device response."
        if "check device key or version" in lowered:
            return "Check device key or protocol version."
        if "device unreachable" in lowered or "unable to connect" in lowered:
            return "Device unreachable."

        if len(text) > 120:
            text = text[:117] + "..."
        return f"Device error: {text}"


class IRSendError(RuntimeError):
    """The device rejected or could not receive an IR frame."""


def _split_action(item: tuple) -> tuple:
    """Return (action, command, result_queue, deadline) for a queued item."""
    return (*item, None, None, None, None)[:4]


class DeviceMonitor:
    """Own the Tuya connection and serialize sensor polling and IR sends."""

    def __init__(self, config: AppConfig, on_reading) -> None:
        self.config = config
        self.on_reading = on_reading
        self.actions: queue.Queue[tuple] = queue.Queue()
        self.stop_event = threading.Event()
        self.thread = threading.Thread(
            target=self._run,
            name="localair-device",
            daemon=True,
        )
        self._reset_connection()

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.actions.put(("stop", None, None, None))
        self.thread.join(timeout=3)

    def update_config(self, config: AppConfig) -> None:
        self.config = config
        self.actions.put(("reconnect", None, None, None))

    def refresh(self) -> None:
        self.actions.put(("refresh", None, None, None))

    # Queue a learned IR frame on the monitor-owned device connection.
    def send_ir(self, key_name: str) -> CommandResult:
        result_queue: queue.Queue[CommandResult] = queue.Queue(maxsize=1)
        deadline = time.monotonic() + IR_SEND_TIMEOUT_SECONDS
        self.actions.put(("send", key_name, result_queue, deadline))
        try:
            return result_queue.get(timeout=IR_SEND_TIMEOUT_SECONDS)
        except queue.Empty:
            return CommandResult(False, "Local IR device did not respond.")

    # Forget everything tied to the previous TCP connection.
    def _reset_connection(self) -> None:
        self._opened_at = time.monotonic()
        self._last_sent: float | None = None
        self._last_recv: float | None = None
        self._dps: dict[str, Any] = {}

    def _close_device(self, device) -> None:
        try:
            device.close()
        except Exception:
            pass
        self._reset_connection()

    # Record a frame received outside a status call (async push or echo).
    def _absorb(self, frame: Any) -> None:
        if frame is None:
            return
        self._last_recv = time.monotonic()
        self._remember_dps(frame)

    def _remember_dps(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        dps = data.get("dps")
        if isinstance(dps, dict):
            for key in SENSOR_KEYS:
                if key in dps:
                    self._dps[key] = dps[key]
                elif int(key) in dps:
                    self._dps[key] = dps[int(key)]

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self._connected_loop()
            except Exception as exc:
                self.on_reading(
                    TuyaDevice._failed_reading(
                        datetime.now().astimezone(),
                        ConnectionStatus.DISCONNECTED,
                        f"Device connection failed ({type(exc).__name__}).",
                    )
                )
                self.stop_event.wait(3)

    # Without sensor details there is nothing to connect to; wait for Settings.
    def _wait_for_settings(self) -> None:
        self.on_reading(
            TuyaDevice._failed_reading(
                datetime.now().astimezone(),
                ConnectionStatus.DISCONNECTED,
                NOT_CONFIGURED,
            )
        )
        while not self.stop_event.is_set():
            action, _command, result_queue, _deadline = _split_action(
                self.actions.get()
            )
            if action in {"stop", "reconnect"}:
                return
            if result_queue:
                result_queue.put(CommandResult(False, NOT_CONFIGURED))

    def _connected_loop(self) -> None:
        from tinytuya.Contrib.IRRemoteControlDevice import (
            IRRemoteControlDevice,
        )

        config = self.config
        if not config.sensor_configured:
            self._wait_for_settings()
            return
        device = IRRemoteControlDevice(
            config.device_id,
            config.ip_address,
            config.local_key,
            version=config.protocol_version,
            control_type=1,
        )
        device.set_socketPersistent(True)
        device.set_socketTimeout(SOCKET_TIMEOUT_SECONDS)
        device.set_socketRetryLimit(2)
        device.set_socketRetryDelay(1)
        self._reset_connection()
        if not self._poll_sensor(device):
            self.stop_event.wait(3)
            return
        next_poll = time.monotonic() + config.poll_interval_seconds

        while not self.stop_event.is_set():
            try:
                item = self.actions.get_nowait()
            except queue.Empty:
                item = ()
            action, command, result_queue, deadline = _split_action(item)

            if action in {"stop", "reconnect"}:
                return
            if action == "refresh":
                next_poll = min(next_poll, time.monotonic() + 0.2)
            if action == "send" and command and result_queue:
                if deadline is not None and time.monotonic() > deadline:
                    # The caller already gave up; transmitting now would
                    # surprise the user with a late command.
                    log.warning("Skipped an expired queued IR command.")
                    result_queue.put(
                        CommandResult(False, "Local IR command timed out.")
                    )
                    continue
                try:
                    self._send_ir_verified(device, command)
                    result = CommandResult(True, "Local IR command sent.")
                except Exception as exc:
                    result = CommandResult(
                        False,
                        f"Could not send local IR command "
                        f"({type(exc).__name__}).",
                    )
                result_queue.put(result)
                continue
            if time.monotonic() >= next_poll:
                if not self._poll_sensor(device):
                    return
                next_poll = time.monotonic() + config.poll_interval_seconds
            else:
                self._idle(device)

    # Wait briefly for pushed frames and keep the connection alive.
    def _idle(self, device) -> None:
        sock = device.socket
        if sock is None:
            # Never reconnect from the idle loop; the next poll does that.
            self.stop_event.wait(0.25)
            return
        try:
            readable = select.select([sock], [], [], 0.25)[0]
        except (OSError, ValueError):
            self._close_device(device)
            return
        if readable:
            alive, frame = self._read_one_frame(device)
            if alive:
                self._absorb(frame)
            else:
                self._close_device(device)
            return
        last = (
            self._last_sent if self._last_sent is not None else self._opened_at
        )
        if time.monotonic() - last >= HEARTBEAT_SECONDS:
            device.heartbeat(nowait=True)
            self._last_sent = time.monotonic()

    # Read exactly one pending frame. device.receive() is not used here:
    # on an empty-payload ack (e.g. a heartbeat reply) it waits a full
    # socket timeout for another frame and then returns None.
    # Returns (connection still usable, decoded frame or None).
    @staticmethod
    def _read_one_frame(device) -> tuple[bool, Any]:
        try:
            message = device._receive()
        except Exception:
            # Peer closed the connection, reset it, or stalled mid-frame.
            return False, None
        if not message or not message.payload:
            return True, None
        frame = device._process_message(message)
        return not DeviceMonitor._is_error(frame), frame

    @staticmethod
    def _is_error(data: Any) -> bool:
        return isinstance(data, dict) and ("Err" in data or "Error" in data)

    @staticmethod
    def _is_transient(response: Any) -> bool:
        if response is None:
            return True
        return (
            isinstance(response, dict)
            and str(response.get("Err")) in TRANSIENT_ERRORS
        )

    def _log_transient(self, device, response: Any, was_open: bool) -> None:
        now = time.monotonic()

        def since(stamp: float | None) -> str:
            return "never" if stamp is None else f"{now - stamp:.1f}s"

        frames = []
        for frame in getattr(device, "raw_recv", None) or []:
            try:
                length = len(getattr(frame, "payload", b"") or b"")
                frames.append(
                    f"cmd={getattr(frame, 'cmd', None)} "
                    f"retcode={getattr(frame, 'retcode', None)} "
                    f"len={length}"
                )
            except Exception:
                frames.append("unreadable")
        err = response.get("Err") if isinstance(response, dict) else None
        log.warning(
            "Transient device error Err=%s connection_age=%.1fs "
            "since_sent=%s since_recv=%s socket_open=%s frames=[%s]",
            err if err is not None else "none",
            now - self._opened_at,
            since(self._last_sent),
            since(self._last_recv),
            was_open,
            "; ".join(frames),
        )

    # Read status, retrying once on a fresh connection after a transient error.
    def _status_with_retry(self, device) -> Any:
        was_open = getattr(device, "socket", None) is not None
        response = device.status()
        if not self._is_transient(response):
            self._last_sent = time.monotonic()
            return response
        self._log_transient(device, response, was_open)
        self._close_device(device)
        response = device.status()
        self._last_sent = time.monotonic()
        return response

    # Fill sensor keys a partial reply lacks from this connection's cache.
    def _complete_status(self, response: Any) -> Any:
        if not isinstance(response, dict) or self._is_error(response):
            return response
        dps = response.get("dps")
        if not isinstance(dps, dict):
            return response
        self._last_recv = time.monotonic()
        self._remember_dps(response)
        merged = dict(dps)
        for key in SENSOR_KEYS:
            if key not in merged and int(key) not in merged and key in self._dps:
                merged[key] = self._dps[key]
        return {**response, "dps": merged}

    def _poll_sensor(self, device) -> bool:
        response = self._complete_status(self._status_with_retry(device))
        reading = TuyaDevice._parse_status(
            response, datetime.now().astimezone()
        )
        self.on_reading(reading)
        return reading.ok

    # Send one IR frame, retrying once on a fresh connection.
    def _send_ir_verified(self, device, key_name: str) -> None:
        try:
            self._send_local_ir(device, key_name, self._absorb)
        except ValueError:
            raise
        except Exception as exc:
            log.warning(
                "IR send failed (%s); retrying on a fresh connection.",
                type(exc).__name__,
            )
            self._close_device(device)
            self._send_local_ir(device, key_name, self._absorb)
        self._last_sent = time.monotonic()

    # Convert and transmit one bundled complete-state PIU14 frame, raising if
    # the device reports an error.
    @staticmethod
    def _send_local_ir(device, key_name: str, on_frame=None) -> None:
        from tinytuya.Contrib.IRRemoteControlDevice import (
            IRRemoteControlDevice,
        )

        code = load_local_ir_code(key_name)
        signal = IRRemoteControlDevice.pulses_to_base64(
            IRRemoteControlDevice.hex_to_pulses(code)
        )
        command = {
            IRRemoteControlDevice.NSDP_CONTROL: "send_ir",
            IRRemoteControlDevice.NSDP_TYPE: 0,
            IRRemoteControlDevice.NSDP_HEAD: "",
            IRRemoteControlDevice.NSDP_KEY1: "1" + signal,
        }

        # Detect a connection the device has half-closed before sending.
        sock = device.socket
        if sock is not None and select.select([sock], [], [], 0)[0]:
            alive, frame = DeviceMonitor._read_one_frame(device)
            if on_frame is not None:
                on_frame(frame)
            if not alive:
                device.close()

        result = device.set_value(
            IRRemoteControlDevice.DP_SEND_IR,
            json.dumps(command),
            nowait=True,
        )
        if isinstance(result, dict) and "Err" in result:
            raise IRSendError(f"Device error {result.get('Err')}")
        time.sleep(0.5)
