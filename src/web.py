"""LocalAIR web service and dashboard."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta
import os
from pathlib import Path
import threading
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import (
    AppConfig,
    ClimatePeriod,
    ConfigError,
    database_path,
    load_config,
    save_config,
)
from .device import (
    ClimateDecision,
    CommandResult,
    ConnectionStatus,
    DeviceMonitor,
    DeviceReading,
    IR_COMMANDS,
    TuyaDevice,
    PIU14_CODES_PATH,
    decide_climate,
    local_ir_instruction,
    update_ac_state,
)
from .storage import RANGE_HOURS, LocalAirStore


STATIC_DIR = Path(__file__).resolve().parent / "static"
ICON_PATH = STATIC_DIR / "localair.png"


def _number(
    data: dict[str, Any],
    key: str,
    current,
    kind,
    label: str,
    field: str | None = None,
):
    value = data.get(key, current)
    try:
        return kind(value)
    except (TypeError, ValueError):
        raise ConfigError(
            f"{label} must be a number.", field or key
        ) from None


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


# Build the period list from submitted values. A submitted list replaces the
# saved one, and each period is complete in itself: fields left out take the
# defaults, never values from whichever saved period shared its position.
def _periods(data: dict[str, Any], current: AppConfig) -> tuple[ClimatePeriod, ...]:
    submitted = data.get("climate_periods")
    if submitted is None:
        return current.climate_periods
    if not isinstance(submitted, list) or not all(
        isinstance(period, dict) for period in submitted
    ):
        raise ConfigError("Periods must be a list.", "climate_periods")
    default = ClimatePeriod()
    periods = []
    for index, raw in enumerate(submitted):
        prefix = f"climate_periods.{index}"
        periods.append(
            ClimatePeriod(
                name=str(raw.get("name") or ""),
                enabled=_flag(raw.get("enabled", default.enabled)),
                start=str(raw.get("start", default.start)),
                end=str(raw.get("end", default.end)),
                turn_on_at=_number(
                    raw, "turn_on_at", default.turn_on_at, float,
                    "Turn-on temperature", f"{prefix}.turn_on_at",
                ),
                turn_off_at=_number(
                    raw, "turn_off_at", default.turn_off_at, float,
                    "Turn-off temperature", f"{prefix}.turn_off_at",
                ),
                aircon_temperature=_number(
                    raw, "aircon_temperature", default.aircon_temperature, int,
                    "AC temperature", f"{prefix}.aircon_temperature",
                ),
            )
        )
    return tuple(periods)


def _period_json(index: int, period: ClimatePeriod) -> dict[str, Any]:
    return {
        "index": index,
        "name": period.name,
        "label": period.label(index),
        "enabled": period.enabled,
        "start": period.start,
        "end": period.end,
        "turn_on_at": period.turn_on_at,
        "turn_off_at": period.turn_off_at,
        "aircon_temperature": period.aircon_temperature,
    }


def _validated(config: AppConfig) -> AppConfig:
    config = config.validated()
    # A config file may leave these blank, but Settings must not.
    if not config.ip_address:
        raise ConfigError("IP address is required.", "ip_address")
    if not config.device_id:
        raise ConfigError("Device ID is required.", "device_id")
    return config


class LocalAirService:
    """Runtime state shared by the device monitor and web requests."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        # Held across every read-current, build, save, assign sequence so
        # concurrent config changes never overwrite each other or reach disk
        # out of order. Always taken before self.lock.
        self.config_lock = threading.RLock()
        self.started_at = time.monotonic()
        self.config = load_config()
        self.store = LocalAirStore(
            database_path(), self.config.history_retention_days
        )
        self.latest_reading = DeviceReading(
            temperature_c=None,
            humidity_percent=None,
            timestamp=datetime.now().astimezone(),
            connection_status=ConnectionStatus.DISCONNECTED,
            error_message="Starting LocalAIR.",
        )
        self.last_result: CommandResult | None = None
        self.last_valid_reading: DeviceReading | None = None
        self.climate = ClimateDecision(
            "Disabled", "Automation is off.", None
        )
        # (command, time, AC temperature) of the last climate send.
        self.last_climate_attempt: tuple[str, float, int | None] | None = None
        self.climate_active = False
        # AC temperature the climate automation last commanded.
        self.climate_setpoint: int | None = None
        self.climate_shutdown_pending = False
        self.climate_event = threading.Event()
        self.stopping = False
        self.climate_thread = threading.Thread(
            target=self._climate_loop,
            name="localair-climate",
            daemon=True,
        )
        self.monitor = DeviceMonitor(self.config, self._on_reading)

    def start(self) -> None:
        self.monitor.start()
        self.climate_thread.start()
        self.monitor.refresh()

    def stop(self) -> None:
        self.stopping = True
        self.climate_event.set()
        self.climate_thread.join(timeout=3)
        self.monitor.stop()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            reading = self.latest_reading
            result = self.last_result
            config = self.config
            climate = self.climate
            last_valid = self.last_valid_reading
        local_ir_ready = bool(config.local_key and PIU14_CODES_PATH.is_file())
        return {
            "reading": {
                "temperature_c": reading.temperature_c,
                "humidity_percent": reading.humidity_percent,
                "timestamp": reading.timestamp.isoformat(timespec="seconds"),
                "status": reading.connection_status.value,
                "ok": reading.ok,
                "error_message": reading.error_message,
            },
            "last_valid": (
                {
                    "temperature_c": last_valid.temperature_c,
                    "humidity_percent": last_valid.humidity_percent,
                    "timestamp": last_valid.timestamp.isoformat(
                        timespec="seconds"
                    ),
                }
                if last_valid
                else None
            ),
            "ac_state": dict(config.ac_state),
            "climate": self._climate_snapshot(config, climate),
            "ir_commands": {
                name: local_ir_ready
                for name in sorted(IR_COMMANDS)
            },
            "last_result": asdict(result) if result else None,
            "events": self.store.recent_activity_events(30),
        }

    # The period list plus the period the dashboard should describe: the one
    # whose window is open now (even with cooling switched off), else the next
    # to start, else the first.
    @staticmethod
    def _climate_snapshot(
        config: AppConfig, climate: ClimateDecision
    ) -> dict[str, Any]:
        now = datetime.now().astimezone()
        periods = config.climate_periods
        current = config.active_period(now) or config.next_period(now)
        shown = current[0] if current else 0
        return {
            "enabled": config.climate_enabled,
            "status": climate.status,
            "detail": climate.detail,
            "active": climate.period is not None,
            "period": _period_json(shown, periods[shown]),
            "periods": [
                _period_json(index, period)
                for index, period in enumerate(periods)
            ],
        }

    def send_ir(self, command: str) -> CommandResult:
        if command not in IR_COMMANDS:
            raise ValueError("Unknown IR command.")
        with self.lock:
            config = self.config
        key_name, message = local_ir_instruction(command, config.ac_state)
        result = self.monitor.send_ir(key_name)
        if result.ok:
            result = CommandResult(True, message)
        self._on_result(result)
        if result.ok:
            # A manual command after the window ends takes over from the
            # pending end-of-schedule Off.
            with self.lock:
                self.climate_shutdown_pending = False
            self._on_ir(command, "localair")
        return result

    # Correct the assumed power state without sending a command.
    def sync_power(self, power: str) -> dict[str, str]:
        if power not in {"on", "off"}:
            raise ValueError("Power state must be on or off.")
        with self.config_lock:
            new_state = dict(self.config.ac_state)
            new_state["power"] = power
            self._save_state(new_state, "sync")
        return {"power": power}

    # Persist climate automation state and evaluate it immediately.
    def set_climate_enabled(self, enabled: bool) -> dict[str, bool]:
        with self.config_lock:
            config = replace(self.config, climate_enabled=enabled).validated()
            save_config(config)
            with self.lock:
                self.config = config
                # Enabling should confirm the AC state again.
                self.last_climate_attempt = None
        self.climate_event.set()
        return {"enabled": enabled}

    # Settings as shown on the Settings page; the local key is never returned.
    def settings(self) -> dict[str, Any]:
        with self.lock:
            config = self.config
        return {
            "ip_address": config.ip_address,
            "device_id": config.device_id,
            "local_key_saved": bool(config.local_key),
            "protocol_version": config.protocol_version,
            "poll_interval_seconds": config.poll_interval_seconds,
            "climate_enabled": config.climate_enabled,
            "climate_periods": [
                _period_json(index, period)
                for index, period in enumerate(config.climate_periods)
            ],
            "sensor_timeout_seconds": config.sensor_timeout_seconds,
            "server_host": config.server_host,
            "server_port": config.server_port,
            "history_retention_days": config.history_retention_days,
            # Values the container sets, which win over the saved ones.
            "env_overrides": {
                "server_host": os.environ.get("LOCALAIR_HOST"),
                "server_port": os.environ.get("LOCALAIR_PORT"),
            },
        }

    # Build a config from submitted connection fields, keeping the saved key
    # when the key field is blank.
    def _sensor_config(self, data: dict[str, Any]) -> AppConfig:
        with self.lock:
            current = self.config
        return replace(
            current,
            ip_address=str(data.get("ip_address", current.ip_address)),
            device_id=str(data.get("device_id", current.device_id)),
            local_key=str(data.get("local_key") or "").strip()
            or current.local_key,
            protocol_version=_number(
                data,
                "protocol_version",
                current.protocol_version,
                float,
                "Protocol version",
            ),
        )

    # Read the sensor with submitted connection details without saving them.
    def test_connection(self, data: dict[str, Any]) -> dict[str, Any]:
        config = _validated(self._sensor_config(data))
        with self.lock:
            current = self.config
            latest = self.latest_reading
        unchanged = (
            config.ip_address,
            config.device_id,
            config.local_key,
            config.protocol_version,
        ) == (
            current.ip_address,
            current.device_id,
            current.local_key,
            current.protocol_version,
        )
        # The live connection already reads these details, and many Tuya
        # devices accept only one local connection at a time.
        reading = latest if unchanged else TuyaDevice().get_status(config)
        return {
            "ok": reading.ok,
            "message": (
                "Connected."
                if reading.ok
                else reading.error_message or "Could not read the sensor."
            ),
            "temperature_c": reading.temperature_c,
            "humidity_percent": reading.humidity_percent,
        }

    def update_settings(self, data: dict[str, Any]) -> None:
        with self.config_lock:
            changed = self._update_settings(data)
        if changed:
            self.monitor.refresh()
        self.climate_event.set()

    # Returns whether the device connection settings changed.
    def _update_settings(self, data: dict[str, Any]) -> bool:
        # Built from the config as it is now, so the AC state is never stale.
        previous = self.config
        current = self._sensor_config(data)
        config = _validated(
            replace(
                current,
                poll_interval_seconds=_number(
                    data,
                    "poll_interval_seconds",
                    current.poll_interval_seconds,
                    int,
                    "Read interval",
                ),
                climate_enabled=_flag(
                    data.get("climate_enabled", current.climate_enabled)
                ),
                climate_periods=_periods(data, current),
                sensor_timeout_seconds=_number(
                    data,
                    "sensor_timeout_seconds",
                    current.sensor_timeout_seconds,
                    int,
                    "Sensor timeout",
                ),
                server_host=str(data.get("server_host", current.server_host)),
                server_port=_number(
                    data, "server_port", current.server_port, int, "Web port"
                ),
                history_retention_days=_number(
                    data,
                    "history_retention_days",
                    current.history_retention_days,
                    int,
                    "History",
                ),
            )
        )
        save_config(config)
        with self.lock:
            self.config = config
            self.store.retention_days = config.history_retention_days
        # Updating the monitor forces a device reconnect.
        connection = (
            "ip_address", "device_id", "local_key", "protocol_version",
            "poll_interval_seconds",
        )
        changed = any(
            getattr(previous, name) != getattr(config, name)
            for name in connection
        )
        if changed:
            self.monitor.update_config(config)
        return changed

    def _on_reading(self, reading: DeviceReading) -> None:
        with self.lock:
            self.latest_reading = reading
            if reading.ok:
                self.last_valid_reading = reading
        self.store.add_reading(reading)

    def _on_ir(
        self,
        command: str,
        source: str,
        event: str | None = None,
        climate_temperature: int | None = None,
    ) -> None:
        with self.config_lock:
            state = update_ac_state(self.config.ac_state, command)
            if command == "climate_on" and climate_temperature is not None:
                state["temperature"] = str(climate_temperature)
            event_command = command
            if command == "power":
                event_command = f"power_{state.get('power', 'unknown')}"
            elif command in {"temp_up", "temp_down"}:
                temperature = state.get("temperature", "unknown")
                event_command = f"temperature_{temperature}"
            event_command = event or event_command
            self.store.add_ir_event(source, event_command)
            self._save_state(state, f"ir:{command}")

    def _on_result(self, result: CommandResult) -> None:
        with self.lock:
            self.last_result = result

    # Evaluate schedule and sensor state every ten seconds or after settings change.
    def _climate_loop(self) -> None:
        while not self.stopping:
            try:
                self._evaluate_climate()
            except Exception as exc:
                self._on_result(
                    CommandResult(
                        False,
                        f"Climate control failed ({type(exc).__name__}).",
                    )
                )
            self.climate_event.wait(10)
            self.climate_event.clear()

    # Apply only state transitions and retry failed local commands after one minute.
    # When a period ends, send one Off and then leave the AC to manual control.
    # When the AC is cooling and the active period's AC temperature differs from
    # the one last commanded (a handover, or an edited period), resend On.
    def _evaluate_climate(self) -> None:
        now = datetime.now().astimezone()
        with self.lock:
            config = self.config
            reading = self.last_valid_reading
            power = config.ac_state.get("power", "off")
        decision = decide_climate(config, reading, power, now)
        # Right after a start there is no reading yet. Wait for the first one
        # rather than sending the fail-safe Off.
        if (
            reading is None
            and decision.desired_power is not None
            and time.monotonic() - self.started_at < config.sensor_timeout_seconds
        ):
            with self.lock:
                self.climate = ClimateDecision(
                    "Sensor unavailable",
                    "Waiting for the first reading.",
                    None,
                    decision.period,
                )
            return
        active = decision.desired_power is not None
        with self.lock:
            self.climate = decision
            if self.climate_active and not active and config.climate_enabled:
                self.climate_shutdown_pending = True
                self.last_climate_attempt = None
            elif active or not config.climate_enabled:
                self.climate_shutdown_pending = False
            self.climate_active = active
            shutdown = self.climate_shutdown_pending
            last_attempt = self.last_climate_attempt
            setpoint = self.climate_setpoint
        desired_power = "off" if shutdown else decision.desired_power
        if desired_power is None:
            return
        # Only an active period turns the AC on, so Off needs no temperature.
        aircon_temperature = (
            config.climate_periods[decision.period].aircon_temperature
            if decision.period is not None
            else None
        )

        command = f"climate_{desired_power}"
        first_confirmation = last_attempt is None
        stale_setpoint = (
            desired_power == "on"
            and power == "on"
            and setpoint is not None
            and setpoint != aircon_temperature
        )
        if (
            power == desired_power
            and not first_confirmation
            and not shutdown
            and not stale_setpoint
        ):
            return
        if last_attempt and last_attempt[0] == command:
            # A new AC temperature is a change, not a retry.
            if (
                last_attempt[2] == aircon_temperature
                and time.monotonic() - last_attempt[1] < 60
            ):
                return
        with self.lock:
            self.last_climate_attempt = (command, time.monotonic(), aircon_temperature)
        key_name, message = local_ir_instruction(
            command,
            config.ac_state,
            aircon_temperature,
        )
        result = self.monitor.send_ir(key_name)
        if result.ok:
            result = CommandResult(True, message)
        self._on_result(result)
        if result.ok:
            with self.lock:
                if shutdown:
                    self.climate_shutdown_pending = False
                self.climate_setpoint = (
                    aircon_temperature if desired_power == "on" else None
                )
            self._on_ir(
                command,
                "climate",
                "schedule_end" if shutdown else None,
                aircon_temperature,
            )

    def _save_state(self, state: dict[str, str], source: str) -> None:
        with self.config_lock:
            old_state = dict(self.config.ac_state)
            config = replace(self.config, ac_state=state)
            save_config(config)
            with self.lock:
                self.config = config
            self.store.add_state_events(source, old_state, state)


