"""DataUpdateCoordinator for Harvia Sauna."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
import base64
import binascii
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api_base import HarviaApiClientBase
from .api_factory import get_provider_from_entry_data
from .const import (
    API_PROVIDER_HARVIAIO,
    API_PROVIDER_MYHARVIA,
    COMBI_TEMP_RH_LIMIT,
    CONF_API_PROVIDER,
    CONF_START_GUARD,
    DEFAULT_START_GUARD,
    DEVICE_TYPE_SAUNA_SENSOR,
    START_VERIFY_DELAY_SEC,
    COOLDOWN_END_CONFIRM_COUNT,
    COOLDOWN_END_FIXED_TEMP,
    CONF_COOLDOWN_END_MODE,
    CONF_COOLDOWN_END_TEMP,
    CONF_COOLDOWN_HYSTERESIS,
    CONF_COOLDOWN_MAX_MINUTES,
    CONF_COOLDOWN_TEMP_SENSOR,
    CONF_EXT_SENSOR_FOR_MAX_TEMP,
    CONF_READY_FIXED_TEMP,
    CONF_READY_MODE,
    CONF_SESSION_END_MODE,
    COOLDOWN_EXT_SENSOR_GRACE_SEC,
    DEFAULT_COOLDOWN_HYSTERESIS,
    DEFAULT_COOLDOWN_END_MODE,
    DEFAULT_COOLDOWN_END_TEMP,
    DEFAULT_COOLDOWN_MAX_MINUTES,
    DEFAULT_EXT_SENSOR_FOR_MAX_TEMP,
    DEFAULT_READY_FIXED_TEMP,
    DEFAULT_READY_MODE,
    DEFAULT_SESSION_END_MODE,
    DOMAIN,
    EVENT_READY,
    EVENT_SESSION_END,
    EVENT_SESSION_START,
    READY_MODE_FIXED,
    READY_TREND_MIN_C_PER_MIN,
    REF_TREND_HISTORY_MAX,
    AUTH_FAILURES_BEFORE_REAUTH,
    POLL_FAILURES_BEFORE_UNAVAILABLE,
    SCHEDULE_WRITE_HOLD,
    STATE_RECHECK_DELAY,
    XENIO_TELEMETRY_STALE_ACTIVE,
    XENIO_TELEMETRY_STALE_IDLE,
    FENIX_DURATION_MIN,
    FENIX_DURATION_STEP,
    FENIX_SAUNA_STATUS_SCHEDULED,
    SCAN_INTERVAL_FALLBACK,
    WS_STOP_TIMEOUT,
    STATUS_BIT_DOOR,
    STATUS_BIT_HEAT_DEMAND,
    STATUS_BIT_REMOTE_ALLOWED,
    STATUS_BIT_TARGET_REACHED,
    STATUS_BITS_KNOWN,
    SESSION_END_COOLDOWN,
    SESSION_MIN_DURATION_SEC,
)
from .errors import (
    HarviaAuthError,
    HarviaConnectionError,
    HarviaLimitError,
    HarviaNotFoundError,
)

_LOGGER = logging.getLogger(__name__)

# Device is considered stale if no update received for this many seconds
DEVICE_STALE_TIMEOUT = 600  # 10 minutes

# Temperature trend: keep last N readings for rate calculation
TEMP_HISTORY_MAX = 10


def _is_start(payload: dict[str, Any]) -> bool:
    """Whether a command switches the heater on."""
    try:
        return int(payload.get("active", 0)) == 1
    except (TypeError, ValueError):
        return False


def decode_status_bits(value: str | int | None) -> dict[str, Any]:
    """Decode a Xenio statusCodes bit field into named flags (issue #6)."""
    try:
        v = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return {}
    out: dict[str, Any] = {name: bool(v >> bit & 1) for bit, name in STATUS_BITS_KNOWN.items()}
    out["unknown_bits"] = [b for b in range(32) if v >> b & 1 and b not in STATUS_BITS_KNOWN]
    out["raw_hex"] = hex(v)
    return out


def status_remote_allowed(value: str | int | None) -> bool | None:
    """Tell from Xenio statusCodes whether a remote start is allowed.

    Bit 3 is set while it is (discussion #21). Unknown only while no status
    has been read.
    """
    try:
        v = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return bool(v & STATUS_BIT_REMOTE_ALLOWED)


def decode_timed_start(b64: str | None) -> dict[str, Any] | None:
    """Decode the Xenio timedStart schedule (community-verified byte map).

    8 bytes: 0x01 | duration/15min | target °C | 0x00 | uint32 LE unix epoch
    of the READY time (the heater subtracts its own heatUpTime to ignite).
    All-zero = no schedule.
    """
    if not b64:
        return None
    try:
        raw = base64.b64decode(b64)
    except (ValueError, binascii.Error):
        return None
    if len(raw) != 8 or not any(raw):
        return None
    epoch = int.from_bytes(raw[4:8], "little")
    return {
        # Byte 0: app writes 0x01 when arming; disabling in the app keeps the
        # schedule bytes and (hypothesis under test) only clears this flag.
        "enabled": bool(raw[0]),
        "ready_at": datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(),
        "duration_min": raw[1] * 15,
        "target_temp": raw[2],
        "raw": raw.hex(),
    }


TIMED_START_CLEAR = "AAAAAAAAAAA="  # all-zero: no schedule


def encode_timed_start(
    enabled: bool, ready_at: datetime, duration_min: int, target_temp: int
) -> str:
    """Encode a Xenio timedStart schedule (inverse of decode_timed_start).

    duration is stored in 15-minute units (1..255), so odd durations like
    90 min are representable — unlike onTime, which the heater floors to
    whole hours. ready_at is the READY time; the heater ignites at
    ready_at - heatUpTime (verified to the second on a CX110).
    """
    if ready_at.tzinfo is None:
        raise ValueError("ready_at must be timezone-aware")
    units = max(1, min(255, int(round(duration_min / 15))))
    temp = max(40, min(110, int(target_temp)))
    epoch = int(ready_at.timestamp())
    raw = bytes([1 if enabled else 0, units, temp, 0]) + epoch.to_bytes(4, "little")
    return base64.b64encode(raw).decode()


def schedule_state(device: "HarviaDeviceData") -> tuple[datetime | None, dict[str, Any]]:
    """Return (ready_at if armed and in the future, attributes) for a device.

    Xenio does NOT clear a consumed one-shot schedule: after ignition the
    bytes stay with enabled=1 and a past ready_at (measured), so a past
    ready_at is treated as expired, never as planned. Fenix, by contrast,
    clears state["timer"] at ignition (measured, issue #9).
    """
    # Fenix keeps its schedule as ISO timestamps in state["timer"]; presence
    # means armed (there is no separate enable flag as on Xenio).
    timer = getattr(device, "timer", None) or {}
    ready_raw = timer.get("readyTime")
    if ready_raw:
        try:
            ready = datetime.fromisoformat(str(ready_raw).replace("Z", "+00:00"))
        except ValueError:
            return None, {"enabled": False, "expired": False}
        start_raw = timer.get("startTime")
        heat_up_min = None
        if start_raw:
            try:
                start = datetime.fromisoformat(str(start_raw).replace("Z", "+00:00"))
                heat_up_min = int((ready - start).total_seconds() // 60)
            except ValueError:
                start_raw = None
        expired = ready <= datetime.now(timezone.utc)
        return (
            None if expired else ready,
            {
                "enabled": True,
                "expired": expired,
                "ready_at": ready.isoformat(),
                "start_at": start_raw,
                "heat_up_min": heat_up_min,
                "source": "device_timer",
            },
        )

    dec = decode_timed_start(device.timed_start)
    if not dec:
        return None, {"enabled": False, "expired": False}
    ready = datetime.fromisoformat(dec["ready_at"])
    expired = ready <= datetime.now(timezone.utc)
    attrs = {
        "enabled": dec["enabled"],
        "expired": expired,
        "ready_at": dec["ready_at"],
        "duration_min": dec["duration_min"],
        "target_temp": dec["target_temp"],
    }
    return (ready if dec["enabled"] and not expired else None), attrs


@dataclass
class HarviaDeviceData:
    """Parsed data for a single Harvia device."""

    device_id: str = ""
    display_name: str = "Harvia Sauna"
    firmware_version: str | None = None
    # The type the cloud's device list gives the device ("Fenix",
    # "SaunaSensor"); None where the list names none.
    device_type: str | None = None

    # State
    active: bool = False
    lights_on: bool = False
    fan_on: bool = False
    steam_on: bool = False
    steam_enabled: bool = False
    aroma_enabled: bool = False
    aroma_level: int = 0
    auto_light: bool = False
    auto_fan: bool = False
    dehumidifier_enabled: bool = False

    # Temperatures
    target_temp: int | None = None
    current_temp: int | None = None
    target_rh: int = 0
    humidity: int = 0
    temp_unit: int = 0  # 0 = Celsius
    # Additional temperature sensors (Fenix-specific)
    main_sensor_temp: int | None = None  # From telemetry["mainSensorTemp"]
    ext_sensor_temp: int | None = None   # From telemetry["extSensorTemp"]
    panel_temp: int | None = None        # From telemetry["panelTemp"]

    # Timers
    heat_up_time: int = 0
    # Fenix live remaining ETA; Xenio heatUpTime is a scheduling duration.
    time_to_target_min: float | None = None
    _time_to_target_ts: float | None = None
    _time_to_target_context: tuple | None = None
    remaining_time: int = 0
    on_time: int = 360  # Default max time in minutes

    # Status
    status_codes: str | None = None
    timed_start: str | None = None   # raw base64 Xenio schedule (8 bytes)
    # Schedules replaced by a recent write, ignored until the time below
    _timed_start_replaced: set[str | None] = field(default_factory=set)
    _timed_start_hold_until: float = 0.0
    # None = no door data ever received (entity shows "unknown" instead of
    # a misleading "closed" on providers that don't deliver door status yet)
    door_open: bool | None = None
    heat_on: bool = False

    # Telemetry
    wifi_rssi: int | None = None
    timestamp: str | None = None
    # Sauna sensor only (#18), from its measurement feed
    battery_voltage: float | None = None
    target_reached: bool | None = None
    reported_time_to_target: float | None = None

    # Relay counters (for diagnostics)
    ph1_relay_counter: int = 0
    ph2_relay_counter: int = 0
    ph3_relay_counter: int = 0
    ph1_relay_counter_lt: int = 0
    ph2_relay_counter_lt: int = 0
    ph3_relay_counter_lt: int = 0

    # Steam counters
    steam_on_counter: int = 0
    steam_on_counter_lt: int = 0
    heat_on_counter: int = 0
    heat_on_counter_lt: int = 0

    # Power / Energy (calculated)
    heater_power: int = 10800  # Nennleistung in Watt (wird aus Config überschrieben)
    heater_power_actual: int = 0  # Dynamic power from telemetry["heaterPower"]
    energy_kwh: float = 0.0  # Kumulierter Energieverbrauch in kWh
    _energy_ts: float | None = None  # monotonic time of the last energy step
    _energy_power_w: int = 0  # estimated draw since _energy_ts
    _last_update: float = 0.0  # monotonic timestamp of last data received
    # Fenix: connectionState.connected (`cloudConnected`); Xenio: boolean `online`
    # in getDeviceState / onStateUpdated; None = not reported.
    # See HarviaSaunaCoordinator.is_device_offline.
    cloud_connected: bool | None = None
    _device_frame_ts: float | None = None  # monotonic time a new frame was last seen

    # Session tracking
    _session_active: bool = False
    _session_start_time: float | None = None
    _session_max_temp: float = 0.0
    # Ready detection (v2.7.0): latched once per session
    ready: bool = False
    # Time-to-ready estimation from the reference temp trend
    ref_trend: float | None = None          # °C/min from reference sensor
    time_to_ready_min: float | None = None  # minutes, None = unknown
    ready_at: Any = None                    # datetime | None
    _ref_temp_history: deque = field(
        default_factory=lambda: deque(maxlen=REF_TREND_HISTORY_MAX)
    )
    # Ambilight enable flag (driven by the integration's switch entity,
    # restored via RestoreEntity in switch.py)
    ambilight_enabled: bool = True

    # Cooldown phase (session_end_mode = "cooldown"): after heater-off the
    # session keeps running until temperature drops below the frozen target
    _cooldown_active: bool = False
    _cooldown_started: float | None = None
    _frozen_target_temp: float | None = None
    _cooldown_below_count: int = 0  # consecutive readings below end threshold
    _cooldown_last_reading: Any = None  # which reference reading was counted last
    _ext_sensor_last_valid: float | None = None  # monotonic ts of last valid ext reading
    # External reference sensor gone (unknown/unavailable/unparseable): since
    # when, whether callers should still hold (within the grace period), and
    # whether the fallback to the internal sensor was logged.
    _ext_sensor_invalid_since: float | None = None
    _ext_sensor_holding: bool = False
    _ext_sensor_fallback_logged: bool = False
    last_session_duration: float = 0.0  # Minuten
    last_session_max_temp: float = 0.0  # °C
    sessions_today: int = 0
    _sessions_today_date: str = ""  # ISO date string for reset

    # Statistics (v2.8.0) — restored via RestoreEntity in sensor.py
    last_session_kwh: float | None = None      # energy delta of last session
    _session_start_kwh: float | None = None    # energy_kwh snapshot at start
    sessions_week: int = 0                      # reset Monday (ISO week)
    _sessions_week_anchor: str = ""             # ISO "year-week" string
    record_max_temp: float | None = None        # hottest session ever (°C)
    record_duration_min: float | None = None    # longest session ever (min)
    total_sessions_local: int = 0               # sessions counted locally

    # Usage statistics (lifetime totals) - Fenix-specific
    total_sessions: int = 0  # From telemetry["totalSessions"]
    total_bathing_hours: int = 0  # From telemetry["totalBathingHours"]
    total_hours: int = 0  # From telemetry["totalHours"]

    # Diagnostic timers - Fenix-specific
    after_heat_time: int = 0  # From telemetry["afterHeatTime"]
    ontime_lt: int = 0  # From telemetry["ontimeLT"]

    # Safety and control status - Fenix-specific
    safety_relay: bool = False  # From telemetry["safetyRelay"]
    # door_safety_state: bool = False  # From telemetry["doorSafetyState"] - may duplicate door_open
    active_profile: int = 0  # From state["activeProfile"] (0-3)
    # From state["profiles"]: {"0": {"name": ..., "targetTemp": ..., ...}, ...}
    # Fenix only; the panel owns these, Home Assistant can only select one.
    profiles: dict[str, Any] = field(default_factory=dict)
    # From state["timer"] (Fenix): {"startTime": ISO-Z, "readyTime": ISO-Z}.
    # Empty dict = no schedule. The panel derives startTime from readyTime,
    # so their difference is its own heat-up estimate (measured 33-35 min) —
    # useful because Fenix reports heat_up_time: 0.
    timer: dict[str, Any] = field(default_factory=dict)
    sauna_status: int = 0  # From state["saunaStatus"]
    # Fenix target sources (issue #11): the state's targetTemp is stale in
    # every state; telemetry carries the live session target while heating,
    # the active profile the real one while off. See _resolve_fenix_targets.
    _telemetry_target_temp: float | None = None
    _telemetry_target_rh: float | None = None
    _telemetry_target_ts: float | None = None
    _heating_since: float | None = None  # monotonic time the heater came on
    # Telemetry says heating while the state says off (#14): since when, and
    # when the state was last re-read because of it. See _maybe_recheck_state.
    _heat_without_active_since: float | None = None
    _state_recheck_ts: float | None = None
    _state_seq: int = 0  # counts state pushes; a poll must not undo a newer one
    remote_allowed: bool = False  # From state["remoteAllowed"]
    # Whether the controller ever reported remoteAllowed. The start guard
    # must not treat the default above as "not allowed".
    _remote_allowed_seen: bool = False
    demo_mode: bool = False  # From state["demoMode"]
    screen_lock: bool = False  # From state["screenLock"]["on"]

    # Temperature trend (°C/min)
    _temp_history: deque = field(
        default_factory=lambda: deque(maxlen=TEMP_HISTORY_MAX)
    )
    temp_trend: float | None = None  # °C/min

    @property
    def is_sensor(self) -> bool:
        """Whether this is a sauna sensor: it measures and switches nothing."""
        return self.device_type == DEVICE_TYPE_SAUNA_SENSOR


@dataclass
class SessionOptions:
    """Parsed session/cooldown options from the config entry."""

    end_mode: str = DEFAULT_SESSION_END_MODE
    ext_sensor: str | None = None
    hysteresis_c: float = DEFAULT_COOLDOWN_HYSTERESIS
    cooldown_end_mode: str = DEFAULT_COOLDOWN_END_MODE
    cooldown_end_temp: float = DEFAULT_COOLDOWN_END_TEMP
    max_cooldown_sec: float = DEFAULT_COOLDOWN_MAX_MINUTES * 60
    ext_sensor_for_max_temp: bool = DEFAULT_EXT_SENSOR_FOR_MAX_TEMP
    ready_mode: str = DEFAULT_READY_MODE
    ready_fixed_temp: float = DEFAULT_READY_FIXED_TEMP


def parse_session_options(options: dict[str, Any]) -> SessionOptions:
    """Build SessionOptions from config entry options."""
    return SessionOptions(
        end_mode=options.get(CONF_SESSION_END_MODE, DEFAULT_SESSION_END_MODE),
        ext_sensor=options.get(CONF_COOLDOWN_TEMP_SENSOR) or None,
        hysteresis_c=float(
            options.get(CONF_COOLDOWN_HYSTERESIS, DEFAULT_COOLDOWN_HYSTERESIS)
        ),
        cooldown_end_mode=options.get(
            CONF_COOLDOWN_END_MODE, DEFAULT_COOLDOWN_END_MODE
        ),
        cooldown_end_temp=float(
            options.get(CONF_COOLDOWN_END_TEMP, DEFAULT_COOLDOWN_END_TEMP)
        ),
        max_cooldown_sec=float(
            options.get(CONF_COOLDOWN_MAX_MINUTES, DEFAULT_COOLDOWN_MAX_MINUTES)
        )
        * 60,
        ext_sensor_for_max_temp=bool(
            options.get(
                CONF_EXT_SENSOR_FOR_MAX_TEMP, DEFAULT_EXT_SENSOR_FOR_MAX_TEMP
            )
        ),
        ready_mode=options.get(CONF_READY_MODE, DEFAULT_READY_MODE),
        ready_fixed_temp=float(
            options.get(CONF_READY_FIXED_TEMP, DEFAULT_READY_FIXED_TEMP)
        ),
    )


@dataclass
class HarviaSaunaData:
    """Container for all Harvia data."""

    devices: dict[str, HarviaDeviceData] = field(default_factory=dict)
    available: bool = True

    @property
    def controllers(self) -> dict[str, HarviaDeviceData]:
        """The devices that run a heater, in the order of the device list."""
        return {i: d for i, d in self.devices.items() if not d.is_sensor}

    @property
    def sensors(self) -> dict[str, HarviaDeviceData]:
        """The sauna sensors, which only measure (#18)."""
        return {i: d for i, d in self.devices.items() if d.is_sensor}


class HarviaSaunaCoordinator(DataUpdateCoordinator[HarviaSaunaData]):
    """Coordinator for Harvia Sauna data.

    Uses WebSocket push for real-time updates with a fallback
    polling interval for resilience.
    """

    # Optional sub-controllers, attached in __init__.py during setup
    ambilight: Any = None
    heating_model: Any = None
    preheat: Any = None

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        api: HarviaApiClientBase,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            # Fallback polling - WebSocket is primary
            update_interval=timedelta(seconds=SCAN_INTERVAL_FALLBACK),
        )
        self.api = api
        self._auth_failures = 0  # consecutive auth failures (see _async_update_data)
        self._poll_failures = 0  # consecutive failed polls (see _keep_last_data)
        self._state_rechecks = 0  # state re-reads (see _maybe_recheck_state)
        # Devices on the account without a cabin state (_async_note_unreadable)
        self.unreadable_devices: dict[str, dict[str, Any]] = {}
        self._reload_scheduled = False
        # Raw payloads for diagnostics, fed by BOTH the poll and the push path.
        # Recording only in the poll path made exports freeze on active
        # devices: pushes used to call async_set_updated_data(), which resets
        # the poll timer, so a device pushing more often than the scan interval
        # was never polled and its raw payload never refreshed (issue #9).
        self.raw_payloads: dict[str, dict[str, Any]] = {
            "last_state": {},
            "last_telemetry": {},
        }
        self.session_options = parse_session_options(dict(config_entry.options))
        self._ext_sensor_unsub = None
        self._start_verify_unsub = None  # see _schedule_start_verify
        self._schedule_verify_unsub = None  # see _apply_schedule_write_locally

    async def async_setup(self) -> None:
        """Set up real-time push updates if supported by the provider."""
        await self.api.async_start_push_updates(self._async_handle_ws_update)

        # With an external reference sensor configured, ready detection,
        # time-to-ready and the cooldown session end are all driven by that
        # sensor — listen to its updates so they react even when no Harvia
        # WS/poll update arrives at that moment.
        opts = self.session_options
        if opts.ext_sensor:
            self._ext_sensor_unsub = async_track_state_change_event(
                self.hass, [opts.ext_sensor], self._async_ext_sensor_changed
            )

    async def _async_ext_sensor_changed(self, event) -> None:
        """Re-evaluate session tracking when the external temp sensor updates."""
        if not self.data:
            return
        updated = False
        for device in self.data.devices.values():
            if device._session_active or device._cooldown_active:
                self._run_session_tracking(device)
                updated = True
        if updated:
            # async_update_listeners(), not async_set_updated_data(): the
            # latter also resets the fallback poll timer, and a reference
            # sensor that ticks every minute (BLE H&T) then kept the 5-minute
            # poll from ever running during cooldown. The device stamp was
            # refreshed only by its own pushes - every ~15 min when idle - so
            # 10 min after each push the device counted as stale and every
            # entity flipped to unavailable until the next push (measured
            # 2026-09-26, three 4.5-minute outages 15 minutes apart).
            self.async_update_listeners()

    def _ext_reading_id(self) -> Any:
        """Identify the reference sensor's current reading.

        Session tracking runs from the sensor listener, every push and every
        poll, so one reading is evaluated several times. The cooldown flicker
        guard must count readings, not evaluations. last_reported changes on
        every report, even one repeating the previous value.
        """
        state = self.hass.states.get(self.session_options.ext_sensor or "")
        if state is None:
            return None
        return getattr(state, "last_reported", None) or state.last_updated

    def _apply_reported_state(
        self,
        device_id: str,
        device: HarviaDeviceData,
        state: dict[str, Any],
        accumulate_energy: bool = True,
    ) -> None:
        """Apply a state from the cloud and tell the preheat if the heater is on."""
        _apply_state_data(device, state, accumulate_energy=accumulate_energy)
        if "active" in state and device.active:
            self._note_start_answered(device_id)

    def _note_start_answered(self, device_id: str) -> None:
        # Not there yet during the first refresh
        preheat = getattr(self, "preheat", None)
        if preheat is not None:
            preheat.async_start_answered(device_id)

    def _run_session_tracking(self, device: HarviaDeviceData) -> None:
        """Run session tracking with current options and external sensor."""
        ext_temp = self._get_external_temp_c(device)
        # External sensor briefly gone: decisions that depend on the reference
        # temperature wait instead of switching to the internal sensor.
        hold = device._ext_sensor_holding
        was_active = device._session_active
        _update_session_tracking(
            self.hass, device, self.session_options, ext_temp,
            reading_id=self._ext_reading_id() if ext_temp is not None else None,
            ref_hold=hold,
        )
        if not hold:
            _update_ready_state(self.hass, device, self.session_options, ext_temp)
            _update_ref_trend_and_eta(device, self.session_options, ext_temp)

        # Feed the heating model (v2.8.0). Learn only while the session is
        # active (not during cooldown — heater is off there).
        model = getattr(self, "heating_model", None)
        if model is not None:
            if device._session_active and not was_active:
                model.reset_recording()  # fresh heat-up
            ref_temp = ext_temp if ext_temp is not None else device.current_temp
            if device._session_active and ref_temp is not None and not hold:
                model.add_sample(
                    float(ref_temp),
                    heating=bool(device.active),
                    door_open=device.door_open,
                    target_temp=device.target_temp,
                )
            elif was_active and not device._session_active:
                # Session just ended — persist what was learned
                if model.finish_recording():
                    self.hass.async_create_background_task(
                        model.async_save(), "harvia_heating_model_save"
                    )

    def _get_external_temp_c(self, device: HarviaDeviceData) -> float | None:
        """Read the configured external temp sensor, normalized to °C.

        Returns None if no sensor is configured, or if it is unknown,
        unavailable or unparseable. In the latter case device.
        _ext_sensor_holding tells callers what None means: True during the
        first COOLDOWN_EXT_SENSOR_GRACE_SEC of the gap - hold the decision,
        a BLE sensor usually comes back - and False after that, when they
        fall back to the internal Harvia sensor. Up to 2.11.0b5 the grace
        period only gated a log line and every caller switched to the
        internal sensor at once, so one BLE gap could end a cooldown on the
        internal reading or reset its confirmation count.
        """
        opts = self.session_options
        if not opts.ext_sensor:
            device._ext_sensor_holding = False
            return None
        state = self.hass.states.get(opts.ext_sensor)
        now = time.monotonic()
        value: float | None = None
        if state is not None and state.state not in ("unknown", "unavailable"):
            try:
                value = float(state.state)
            except (ValueError, TypeError):
                value = None
        if value is None:
            if device._ext_sensor_invalid_since is None:
                device._ext_sensor_invalid_since = now
            gone = now - device._ext_sensor_invalid_since
            device._ext_sensor_holding = gone <= COOLDOWN_EXT_SENSOR_GRACE_SEC
            if not device._ext_sensor_holding and not device._ext_sensor_fallback_logged:
                device._ext_sensor_fallback_logged = True
                _LOGGER.warning(
                    "External reference sensor %s unavailable for >%ds — "
                    "falling back to the internal Harvia sensor",
                    opts.ext_sensor,
                    COOLDOWN_EXT_SENSOR_GRACE_SEC,
                )
            return None
        unit = state.attributes.get("unit_of_measurement", "")
        if unit in ("°F", "F"):
            value = (value - 32.0) * 5.0 / 9.0
        if device._ext_sensor_fallback_logged:
            _LOGGER.info("External reference sensor %s is back", opts.ext_sensor)
        device._ext_sensor_last_valid = now
        device._ext_sensor_invalid_since = None
        device._ext_sensor_holding = False
        device._ext_sensor_fallback_logged = False
        return value

    async def async_shutdown(self) -> None:
        """Stop polling, the sensor listener and the push connections."""
        # The base class cancels the poll timer and debouncer here, and
        # registers this very method as the entry's unload callback - an
        # override that skips it kept the old coordinator polling after an
        # unload (and during a hung one: entities came back at 18:01 while
        # the entry was still "unloading", 2026-09-26).
        await super().async_shutdown()
        if self._ext_sensor_unsub is not None:
            self._ext_sensor_unsub()
            self._ext_sensor_unsub = None
        if self._start_verify_unsub is not None:
            self._start_verify_unsub()
            self._start_verify_unsub = None
        if self._schedule_verify_unsub is not None:
            self._schedule_verify_unsub()
            self._schedule_verify_unsub = None
        # Bounded: an unload that waits on a dead socket never finishes, and
        # Home Assistant has no timeout of its own for it.
        try:
            # Inner steps take at most one send timeout (all connections in
            # parallel) plus one for the run loops; this is the backstop.
            async with asyncio.timeout(WS_STOP_TIMEOUT * 3):
                await self.api.async_stop_push_updates()
        except TimeoutError:
            _LOGGER.warning(
                "Push connections did not stop within %ds; unloading anyway",
                WS_STOP_TIMEOUT * 3,
            )

    @property
    def websocket_connected(self) -> bool:
        """Return True if any push connection is active."""
        return self.api.push_connected

    @property
    def websocket_connections_info(self) -> list[dict[str, Any]]:
        """Return info about all push connections."""
        return self.api.push_connections_info

    async def _async_update_data(self) -> HarviaSaunaData:
        """Fetch data via REST API (fallback polling)."""
        _LOGGER.debug("Polling: fetching data from REST APIs")
        try:
            device_list = await self.api.async_get_devices()
            data = HarviaSaunaData()

            for device_entry in device_list:
                device_id = device_entry["device_id"]

                # A state push arriving while the poll awaits its requests is
                # newer than the snapshot fetched here (see _state_seq).
                previous = self.data.devices.get(device_id) if self.data else None
                seq_before = previous._state_seq if previous else None

                device_type = _listed_device_type(device_entry)
                is_sensor = device_type == DEVICE_TYPE_SAUNA_SENSOR
                telemetry_read = True

                # Fetch both state and latest telemetry
                try:
                    state = await self.api.async_get_device_state(device_id)
                    try:
                        telemetry = await self.api.async_get_latest_device_data(
                            device_id
                        )
                    except HarviaNotFoundError:
                        if not is_sensor:
                            raise
                        # A sauna sensor has no latest data before its first
                        # measurement: in #18 the state was there and this
                        # was 404. It is added all the same and stays
                        # unavailable until it sends something.
                        telemetry, telemetry_read = {}, False
                except HarviaNotFoundError as err:
                    if previous is not None:
                        if not is_sensor:
                            raise  # read before: an outage like any other
                        # Nobody has seen what the cloud answers for a
                        # sensor that sleeps. Whatever it is, it must not
                        # fail the poll of a heater next to it: the sensor
                        # keeps what it had and turns unavailable by age.
                        _LOGGER.debug(
                            "Sauna sensor %s could not be read, keeping its "
                            "last data: %s", device_id, err,
                        )
                        data.devices[device_id] = previous
                        continue
                    await self._async_note_unreadable(device_entry, err)
                    continue
                was_unreadable = (
                    self.unreadable_devices.pop(device_id, None) is not None
                )
                # A sauna sensor that turns up after the setup, for example
                # one paired while Home Assistant runs
                new_sensor = is_sensor and previous is None and self.data is not None
                if was_unreadable or new_sensor:
                    # Its entities were never created; only a reload adds them.
                    _LOGGER.info(
                        "%s can be read now - reloading to add it", device_id
                    )
                    if not self._reload_scheduled:
                        self._reload_scheduled = True
                        self.hass.config_entries.async_schedule_reload(
                            self.config_entry.entry_id
                        )

                # Preserve session data from previous cycle
                if (
                    self.data
                    and device_id in self.data.devices
                ):
                    device_data = self.data.devices[device_id]
                else:
                    device_data = HarviaDeviceData(device_id=device_id)
                if device_type is not None:
                    device_data.device_type = device_type

                raw_state = getattr(self.api, "last_raw_state", {}) or {}
                raw_tele = getattr(self.api, "last_raw_telemetry", {}) or {}
                if device_id in raw_state:
                    self._record_raw("last_state", device_id, raw_state[device_id], "poll")
                if telemetry_read and device_id in raw_tele:
                    self._record_raw("last_telemetry", device_id, raw_tele[device_id], "poll")

                if seq_before is None or device_data._state_seq == seq_before:
                    polled_connected = _extract_cloud_connected(state)
                    if polled_connected is not None:
                        device_data.cloud_connected = polled_connected

                if _is_newer_telemetry(
                    telemetry.get("timestamp"), device_data.timestamp
                ):
                    # The device sent a frame since the last one seen
                    device_data._device_frame_ts = time.monotonic()
                elif (
                    device_data._device_frame_ts is None
                    and self._is_xenio
                    and device_data.cloud_connected is None
                    and telemetry.get("timestamp") is not None
                ):
                    # First poll for Xenio when `online` is not reported:
                    # seed frame age from the cloud timestamp so a device that
                    # was already offline before startup is flagged at once.
                    ts_epoch = _parse_telemetry_timestamp(telemetry.get("timestamp"))
                    if ts_epoch is not None:
                        age = max(0.0, time.time() - ts_epoch)
                        device_data._device_frame_ts = time.monotonic() - age

                is_offline = self._is_device_data_offline(device_data)
                if is_offline:
                    device_data._energy_ts = None

                if seq_before is None or device_data._state_seq == seq_before:
                    self._apply_reported_state(
                        device_id, device_data, state,
                        accumulate_energy=not is_offline,
                    )
                else:
                    _LOGGER.debug(
                        "Poll: a state push arrived meanwhile, keeping it (%s)",
                        device_id,
                    )
                if not _is_stale_telemetry(
                    telemetry.get("timestamp"), device_data.timestamp
                ):
                    _apply_telemetry_data(
                        device_data, telemetry, accumulate_energy=not is_offline
                    )
                self._run_session_tracking(device_data)
                _update_temp_trend(device_data)
                self._sync_firmware(device_data)

                data.devices[device_id] = device_data

            data.available = True
            self._auth_failures = 0
            if self._poll_failures:
                _LOGGER.info(
                    "Polling recovered after %d failed attempt(s)", self._poll_failures
                )
                self._poll_failures = 0
            _LOGGER.debug("Polling: successfully updated %d devices", len(data.devices))
            return data

        except HarviaAuthError as err:
            # A single rejection is not proof of wrong credentials (transient
            # cloud/network problems at token-refresh time look identical).
            # Only escalate to HA's reauth flow after several consecutive
            # failures; until then retry on the next cycle (issue #8).
            self._auth_failures += 1
            if self._auth_failures < AUTH_FAILURES_BEFORE_REAUTH:
                return self._keep_last_data(
                    f"Authentication problem ({self._auth_failures}/"
                    f"{AUTH_FAILURES_BEFORE_REAUTH}), will retry: {err}",
                    err,
                )
            raise ConfigEntryAuthFailed(
                f"Authentication error: {err}"
            ) from err
        except HarviaConnectionError as err:
            return self._keep_last_data(f"Connection error: {err}", err)
        except Exception as err:  # noqa: BLE001 - kept briefly, then UpdateFailed
            return self._keep_last_data(f"Error fetching data: {err}", err)

    def _keep_last_data(self, reason: str, err: Exception) -> HarviaSaunaData:
        """Ride out a failed poll on the previous data, or raise UpdateFailed.

        One failed poll (a DNS timeout, a cloud hiccup) used to mark every
        entity unavailable until the next poll five minutes later - seen on
        the maintainer's Xenio on 1, 7 and 8 Oct 2026, the last one logged as
        "Timeout while contacting DNS servers". The previous data is still
        what the device last reported, and each device turns unavailable on
        its own once neither a poll nor a push has refreshed it for
        DEVICE_STALE_TIMEOUT, so keeping it hides no outage. A failure on
        the first refresh, or several in a row, still raises.
        """
        self._poll_failures += 1
        if (
            self.data is None
            or self._poll_failures >= POLL_FAILURES_BEFORE_UNAVAILABLE
        ):
            raise UpdateFailed(reason) from err
        _LOGGER.warning(
            "Polling failed (%d/%d), keeping the last data: %s",
            self._poll_failures, POLL_FAILURES_BEFORE_UNAVAILABLE, reason,
        )
        return self.data

    async def _async_note_unreadable(
        self, device_entry: dict[str, Any], err: Exception
    ) -> None:
        """Skip a device that has no cabin state, and keep what it does offer.

        The integration reads controllers, whose state is the cabin shadow
        "C1". A MyHarvia sauna sensor on the account has none: the cloud
        answers 404, and that used to fail the whole poll, so the sensor
        alone kept the setup retrying and would have blocked a Fenix next to
        it (#18). Its raw answers go into the diagnostics instead.
        """
        device_id = device_entry["device_id"]
        if device_id in self.unreadable_devices:
            return
        list_entry = device_entry.get("raw")
        device_type = list_entry.get("type") if isinstance(list_entry, dict) else None
        self.api.ignore_device(device_id)
        try:
            probe = await self.api.async_probe_device(device_id)
        except Exception as probe_err:  # noqa: BLE001 - diagnostics only
            probe = {"error": str(probe_err)}
        self.unreadable_devices[device_id] = {
            "type": device_type,
            "error": str(err),
            "list_entry": list_entry,
            "probe": probe,
        }
        _LOGGER.warning(
            "Device %s (type %s) has no cabin state and is skipped. A sauna "
            "sensor is not supported yet; a controller is added once the "
            "cloud has its state. What the cloud returns for the device is "
            "in the diagnostics download (%s)",
            device_id, device_type, err,
        )

    def _sync_firmware(self, device: HarviaDeviceData) -> None:
        """Write a firmware version learned after setup to the device registry.

        Entities hand their device info over once, when they are added. A
        Fenix reports its firmware only in the device-info message of the
        state feed, which arrives later, so it stayed unknown (#16).
        """
        firmware = device.firmware_version
        if not firmware:
            return
        registry = dr.async_get(self.hass)
        # Looked up through the config entry: async_get_device(identifiers=)
        # is deprecated since HA 2026.10 and its replacement is too new for
        # the oldest supported version.
        identifier = (DOMAIN, device.device_id)
        entry = next(
            (
                e
                for e in dr.async_entries_for_config_entry(
                    registry, self.config_entry.entry_id
                )
                if identifier in e.identifiers
            ),
            None,
        )
        # None: not created yet, the entities will supply it
        if entry is not None and entry.sw_version != firmware:
            registry.async_update_device(entry.id, sw_version=firmware)

    def _record_raw(
        self, kind: str, device_id: str, payload: Any, source: str
    ) -> None:
        """Store a raw payload with its capture time so staleness is visible."""
        self.raw_payloads.setdefault(kind, {})[device_id] = {
            "captured_at": dt_util.utcnow().isoformat(),
            "source": source,
            "payload": payload,
        }

    async def _async_handle_ws_update(self, payload_data: dict) -> None:
        """Handle incoming WebSocket push data."""
        if not self.data:
            _LOGGER.debug("WebSocket update ignored: coordinator data not initialized yet")
            return

        try:
            updated = False

            if "onStateUpdated" in payload_data:
                reported = payload_data["onStateUpdated"].get("reported")
                if reported:
                    state = json.loads(reported)
                    device_id = state.get("deviceId")
                    if device_id and device_id in self.data.devices:
                        device = self.data.devices[device_id]
                        device._state_seq += 1
                        self._apply_reported_state(device_id, device, state)
                        self._record_raw("last_state", device_id, state, "push")
                        self._run_session_tracking(device)
                        updated = True
                        self._sync_firmware(device)

            elif "onConnectionState" in payload_data:
                # Not a state: it must neither count as a state push (a poll
                # running meanwhile would drop the state it just read) nor
                # as a sign of life.
                item = payload_data["onConnectionState"]
                device = self.data.devices.get(item.get("deviceId"))
                if device is not None and isinstance(item.get("connected"), bool):
                    device.cloud_connected = item["connected"]
                    updated = True

            elif "onDataUpdates" in payload_data:
                item = payload_data["onDataUpdates"].get("item", {})
                device_id = item.get("deviceId")
                if device_id and device_id in self.data.devices:
                    telemetry = json.loads(item.get("data", "{}"))
                    if item.get("timestamp") is not None:
                        telemetry["timestamp"] = item["timestamp"]
                    device = self.data.devices[device_id]
                    device._device_frame_ts = time.monotonic()
                    _apply_telemetry_data(device, telemetry)
                    self._record_raw("last_telemetry", device_id, telemetry, "push")
                    self._run_session_tracking(device)
                    _update_temp_trend(device)
                    self._maybe_recheck_state(device)
                    updated = True

            if updated:
                if self.last_update_success:
                    # async_update_listeners(), not async_set_updated_data():
                    # the latter also resets the fallback poll timer. While
                    # the heater runs, telemetry arrives every ~30 s, so the
                    # poll never ran and a state message lost at ignition was
                    # never corrected - switch and thermostat showed off for
                    # 42 min of heat-up (#14). Same mechanism as the cooldown
                    # outages fixed in 2.10.0b8 for the reference sensor.
                    self.async_update_listeners()
                else:
                    # After failed polls a push still brings the entities back
                    self.async_set_updated_data(self.data)

        except Exception as err:
            _LOGGER.exception("Unexpected error handling WebSocket update: %s", err)

    def _maybe_recheck_state(self, device: HarviaDeviceData) -> None:
        """Re-read the state when telemetry reports heating but the state says off.

        Measured on a Fenix (#14): after a start at the panel the state
        message carrying heater.on = 1 never arrived, while telemetry reported
        heatOn from ignition on. The two arrive on separate feeds in either
        order, so the mismatch has to last STATE_RECHECK_DELAY before the
        state is re-read, and it is re-read at most once per scan interval.
        heat_on is already cleared during a scheduled wait (saunaStatus 5),
        so a waiting Fenix does not trigger this.
        """
        if not device.heat_on or device.active:
            device._heat_without_active_since = None
            return
        now = time.monotonic()
        if device._heat_without_active_since is None:
            device._heat_without_active_since = now
        if now - device._heat_without_active_since < STATE_RECHECK_DELAY:
            return
        if (
            device._state_recheck_ts is not None
            and now - device._state_recheck_ts < SCAN_INTERVAL_FALLBACK
        ):
            return
        device._state_recheck_ts = now
        self._state_rechecks += 1
        _LOGGER.info(
            "%s: telemetry reports heating but the state has said off for "
            "%.0f s - re-reading the state",
            device.device_id, now - device._heat_without_active_since,
        )
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), "harvia_sauna_state_recheck"
        )

    def _refuse_sensor_command(self, device_id: str) -> None:
        """Send nothing to a sauna sensor.

        It has no heater, light or fan, and nobody has measured what the
        cloud does with a command addressed to one. Up to 2.11.0b17 a sensor
        was added like a controller, with switches that would have sent one.
        """
        device = self.data.devices.get(device_id) if self.data else None
        if device is not None and device.is_sensor:
            raise HomeAssistantError(
                "This device is a sauna sensor. It only measures, so nothing "
                "was sent to it."
            )

    async def async_set_active_profile(self, device_id: str, index: int) -> None:
        """Select one of the heater's own profiles (Fenix).

        The panel owns the profile definitions; Home Assistant can only pick
        which one is active. Selecting a profile also applies its target
        temperature/duration, so the climate setpoint changes with it.
        """
        self._refuse_sensor_command(device_id)
        try:
            await self.api.async_set_active_profile(device_id, index)
        except HarviaAuthError as err:
            raise HomeAssistantError(
                f"Profile change rejected by the Harvia cloud (auth), please retry: {err}"
            ) from err
        except HarviaConnectionError as err:
            raise HomeAssistantError(f"Profile change failed: {err}") from err
        await self.async_request_refresh()

    async def async_set_session(
        self, device_id: str, payload: dict[str, Any], duration: int | None
    ) -> None:
        """Apply a set_session call, on Fenix with the duration in the profile."""
        if duration is not None and self.api.supports_session_duration:
            # Whole hours, like the number entity and the presets: the
            # Xenio rounds down itself (90 -> 60, measured).
            payload = {**payload, "onTime": max(60, (duration // 60) * 60)}
        elif duration is not None:
            self._refuse_sensor_command(device_id)
            if duration < FENIX_DURATION_MIN or duration % FENIX_DURATION_STEP:
                # Only what the panel's own editor offers (see const.py)
                raise ServiceValidationError(
                    f"A Fenix takes a session duration of {FENIX_DURATION_MIN} "
                    f"minutes or more, in steps of {FENIX_DURATION_STEP}, as "
                    f"the panel's own editor offers it; {duration} is not one. "
                    "Nothing was changed."
                )
            # A refused start must not leave a changed duration behind
            await self._async_check_start_allowed(device_id, payload)
            # Before the target: the whole profile is written back, and one
            # read right after a target write could still hold the old target.
            await self._async_set_profile_duration(device_id, duration)
        if payload:
            await self.async_request_state_change(device_id, payload)

    async def _async_set_profile_duration(self, device_id: str, minutes: int) -> None:
        """Change the duration of the active heating profile (Fenix)."""
        device = self.data.devices[device_id]
        index = device.active_profile
        try:
            await self.api.async_set_profile_duration(device_id, index, minutes)
        except HarviaAuthError as err:
            raise HomeAssistantError(
                "Duration change rejected by the Harvia cloud (auth), "
                f"please retry: {err}"
            ) from err
        except HarviaLimitError as err:
            # The caller's value, not a fault: see _async_check_start_allowed
            raise ServiceValidationError(
                f"The session duration was not set: {err}. Nothing was changed."
            ) from err
        except HarviaConnectionError as err:
            raise HomeAssistantError(f"Duration change failed: {err}") from err
        profile = (device.profiles or {}).get(str(index))
        if profile:
            # The shadow follows a few seconds later; show it now
            device.profiles = {
                **device.profiles, str(index): {**profile, "duration": minutes}
            }
        self.async_update_listeners()

    async def async_request_state_change(
        self, device_id: str, payload: dict[str, Any]
    ) -> None:
        """Send a state change command to a device."""
        self._refuse_sensor_command(device_id)
        if "onTime" in payload and not self.api.supports_session_duration:
            # Refuse up front: the cloud would apply the other keys first and
            # then fail on the duration, leaving a half-applied request.
            raise HomeAssistantError(
                "This controller does not accept a session duration: on Fenix "
                "it is part of the heating profile (set it on the panel or in "
                "the app). Nothing was changed."
            )
        await self._async_check_start_allowed(device_id, payload)
        payload = self._apply_combi_limit(device_id, payload)
        try:
            result = await self.api.async_request_state_change(device_id, payload)
        except HarviaAuthError as err:
            # Do not start the reauth flow from a single failed command; the
            # polling path escalates if the problem persists.
            raise HomeAssistantError(
                f"Command rejected by the Harvia cloud (auth), please retry: {err}"
            ) from err
        if isinstance(result, dict) and result.get("handled") is False:
            # Fenix has no command for e.g. aroma, auto light, auto fan or
            # dehumidifier. This used to log a warning and report success,
            # so the switch flipped on while nothing happened.
            raise HomeAssistantError(
                "This controller does not support "
                f"{', '.join(sorted(payload))}. Nothing was changed."
            )
        self._apply_target_write_locally(device_id, payload)
        if "timedStart" in payload:
            self._apply_schedule_write_locally(device_id, payload["timedStart"])
        if _is_start(payload):
            self._schedule_start_verify()
        if "active" in payload and not payload["active"]:
            self._note_start_answered(device_id)

    def start_blocked_reason(self, device_id: str) -> str | None:
        """Say why a start would be unsafe, or None if nothing speaks against it.

        Only what the controller reports counts. A unit that reports neither
        a door nor a remote setting is not blocked: it would never start from
        Home Assistant again.
        """
        device = self.data.devices.get(device_id) if self.data else None
        if device is None:
            return None
        provider = self.config_entry.data.get(
            CONF_API_PROVIDER, API_PROVIDER_MYHARVIA
        )
        if provider == API_PROVIDER_HARVIAIO:
            # Checked first: on Fenix units without a door field the door
            # sensor is derived from remoteAllowed, so "door open" alone
            # would name the wrong cause there.
            if device._remote_allowed_seen and not device.remote_allowed:
                return (
                    "the panel does not allow a remote start (door open, or "
                    "remote use not activated on the panel)"
                )
            if device.door_open is True:
                return "the sauna door is open"
            return None
        if device.door_open is True:
            return "the sauna door is open"
        if status_remote_allowed(device.status_codes) is False:
            return "remote control is not enabled on the panel"
        return None

    async def _async_check_start_allowed(
        self, device_id: str, payload: dict[str, Any]
    ) -> None:
        """Refuse to switch the heater on in a state the panel would refuse.

        The Harvia cloud starts a Fenix with the door open and remote use not
        activated (measured, issue #22), so the check has to happen here. It
        covers every command that switches the heater on at once: switch,
        thermostat, preheat, set_session. The Xenio device schedule is not a
        command to start; the panel starts by itself there and applies its
        own rule. Switching off, and commands to a heater that already runs,
        pass.

        Before a start is refused the state is read once more. A push can
        get lost, and the poll runs only every few minutes: a door closed a
        moment ago must not block the start.
        """
        if not _is_start(payload):
            return
        if not self.config_entry.options.get(CONF_START_GUARD, DEFAULT_START_GUARD):
            return
        device = self.data.devices.get(device_id) if self.data else None
        if device is None or device.active:
            return
        if self.start_blocked_reason(device_id) is None:
            return
        await self.async_refresh()
        device = self.data.devices.get(device_id) if self.data else None
        if device is None or device.active:
            return
        reason = self.start_blocked_reason(device_id)
        if reason is None:
            return
        # A state the user corrects at the panel, not a fault: Home Assistant
        # answers a ServiceValidationError over REST with 400 and does not
        # log it as an error there. It is a HomeAssistantError, so whatever
        # catches the refusal keeps working.
        raise ServiceValidationError(
            f"The sauna was not started: {reason}. Nothing was changed. "
            "This check can be switched off in the integration's options."
        )

    def _schedule_start_verify(self) -> None:
        """Read the state again a while after a start command.

        The entities show "on" at once. If the heater did not come on, this
        corrects them after a minute instead of at the next poll.
        """
        if self._start_verify_unsub is not None:
            self._start_verify_unsub()

        async def _verify(_now: Any) -> None:
            self._start_verify_unsub = None
            await self.async_request_refresh()

        self._start_verify_unsub = async_call_later(
            self.hass, START_VERIFY_DELAY_SEC, _verify
        )

    def _apply_target_write_locally(
        self, device_id: str, payload: dict[str, Any]
    ) -> None:
        """Mirror an accepted Fenix target write into the active profile.

        PATCH /devices/target writes straight into the active profile
        (measured, issue #9), and the displayed target is read from there
        while the heater is off. Without this the UI kept the previous value
        until the next full poll, so a preset never looked applied (#11).
        """
        device = self.data.devices.get(device_id) if self.data else None
        if device is None or not device.profiles:
            return
        key = str(device.active_profile)
        profile = dict(device.profiles.get(key) or {})
        if not profile:
            return
        if "targetTemp" in payload:
            profile["targetTemp"] = payload["targetTemp"]
        if "targetRh" in payload:
            profile["targetHum"] = payload["targetRh"]
        device.profiles = {**device.profiles, key: profile}
        if device.active:
            # Running: the session follows within a telemetry frame; show it now
            now = time.monotonic()
            if "targetTemp" in payload:
                device._telemetry_target_temp = payload["targetTemp"]
                device._telemetry_target_ts = now
            if "targetRh" in payload:
                device._telemetry_target_rh = payload["targetRh"]
                device._telemetry_target_ts = now
        _resolve_fenix_targets(device)

    def _apply_schedule_write_locally(self, device_id: str, b64: str) -> None:
        """Show an accepted schedule write at once and hold off the old one.

        The cloud sent the replaced schedule once more right after a write
        (measured on a Xenio, 2 s). The datetime row builds the next field on
        the current state, so the old date must not come back in between.

        The state is read again when the hold ends: if the heater did not take
        the write, the entities must not keep showing it until the next poll.
        """
        device = self.data.devices.get(device_id) if self.data else None
        if device is None:
            return
        now = time.monotonic()
        if now >= device._timed_start_hold_until:
            device._timed_start_replaced.clear()
        device._timed_start_replaced.add(device.timed_start)
        device._timed_start_replaced.discard(b64)
        device._timed_start_hold_until = now + SCHEDULE_WRITE_HOLD
        device.timed_start = b64
        self.async_update_listeners()

        if self._schedule_verify_unsub is not None:
            self._schedule_verify_unsub()

        async def _verify(_now: Any) -> None:
            self._schedule_verify_unsub = None
            await self.async_request_refresh()

        self._schedule_verify_unsub = async_call_later(
            self.hass, SCHEDULE_WRITE_HOLD, _verify
        )

    def _apply_combi_limit(
        self, device_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Enforce targetTemp + targetRh <= COMBI_TEMP_RH_LIMIT.

        Only the MyHarvia app enforces this limit — the API does not, so
        values set via HA would otherwise drive a combi heater beyond spec
        (community finding). Humidity is clamped, never temperature.
        """
        if "targetTemp" not in payload and "targetRh" not in payload:
            return payload
        device = (
            self.data.devices.get(device_id) if self.data else None
        )
        # Fenix: PATCH /devices/target writes straight into the active profile,
        # so the profile is what the device will actually use (measured,
        # issue #9). Xenio has no profiles -> both fallbacks stay inert.
        profile: dict[str, Any] = {}
        if device is not None:
            profile = (device.profiles or {}).get(str(device.active_profile)) or {}
        try:
            if "targetTemp" in payload:
                temp = float(payload["targetTemp"])
            else:
                temp = float((device.target_temp if device else None) or 0)
                # A humidity-only write: the session temperature goes stale
                # when the profile is edited elsewhere while the heater is off
                # (measured: profile set to 90, target_temp still 95), so a
                # lower session value would let the sum through. Either value
                # may be the stale one -> clamp against the higher.
                try:
                    temp = max(temp, float(profile.get("targetTemp") or 0))
                except (TypeError, ValueError):
                    pass
            rh_current = (device.target_rh if device else 0) or 0
            if not rh_current:
                # target_rh is the session value and 0 while the heater is
                # off, which silently disabled the clamp.
                try:
                    rh_current = float(profile.get("targetHum") or 0)
                except (TypeError, ValueError):
                    rh_current = 0
            rh = float(payload.get("targetRh", rh_current))
        except (TypeError, ValueError):
            return payload
        if rh <= 0 or temp + rh <= COMBI_TEMP_RH_LIMIT:
            return payload
        clamped = max(0, int(COMBI_TEMP_RH_LIMIT - temp))
        _LOGGER.warning(
            "Combi limit: targetTemp %.0f + targetRh %.0f exceeds %d — "
            "clamping humidity to %d (device %s)",
            temp,
            rh,
            COMBI_TEMP_RH_LIMIT,
            clamped,
            device_id,
        )
        payload = dict(payload)
        payload["targetRh"] = clamped
        return payload

    def is_device_stale(self, device_id: str) -> bool:
        """Check if a device has not received updates recently."""
        if not self.data or device_id not in self.data.devices:
            return True
        device = self.data.devices[device_id]
        if device._last_update == 0.0:
            return False  # No update yet, trust initial data
        return (time.monotonic() - device._last_update) > DEVICE_STALE_TIMEOUT

    @property
    def _is_xenio(self) -> bool:
        """Whether this entry uses the MyHarvia (Xenio) provider."""
        if self.config_entry is None:
            return False
        return (
            get_provider_from_entry_data(self.config_entry.data)
            == API_PROVIDER_MYHARVIA
        )

    def _is_device_data_offline(self, device: HarviaDeviceData) -> bool:
        """Whether a device appears offline based on cloud state or Xenio telemetry age."""
        seen = device._device_frame_ts
        if device.cloud_connected is False:
            return seen is None or (time.monotonic() - seen) > DEVICE_STALE_TIMEOUT
        if (
            self._is_xenio
            and device.cloud_connected is None
            and device.timestamp is not None
            and seen is not None
        ):
            timeout = (
                XENIO_TELEMETRY_STALE_ACTIVE
                if device.active
                else XENIO_TELEMETRY_STALE_IDLE
            )
            return (time.monotonic() - seen) > timeout
        return False

    def is_device_offline(self, device_id: str) -> bool:
        """Whether the device itself appears disconnected from the cloud.

        The 5-minute poll reads the state the cloud has stored and succeeds
        also while the heater is offline, so a silent device never turned
        stale (#16). For Fenix (`connectionState.connected`) and Xenio
        (`online`), cloud_connected is the cloud's own view (outweighed by a
        recent device frame). When a Xenio does not report a boolean `online`
        flag (cloud_connected is None), offline is inferred when no newer
        telemetry timestamp has arrived within XENIO_TELEMETRY_STALE_ACTIVE
        (while active) or XENIO_TELEMETRY_STALE_IDLE (while idle).
        """
        if not self.data or device_id not in self.data.devices:
            return False
        return self._is_device_data_offline(self.data.devices[device_id])


def local_day() -> str:
    """Today in Home Assistant's time zone (not the host's), ISO format."""
    return dt_util.now().date().isoformat()


def local_week() -> str:
    """The ISO week in Home Assistant's time zone, as "YYYY-WW"."""
    iso = dt_util.now().isocalendar()
    return f"{iso[0]}-{iso[1]:02d}"


def _is_stale_telemetry(new_ts: Any, last_ts: Any) -> bool:
    """Whether a polled telemetry frame is not newer than the last one applied.

    The fallback poll reads the latest frame over REST; a push may already
    have delivered it (same timestamp) or a newer one. Re-applying it would
    restart the age of the Fenix ready-time estimate and could move values
    back by a frame. Both feeds use the same timestamp field per provider
    (Fenix: milliseconds as a string); anything not comparable is applied.
    """
    try:
        new, last = float(new_ts), float(last_ts)
    except (TypeError, ValueError):
        return False
    if new <= 0 or last <= 0 or max(new, last) > 100 * min(new, last):
        return False  # different units: do not guess
    return new <= last


def _parse_telemetry_timestamp(raw: Any) -> float | None:
    """Parse a numeric cloud telemetry timestamp (epoch s or ms) to epoch seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    # Harvia providers send milliseconds since epoch (~1.7e12).
    if value > 1e11:
        value /= 1000.0
    return value


def _listed_device_type(device_entry: dict[str, Any]) -> str | None:
    """The type the cloud's device list gives a device, if it gives one."""
    raw = device_entry.get("raw")
    device_type = raw.get("type") if isinstance(raw, dict) else None
    return device_type if isinstance(device_type, str) else None


def _finite_number(value: Any) -> float | None:
    """A reading as a float, or None for anything that is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _apply_sensor_telemetry(device: HarviaDeviceData, data: dict[str, Any]) -> None:
    """Apply what only a sauna sensor reports (#18).

    Measured on one sensor (firmware 3.0.138) while it was heating up: a
    frame every 60 s with batteryVoltage 10.4 (volts), targetReached false
    and timeToTarget 20 (minutes). What the last two say at the target and
    afterwards has not been seen yet, so they are passed on as they come.
    """
    if "batteryVoltage" in data:
        device.battery_voltage = _finite_number(data["batteryVoltage"])
    if "targetReached" in data:
        reached = data["targetReached"]
        device.target_reached = reached if isinstance(reached, bool) else None
    if "timeToTarget" in data:
        minutes = _finite_number(data["timeToTarget"])
        device.reported_time_to_target = (
            minutes if minutes is not None and minutes >= 0 else None
        )


def _is_newer_telemetry(new_ts: Any, last_ts: Any) -> bool:
    """Whether a polled frame is provably newer than the last one applied.

    Unlike _is_stale_telemetry this is False for anything not comparable,
    the first frame after a start included: only a later frame shows that
    the device has sent something since.
    """
    try:
        new, last = float(new_ts), float(last_ts)
    except (TypeError, ValueError):
        return False
    if new <= 0 or last <= 0 or max(new, last) > 100 * min(new, last):
        return False
    return new > last


def _to_bool(value: Any) -> bool:
    """Convert various value types to boolean.
    
    Handles:
    - Boolean values (True/False)
    - Numeric values (1/0, non-zero)
    - String values ("true", "false", "on", "off", "1", "0")
    - None (defaults to False)
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lower = value.lower().strip()
        return lower in ("true", "on", "1", "yes", "enabled")
    # For any other type, use Python's bool() but this shouldn't happen
    return bool(value)


def _reconcile_scheduled_wait(device: HarviaDeviceData) -> None:
    """Do not show a Fenix sauna as on/heating while it only waits for a schedule.

    Measured (issue #9, three fresh snapshots): within ~2 s of setting a
    schedule the panel reports heater.on = 1, telemetry heatOn = 1 and
    steamer.on = 1, long before ignition. heater.state stays 0 in every
    state, so the only reliable discriminator is saunaStatus (5 = waiting,
    1 = heating). Runs after both the state and the telemetry apply because
    the flags arrive on different feeds in either order.
    """
    if device.sauna_status == FENIX_SAUNA_STATUS_SCHEDULED:
        device.active = False
        device.heat_on = False
        device.steam_on = False


def _resolve_fenix_targets(device: HarviaDeviceData) -> None:
    """Show the target the Fenix actually uses, not the stale shadow value.

    Measured on a Fenix Combi (issue #9/#11): the state's targetTemp does not
    follow a profile change in any state, not even after a forced poll.
    While the heater is off only the active profile holds the real target
    (profile set to 100, state still 95); while it runs, a profile change
    reaches the session target with the next telemetry frame (34 s).
    So: off -> active profile, on -> telemetry received since ignition,
    falling back to the profile (which is what the heater starts with).
    Xenio has no profiles and its state is current, so it is left alone.
    """
    if not device.profiles:
        return
    now = time.monotonic()
    if device.active and device._heating_since is None:
        device._heating_since = now
    elif not device.active:
        device._heating_since = None
    profile = device.profiles.get(str(device.active_profile)) or {}
    temp = profile.get("targetTemp")
    rh = profile.get("targetHum")
    if (
        device.active
        and device._telemetry_target_ts is not None
        and device._telemetry_target_ts >= device._heating_since
    ):
        # Only telemetry that arrived after ignition: a value from before
        # can be the stale one from an earlier session.
        if device._telemetry_target_temp is not None:
            temp = device._telemetry_target_temp
        if device._telemetry_target_rh is not None:
            rh = device._telemetry_target_rh
    if temp is not None:
        device.target_temp = temp
    if rh is not None:
        device.target_rh = rh


def estimated_heater_power_w(device: HarviaDeviceData) -> int:
    """Best estimate of what the heater draws right now, in watts.

    No cloud field reports the element itself. Xenio: bit 8 is heating
    demand and stays set through thermostat pauses, bit 5 latches once the
    target is first reached (measured against a meter, 18 and 30 Sep 2026).
    Counting rated power only while bit 8 is set and bit 5 is not came to
    11.9 kWh for a session the meter put at 12.8-13.1 kWh; counting the
    whole demand phase gave 27.4. Re-heating after bit 5 is not visible.
    Fenix: telemetry heaterPower if it is ever non-zero (it was 0 on every
    unit seen so far), else rated power while heatOn.
    """
    if device.heater_power_actual and device.heater_power_actual > 0:
        return device.heater_power_actual
    if device.status_codes is not None:
        try:
            bits = int(device.status_codes)
        except (TypeError, ValueError):
            bits = None
        if bits is not None:
            heating = bits & STATUS_BIT_HEAT_DEMAND and not bits & STATUS_BIT_TARGET_REACHED
            return device.heater_power if heating else 0
    return device.heater_power if device.heat_on else 0


def _accumulate_energy(device: HarviaDeviceData, now: float | None = None) -> None:
    """Integrate the estimated draw over the time since the last update.

    Runs after every state and telemetry update: on Xenio the bits that
    decide the estimate arrive with the state, not with the telemetry that
    used to drive this.
    """
    now = time.monotonic() if now is None else now
    if device._energy_ts is not None and now > device._energy_ts:
        # At most DEVICE_STALE_TIMEOUT of a gap: beyond that the device counts
        # as stale, and holding the last draw over a long outage (HA or cloud
        # down mid heat-up) would add up to 10.8 kWh per hour that is never
        # taken back - the meter only ever increases.
        seconds = min(now - device._energy_ts, DEVICE_STALE_TIMEOUT)
        device.energy_kwh += (device._energy_power_w / 1000.0) * seconds / 3600.0
    device._energy_power_w = estimated_heater_power_w(device)
    device._energy_ts = now


def _extract_cloud_connected(data: dict[str, Any]) -> bool | None:
    """Extract boolean cloud connectivity from Fenix (`cloudConnected`) or Xenio (`online`)."""
    if isinstance(data.get("cloudConnected"), bool):
        return data["cloudConnected"]
    if isinstance(data.get("online"), bool):
        return data["online"]
    return None


def _apply_state_data(
    device: HarviaDeviceData,
    data: dict[str, Any],
    *,
    accumulate_energy: bool = True,
) -> None:
    """Apply device state (reported) data to the device object."""
    was_active = device.active
    if "displayName" in data:
        device.display_name = data["displayName"]
    if "deviceId" in data:
        device.device_id = data["deviceId"]
    if "active" in data:
        device.active = _to_bool(data["active"])
    if "light" in data:
        val = data["light"]
        if isinstance(val, dict):
            val = val.get("on", False)
        device.lights_on = _to_bool(val)
    if "fan" in data:
        val = data["fan"]
        if isinstance(val, dict):
            val = val.get("on", False)
        device.fan_on = _to_bool(val)
    if "steamEn" in data:
        device.steam_enabled = _to_bool(data["steamEn"])
    if "targetTemp" in data:
        device.target_temp = data["targetTemp"]
    if "targetRh" in data:
        device.target_rh = data["targetRh"]
    if "heatUpTime" in data:
        device.heat_up_time = data["heatUpTime"]
    if "onTime" in data:
        device.on_time = data["onTime"]
    if "dehumEn" in data:
        device.dehumidifier_enabled = _to_bool(data["dehumEn"])
    if "autoLight" in data:
        device.auto_light = _to_bool(data["autoLight"])
    if "autoFan" in data:
        device.auto_fan = _to_bool(data["autoFan"])
    if "tempUnit" in data:
        device.temp_unit = data["tempUnit"]
    if "aromaEn" in data:
        device.aroma_enabled = _to_bool(data["aromaEn"])
    if "aromaLevel" in data:
        device.aroma_level = data["aromaLevel"]
    if "statusCodes" in data:
        device.status_codes = str(data["statusCodes"])
        # Xenio only (Fenix delivers a normalized "doorOpen" key instead).
        # statusCodes is a bit field. Bit 1 (0x2) = safety circuit / door
        # contact open — verified on two devices (issue #6). The inherited
        # "2nd decimal digit == 9" rule was a coincidental artefact of that
        # bit on some baselines and misses the event on others (5xxxxx
        # class). Bit 18 also rises on door events but ALSO on every normal
        # session stop, so it must not be part of the door mask.
        try:
            device.door_open = bool(int(data["statusCodes"]) & STATUS_BIT_DOOR)
        except (TypeError, ValueError):
            pass
    if "timedStart" in data:
        timed_start = data["timedStart"] or None
        if (
            timed_start not in device._timed_start_replaced
            or time.monotonic() >= device._timed_start_hold_until
        ):
            device.timed_start = timed_start
    if "doorOpen" in data:
        device.door_open = _to_bool(data["doorOpen"])
    cloud_connected = _extract_cloud_connected(data)
    if cloud_connected is not None:
        device.cloud_connected = cloud_connected
    if "fwVersion" in data:
        device.firmware_version = str(data["fwVersion"])
    elif "swVersion" in data:
        device.firmware_version = str(data["swVersion"])

    # New Fenix-specific state fields
    if "activeProfile" in data:
        device.active_profile = data["activeProfile"]
    if "profiles" in data and isinstance(data["profiles"], dict):
        device.profiles = data["profiles"]
    if "timer" in data and isinstance(data["timer"], dict):
        device.timer = data["timer"]
    if "saunaStatus" in data:
        device.sauna_status = data["saunaStatus"]
    if "remoteAllowed" in data:
        device.remote_allowed = bool(data["remoteAllowed"])
        device._remote_allowed_seen = True
    if "demoMode" in data:
        device.demo_mode = bool(data["demoMode"])
    if "screenLock" in data:
        # Handle nested structure if present
        if isinstance(data["screenLock"], dict):
            device.screen_lock = bool(data["screenLock"].get("on", False))
        else:
            device.screen_lock = bool(data["screenLock"])

    if "wifiRSSI" in data:  # Fenix state: signalStrength (api_harviaio)
        device.wifi_rssi = data["wifiRSSI"]

    device._last_update = time.monotonic()
    _reconcile_scheduled_wait(device)
    _resolve_fenix_targets(device)
    if device.cloud_connected is False:
        device._energy_ts = None
    elif accumulate_energy:
        _accumulate_energy(device)

    if not device.active or not was_active or (
        device._time_to_target_context is not None
        and device._time_to_target_context != _eta_context(device)
    ):
        _clear_native_eta(device)


def _apply_telemetry_data(
    device: HarviaDeviceData,
    data: dict[str, Any],
    *,
    accumulate_energy: bool = True,
) -> None:
    """Apply telemetry (sensor) data to the device object."""
    if "temperature" in data:
        device.current_temp = data["temperature"]
    if "humidity" in data:
        device.humidity = data["humidity"]
    if "heatOn" in data:
        device.heat_on = bool(data["heatOn"])

    if "steamOn" in data:
        device.steam_on = bool(data["steamOn"])
    if "remainingTime" in data:
        device.remaining_time = data["remainingTime"]
    elif "autoOffTime" in data and data["autoOffTime"] is not None:
        # Fenix reports its remaining switch-off countdown here.
        device.remaining_time = data["autoOffTime"]
    if "targetTemp" in data:
        device.target_temp = data["targetTemp"]
        device._telemetry_target_temp = data["targetTemp"]
        device._telemetry_target_ts = time.monotonic()
    if "targetHum" in data:  # Fenix telemetry only
        device._telemetry_target_rh = data["targetHum"]
    if "wifiRSSI" in data:
        device.wifi_rssi = data["wifiRSSI"]
    if data.get("timestamp") is not None:
        device.timestamp = data["timestamp"]
    if device.is_sensor:
        _apply_sensor_telemetry(device, data)

    # Relay counters
    for key, attr in [
        ("ph1RelayCounter", "ph1_relay_counter"),
        ("ph2RelayCounter", "ph2_relay_counter"),
        ("ph3RelayCounter", "ph3_relay_counter"),
        ("ph1RelayCounterLT", "ph1_relay_counter_lt"),
        ("ph2RelayCounterLT", "ph2_relay_counter_lt"),
        ("ph3RelayCounterLT", "ph3_relay_counter_lt"),
        ("steamOnCounter", "steam_on_counter"),
        ("steamOnCounterLT", "steam_on_counter_lt"),
        ("heatOnCounter", "heat_on_counter"),
        ("heatOnCounterLT", "heat_on_counter_lt"),
    ]:
        if key in data:
            setattr(device, attr, data[key])

    # New Fenix-specific telemetry fields
    if "heaterPower" in data:
        device.heater_power_actual = data["heaterPower"]
    if "mainSensorTemp" in data:
        device.main_sensor_temp = data["mainSensorTemp"]
    if "extSensorTemp" in data:
        device.ext_sensor_temp = data["extSensorTemp"]
    if "panelTemp" in data:
        device.panel_temp = data["panelTemp"]
    if "totalSessions" in data:
        device.total_sessions = data["totalSessions"]
    if "totalBathingHours" in data:
        device.total_bathing_hours = data["totalBathingHours"]
    if "totalHours" in data:
        device.total_hours = data["totalHours"]
    if "afterHeatTime" in data:
        device.after_heat_time = data["afterHeatTime"]
    if "ontimeLT" in data:
        device.ontime_lt = data["ontimeLT"]
    if "safetyRelay" in data:
        device.safety_relay = bool(data["safetyRelay"])
    if "doorOpen" in data:
        device.door_open = _to_bool(data["doorOpen"])
    # Real-time light and fan status from telemetry (overrides state if present)
    if "lightOn" in data:
        device.lights_on = bool(data["lightOn"])
    if "fanOn" in data:
        device.fan_on = bool(data["fanOn"])

    device._last_update = time.monotonic()
    _reconcile_scheduled_wait(device)
    _resolve_fenix_targets(device)
    if accumulate_energy:
        _accumulate_energy(device)

    if "timeToTarget" in data:
        _clear_native_eta(device)
        value = data["timeToTarget"]
        if (
            device.active
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value >= 0
        ):
            device.time_to_target_min = float(value)
            device._time_to_target_ts = time.monotonic()
            device._time_to_target_context = _eta_context(device)
    elif not device.active or (
        device._time_to_target_context is not None
        and device._time_to_target_context != _eta_context(device)
    ):
        _clear_native_eta(device)


def _eta_context(device: HarviaDeviceData) -> tuple:
    """Identify the target/profile a native estimate belongs to."""
    return (device.active_profile, device.target_temp, device.target_rh)


def _clear_native_eta(device: HarviaDeviceData) -> None:
    """Discard the previous Fenix estimate when its context is no longer valid."""
    device.time_to_target_min = None
    device._time_to_target_ts = None
    device._time_to_target_context = None


def _update_session_tracking(
    hass: HomeAssistant,
    device: HarviaDeviceData,
    opts: SessionOptions,
    ext_temp_c: float | None,
    *,
    reading_id: Any = None,
    ref_hold: bool = False,
) -> None:
    """Track sauna session start/end and fire HA events.

    Two end modes:
    - heater_off (default): session ends when the heater turns off.
    - cooldown: after heater-off the session continues until the reference
      temperature drops below the target temperature (frozen at heater-off)
      minus a hysteresis. Designed for stone-heavy heaters (e.g. Legend with
      100 kg stones) that keep the cabin sauna-hot long after power-off.

    Reference temperature: the configured external HA sensor if available,
    otherwise the internal Harvia sensor. Sessions shorter than
    SESSION_MIN_DURATION_SEC are ignored to filter out state bounces.
    """
    # Reset the daily and weekly counters at local midnight / Monday. The
    # weekly one used to reset only when the week's first session ended, so
    # it showed last week's total until then.
    today = local_day()
    if device._sessions_today_date != today:
        device.sessions_today = 0
        device._sessions_today_date = today
    week = local_week()
    if device._sessions_week_anchor != week:
        device.sessions_week = 0
        device._sessions_week_anchor = week

    now = time.monotonic()
    cooldown_mode = opts.end_mode == SESSION_END_COOLDOWN

    # Reference temperature for cooldown decisions and (optionally) max temp.
    # None while the external sensor is briefly gone (ref_hold): wait for it.
    ref_temp = (
        None if ref_hold
        else ext_temp_c if ext_temp_c is not None
        else device.current_temp
    )

    # ── Session start / re-heat during cooldown ─────────────────────
    if device.active and not device._session_active:
        device._session_active = True
        device._session_start_time = now
        if opts.ext_sensor_for_max_temp and (ext_temp_c is not None or ref_hold):
            device._session_max_temp = ext_temp_c or 0.0
        else:
            device._session_max_temp = device.current_temp or 0.0
        device._cooldown_active = False
        device._cooldown_started = None
        device._frozen_target_temp = None
        device.ready = False  # re-arm ready detection for the new session
        # Snapshot energy for the last_session_kwh delta — but only if the
        # cumulative value is already populated. Right after a restart (or
        # if the integration updated mid-session) energy_kwh can still be
        # the 0.0 default, which would make the end-of-session delta equal
        # the entire meter reading. In that case leave the snapshot None so
        # no (misleading) energy value is computed for this session.
        # energy_kwh is a RAM accumulator that restarts at 0.0 after a reload
        # (measured: a config-entry reload minutes before a session start left
        # last_session_kwh unknown). A 0.0 snapshot is a valid start value —
        # the < 50 kWh sanity window at session end still rejects absurd
        # deltas from a large, non-session meter value.
        device._session_start_kwh = (
            device.energy_kwh if device.energy_kwh is not None else None
        )

        hass.bus.async_fire(EVENT_SESSION_START, {
            "device_id": device.device_id,
            "target_temp": device.target_temp,
        })
        _LOGGER.debug("Sauna session started (device %s)", device.device_id)
        return

    if device.active and device._session_active:
        if device._cooldown_active:
            # Heater re-activated during cooldown (e.g. re-heat for another
            # round) — same session continues, cooldown is cancelled
            device._cooldown_active = False
            device._cooldown_started = None
            device._frozen_target_temp = None
            _LOGGER.debug(
                "Heater re-activated during cooldown — continuing session "
                "(device %s)",
                device.device_id,
            )
        # Session ongoing — track max temperature
        _track_max_temp(device, opts, ext_temp_c, ref_hold)
        return

    # ── Heater just turned off ───────────────────────────────────────
    if not device.active and device._session_active and not device._cooldown_active:
        if not cooldown_mode:
            _end_session(hass, device, now)
            return

        # Cooldown mode: freeze the target temp and keep the session running.
        # If the cabin is already below target (short session that never
        # reached temperature), the end condition is met immediately —
        # behaves exactly like heater_off mode in that case.
        frozen = device.target_temp
        if frozen is None or (ref_temp is None and not ref_hold):
            # Without a target or reference there is nothing to wait for
            # (a briefly missing external sensor is not "no reference")
            _end_session(hass, device, now)
            return
        device._cooldown_active = True
        device._cooldown_started = now
        device._cooldown_below_count = 0
        device._cooldown_last_reading = None
        device._frozen_target_temp = float(frozen)
        _LOGGER.debug(
            "Heater off — cooldown phase started (device %s, frozen target "
            "%.1f°C, hysteresis %.1f°C, ref %s°C)",
            device.device_id,
            device._frozen_target_temp,
            opts.hysteresis_c,
            ref_temp,
        )
        # fall through to cooldown evaluation below

    # ── Cooldown phase evaluation ────────────────────────────────────
    if device._session_active and device._cooldown_active:
        _track_max_temp(device, opts, ext_temp_c, ref_hold)

        # Safety net: hard stop after max cooldown duration
        if (
            device._cooldown_started is not None
            and now - device._cooldown_started > opts.max_cooldown_sec
        ):
            _LOGGER.debug(
                "Max cooldown duration exceeded — ending session (device %s)",
                device.device_id,
            )
            _end_session(hass, device, now)
            return

        # No usable reference temperature right now → hold state, decide
        # later. The confirm-counter is deliberately NOT reset here: a brief
        # BLE "unavailable" gap (e.g. Shelly BLU H&T) must not restart the
        # confirmation, otherwise the session would never end while the
        # sensor flickers.
        if ref_temp is None:
            return

        # End threshold per configured cooldown end mode. "fixed_temp":
        # absolute reference temperature (this value also drives the
        # Ambilight standard-restore, so session end and lights end at the
        # same point). "hysteresis": original behavior (frozen target minus
        # hysteresis).
        if opts.cooldown_end_mode == COOLDOWN_END_FIXED_TEMP:
            threshold = opts.cooldown_end_temp
        elif device._frozen_target_temp is not None:
            threshold = device._frozen_target_temp - opts.hysteresis_c
        else:
            return  # hysteresis mode needs a frozen target

        # Flicker guard: require COOLDOWN_END_CONFIRM_COUNT consecutive
        # readings below the threshold before ending, so a single outlier
        # right after an "unavailable" gap cannot end the session early.
        if float(ref_temp) < threshold:
            if reading_id is not None and reading_id == device._cooldown_last_reading:
                # The same reading again, re-evaluated by a poll or push -
                # not a further confirmation (it would let a single outlier
                # end the session).
                return
            device._cooldown_last_reading = reading_id
            device._cooldown_below_count += 1
            if device._cooldown_below_count < COOLDOWN_END_CONFIRM_COUNT:
                _LOGGER.debug(
                    "Reference temp %.1f°C below threshold %.1f°C "
                    "(%d/%d confirmations, device %s)",
                    float(ref_temp),
                    threshold,
                    device._cooldown_below_count,
                    COOLDOWN_END_CONFIRM_COUNT,
                    device.device_id,
                )
                return
            _LOGGER.debug(
                "Reference temp %.1f°C below threshold %.1f°C confirmed "
                "(%d readings) — ending session (device %s)",
                float(ref_temp),
                threshold,
                device._cooldown_below_count,
                device.device_id,
            )
            _end_session(hass, device, now)
        else:
            # Back above the threshold (re-heat or sensor recovered high)
            # → reset the confirmation streak
            device._cooldown_below_count = 0
            device._cooldown_last_reading = None


def _track_max_temp(
    device: HarviaDeviceData,
    opts: SessionOptions,
    ext_temp_c: float | None,
    ref_hold: bool = False,
) -> None:
    """Update the session max temperature from the configured source."""
    if opts.ext_sensor_for_max_temp and ref_hold:
        return  # the external sensor is the source; wait for it
    if opts.ext_sensor_for_max_temp and ext_temp_c is not None:
        if ext_temp_c > device._session_max_temp:
            device._session_max_temp = ext_temp_c
    elif device.current_temp and device.current_temp > device._session_max_temp:
        device._session_max_temp = device.current_temp


def _end_session(
    hass: HomeAssistant, device: HarviaDeviceData, now: float
) -> None:
    """Finalize a session: compute duration, fire event, reset tracking."""
    device._session_active = False
    device._cooldown_active = False
    device._cooldown_started = None
    device._frozen_target_temp = None
    device._cooldown_below_count = 0
    device._cooldown_last_reading = None

    if device._session_start_time is not None:
        duration_sec = now - device._session_start_time
        duration_min = duration_sec / 60.0

        if duration_sec >= SESSION_MIN_DURATION_SEC:
            # Real session — update public values
            device.last_session_duration = round(duration_min, 1)
            device.last_session_max_temp = device._session_max_temp
            device.sessions_today += 1

            # ── Statistics (v2.8.0) ──────────────────────────────────
            if device._session_start_kwh is not None:
                delta = device.energy_kwh - device._session_start_kwh
                # Sanity: a single session is realistically < 50 kWh. A delta
                # that large means the start snapshot was unreliable — skip.
                if 0.0 <= delta < 50.0:
                    device.last_session_kwh = round(delta, 2)
            week_anchor = local_week()
            if device._sessions_week_anchor != week_anchor:
                device._sessions_week_anchor = week_anchor
                device.sessions_week = 0
            device.sessions_week += 1
            device.total_sessions_local += 1
            if (
                device.record_max_temp is None
                or device.last_session_max_temp > device.record_max_temp
            ):
                device.record_max_temp = device.last_session_max_temp
            if (
                device.record_duration_min is None
                or device.last_session_duration > device.record_duration_min
            ):
                device.record_duration_min = device.last_session_duration

            hass.bus.async_fire(EVENT_SESSION_END, {
                "device_id": device.device_id,
                "duration_min": device.last_session_duration,
                "max_temp": device.last_session_max_temp,
            })
            _LOGGER.debug(
                "Sauna session ended (device %s): %.1f min, max %.0f°C",
                device.device_id,
                device.last_session_duration,
                device.last_session_max_temp,
            )
        else:
            _LOGGER.debug(
                "Sauna session too short (%.0fs < %ds), ignoring bounce "
                "(device %s)",
                duration_sec,
                SESSION_MIN_DURATION_SEC,
                device.device_id,
            )

    device._session_start_time = None
    device._session_max_temp = 0.0
    device.ready = False
    device.time_to_ready_min = None
    device.ready_at = None


def _ready_threshold(
    device: HarviaDeviceData, opts: SessionOptions
) -> float | None:
    """Return the ready threshold in °C, or None if undeterminable."""
    if opts.ready_mode == READY_MODE_FIXED:
        return opts.ready_fixed_temp
    return float(device.target_temp) if device.target_temp is not None else None


def _update_ready_state(
    hass: HomeAssistant,
    device: HarviaDeviceData,
    opts: SessionOptions,
    ext_temp_c: float | None,
) -> None:
    """Latch the per-session ready flag and fire the ready event once.

    Ready = reference temperature reached the threshold (target temp or a
    fixed value, per options). Latched: stays True until the session ends,
    even if the temperature dips afterwards (door opening etc.).
    """
    if not device._session_active or device.ready:
        return
    threshold = _ready_threshold(device, opts)
    ref_temp = ext_temp_c if ext_temp_c is not None else device.current_temp
    if threshold is None or ref_temp is None:
        return
    if float(ref_temp) >= threshold:
        device.ready = True
        device.time_to_ready_min = 0.0
        device.ready_at = None
        hass.bus.async_fire(EVENT_READY, {
            "device_id": device.device_id,
            "temperature": round(float(ref_temp), 1),
            "threshold": round(threshold, 1),
        })
        _LOGGER.debug(
            "Sauna ready: %.1f°C >= %.1f°C (device %s)",
            float(ref_temp),
            threshold,
            device.device_id,
        )


def _update_ref_trend_and_eta(
    device: HarviaDeviceData,
    opts: SessionOptions,
    ext_temp_c: float | None,
) -> None:
    """Maintain the reference-temp trend and the time-to-ready estimate.

    Uses the external sensor when configured (numerator AND denominator
    from the same source — mixing the fast external sensor with the slow
    internal trend systematically skews the ETA).
    """
    import datetime as dt

    ref_temp = ext_temp_c if ext_temp_c is not None else device.current_temp
    if ref_temp is None:
        return

    now = time.monotonic()
    device._ref_temp_history.append((now, float(ref_temp)))

    if len(device._ref_temp_history) >= 2:
        t_old, temp_old = device._ref_temp_history[0]
        t_new, temp_new = device._ref_temp_history[-1]
        elapsed_min = (t_new - t_old) / 60.0
        if elapsed_min >= 0.1:
            device.ref_trend = round((temp_new - temp_old) / elapsed_min, 2)

    # ETA only while actively heating towards the threshold
    if not device._session_active or device.ready or device._cooldown_active:
        if not device._session_active:
            device.time_to_ready_min = None
            device.ready_at = None
        return

    threshold = _ready_threshold(device, opts)
    trend = device.ref_trend
    # Harvia's estimate is for its own sensor and current target. Keep the
    # reference-sensor trend for custom readiness thresholds/external sensors.
    # A partial update may omit the ETA: retain it only within its own age
    # limit, independent of unrelated pushes keeping the device available.
    if (
        device.active
        and opts.ext_sensor is None
        and ext_temp_c is None
        and opts.ready_mode != READY_MODE_FIXED
        and device.time_to_target_min is not None
        and device._time_to_target_ts is not None
        and 0 <= now - device._time_to_target_ts < DEVICE_STALE_TIMEOUT
        and device._time_to_target_context == _eta_context(device)
    ):
        device.time_to_ready_min = device.time_to_target_min
        device.ready_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(
            minutes=device.time_to_target_min,
            seconds=-(now - device._time_to_target_ts),
        )
        return

    if (
        threshold is None
        or trend is None
        or trend <= READY_TREND_MIN_C_PER_MIN
    ):
        device.time_to_ready_min = None
        device.ready_at = None
        return

    remaining_c = threshold - float(ref_temp)
    if remaining_c <= 0:
        device.time_to_ready_min = 0.0
        device.ready_at = dt.datetime.now(dt.timezone.utc)
        return
    minutes = remaining_c / trend
    device.time_to_ready_min = round(minutes, 0)
    device.ready_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(
        minutes=minutes
    )


def _update_temp_trend(device: HarviaDeviceData) -> None:
    """Calculate temperature change rate (°C/min)."""
    if device.current_temp is None:
        return

    now = time.monotonic()
    device._temp_history.append((now, device.current_temp))

    if len(device._temp_history) < 2:
        device.temp_trend = None
        return

    # Use oldest and newest readings for trend
    t_old, temp_old = device._temp_history[0]
    t_new, temp_new = device._temp_history[-1]

    elapsed_min = (t_new - t_old) / 60.0
    if elapsed_min < 0.1:  # Less than 6 seconds - too short
        return

    device.temp_trend = round((temp_new - temp_old) / elapsed_min, 2)