service: LocalAirService | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global service
    service = LocalAirService()
    service.start()
    try:
        yield
    finally:
        service.stop()


app = FastAPI(title="LocalAIR", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# Revalidate pages and scripts so an updated image is picked up immediately.
@app.middleware("http")
async def no_stale_pages(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path in {"/", "/settings"} or (
        path.startswith("/static/") and not path.startswith("/static/fonts/")
    ):
        response.headers["Cache-Control"] = "no-cache"
    return response


def get_service() -> LocalAirService:
    if service is None:
        raise HTTPException(status_code=503, detail="LocalAIR is starting.")
    return service


def _settings_error(exc: ConfigError) -> JSONResponse:
    return JSONResponse(
        {"detail": str(exc), "field": exc.field}, status_code=400
    )


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/settings")
def settings() -> FileResponse:
    return FileResponse(STATIC_DIR / "settings.html")


@app.get("/favicon.ico")
def favicon() -> FileResponse:
    return FileResponse(ICON_PATH, media_type="image/png")


@app.get("/localair.png")
def icon() -> FileResponse:
    return FileResponse(ICON_PATH, media_type="image/png")


@app.get("/api/settings")
def api_settings() -> JSONResponse:
    return JSONResponse(get_service().settings())


@app.post("/api/settings")
def api_save_settings(data: dict[str, Any]) -> JSONResponse:
    try:
        get_service().update_settings(data)
    except ConfigError as exc:
        return _settings_error(exc)
    return JSONResponse({"ok": True, "settings": get_service().settings()})


@app.post("/api/settings/test")
def api_test_settings(data: dict[str, Any]) -> JSONResponse:
    try:
        return JSONResponse(get_service().test_connection(data))
    except ConfigError as exc:
        return _settings_error(exc)


@app.get("/api/status")
def api_status() -> JSONResponse:
    return JSONResponse(get_service().snapshot())


@app.get("/api/history")
def api_history(range: str = "24h") -> JSONResponse:
    current = get_service()
    store = current.store
    now = datetime.now().astimezone()
    start = now - timedelta(hours=RANGE_HOURS.get(range, 24))
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    power = current.config.ac_state.get("power", "off")
    return JSONResponse(
        {
            "start": start.isoformat(timespec="seconds"),
            "end": now.isoformat(timespec="seconds"),
            "points": store.history(range),
            "ac_runs": store.power_runs(start, now, power),
            "today": {
                "start": midnight.isoformat(timespec="seconds"),
                "runs": store.power_runs(midnight, now, power),
            },
        }
    )


@app.post("/api/ir/{command}")
def api_ir(command: str) -> JSONResponse:
    try:
        result = get_service().send_ir(command)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return JSONResponse(asdict(result), status_code=200 if result.ok else 502)


@app.post("/api/sync/power/{power}")
# Set the assumed AC power state without sending a device command.
def api_set_power(power: str) -> JSONResponse:
    try:
        state = get_service().sync_power(power)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return JSONResponse({"ok": True, "state": state})


@app.post("/api/climate/{state}")
# Enable or disable automatic climate control from the dashboard.
def api_set_climate(state: str) -> JSONResponse:
    if state not in {"on", "off"}:
        raise HTTPException(status_code=400, detail="State must be on or off.")
    return JSONResponse(
        {"ok": True, **get_service().set_climate_enabled(state == "on")}
    )
