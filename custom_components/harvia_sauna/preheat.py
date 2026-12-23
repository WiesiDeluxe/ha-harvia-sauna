"""Smart preheat: switch the heater on in time to be ready at a target.

Given a "ready at" datetime and a target temperature, the scheduler asks
the heating model how long the heat-up takes from the current reference
temperature, subtracts a safety buffer, and switches the heater on at the
computed start time. The estimate is recomputed periodically because the
cabin temperature drifts before the start.

Robustness:
- recompute every PREHEAT_RECOMPUTE_INTERVAL_MIN minutes
- if the start time is already in the past (or within the next interval),
  start immediately
- if the sauna is already heating when the start is due, absorb the
  schedule (consider it fulfilled)
- after starting, verify after PREHEAT_START_VERIFY_DELAY_SEC and retry up
  to PREHEAT_START_MAX_RETRIES times (Xenio requires panel re-enable after
  a door opening — remote start can silently fail, so this MUST be loud)
- a heater that came on and was switched off again before that check is
  left off: that is someone's decision, not a failed start
- on definitive failure: fire EVENT_PREHEAT_FAILED and create a
  persistent_notification
- persisted across restarts and re-armed on setup
- a start that becomes due through a change in the "Next session" field
  waits PREHEAT_FIELD_SETTLE_SEC after the last change there: the field is
  filled in two steps, and the first value may be one nobody chose
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_time,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_PREHEAT_BUFFER_MIN,
    DEFAULT_PREHEAT_BUFFER_MIN,
    DOMAIN,
    EVENT_PREHEAT_FAILED,
    EVENT_PREHEAT_STARTED,
    PREHEAT_FIELD_SETTLE_SEC,
    PREHEAT_RECOMPUTE_INTERVAL_MIN,
    PREHEAT_START_MAX_RETRIES,
    PREHEAT_START_VERIFY_DELAY_SEC,
    STORAGE_KEY_PREHEAT,
    STORAGE_VERSION,
)

_LOGGER = logging.getLogger(__name__)


class PreheatScheduler:
    """Schedule a heater start to reach a target temperature by a time."""

    def __init__(self, hass: HomeAssistant, coordinator, entry) -> None:
        """Initialize the scheduler."""
        self._hass = hass
        self._coordinator = coordinator
        self._entry = entry
        self._store: Store = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_PREHEAT}_{entry.entry_id}"
        )
        # Active schedule: {"ready_at": datetime, "target_temp": float,
        #                   "device_id": str}
        self._schedule: dict[str, Any] | None = None
        # Time shown in the datetime entity but not planned: entered in the
        # past, a date without a time, or switched off. Not persisted, so a
        # restart empties it.
        self.draft: dt.datetime | None = None
        self._draft_target: float | None = None
        self._draft_device: str | None = None
        # No start before this moment: set by a change in the datetime entity
        self._hold_until: dt.datetime | None = None
        self._planned_start: dt.datetime | None = None
        self._unsub_interval: Any = None
        self._unsub_start: Any = None
        self._unsub_updates: Any = None
        self._retries = 0
        self._started = False
        # The heater came on after our start, or was switched off from here
        self._start_answered = False

    @property
    def buffer_min(self) -> int:
        """Return the configured safety buffer in minutes."""
        return int(
            self._entry.options.get(
                CONF_PREHEAT_BUFFER_MIN, DEFAULT_PREHEAT_BUFFER_MIN
            )
        )

    @property
    def ready_at(self) -> dt.datetime | None:
        """Return the scheduled ready-at time, or None."""
        return self._schedule["ready_at"] if self._schedule else None

    @property
    def planned_start(self) -> dt.datetime | None:
        """Return the computed heater start time, or None."""
        return self._planned_start

    # ── Persistence ──────────────────────────────────────────────────

    async def async_load(self) -> None:
        """Re-arm a persisted schedule after a restart."""
        data = await self._store.async_load()
        if not data or not data.get("ready_at"):
            return
        try:
            ready_at = dt_util.parse_datetime(data["ready_at"])
        except (ValueError, TypeError):
            return
        if ready_at is None:
            return
        if ready_at <= dt_util.utcnow():
            _LOGGER.debug("Preheat: persisted schedule already past — dropping")
            await self._store.async_remove()
            return
        self._schedule = {
            "ready_at": ready_at,
            "target_temp": float(data.get("target_temp"))
            if data.get("target_temp") is not None
            else None,
            "device_id": data.get("device_id"),
        }
        # A waiting time that was running at the restart still counts
        try:
            self._hold_until = dt_util.parse_datetime(data.get("hold_until") or "")
        except (ValueError, TypeError):
            self._hold_until = None
        _LOGGER.info("Preheat: re-armed schedule for %s", ready_at.isoformat())
        self._arm_interval()
        self._recompute()
        # The entities were set up before this ran and show "nothing planned".
        # Left like that until the next poll, a date picked into the empty
        # looking field would replace the plan with midnight.
        self._coordinator.async_update_listeners()

    async def _async_persist(self) -> None:
        if self._schedule is None:
            await self._store.async_remove()
            return
        await self._store.async_save(
            {
                "ready_at": self._schedule["ready_at"].isoformat(),
                "target_temp": self._schedule["target_temp"],
                "device_id": self._schedule["device_id"],
                "hold_until": self._hold_until.isoformat()
                if self._hold_until
                else None,
            }
        )

    # ── Public API ───────────────────────────────────────────────────

    async def async_set_schedule(
        self,
        ready_at: dt.datetime,
        target_temp: float | None,
        device_id: str | None = None,
        settle: bool = False,
    ) -> None:
        """Set (or replace) the preheat schedule.

        settle=True is for values that come from the datetime entity: a start
        that is due at once then waits PREHEAT_FIELD_SETTLE_SEC, so the value
        can still be corrected. A start that is due later is not affected.
        """
        if device_id is None:
            device_id = self._default_device_id()
        if ready_at.tzinfo is None:
            ready_at = dt_util.as_utc(ready_at)
        target = target_temp
        if target is None:
            device = self._device(device_id)
            target = float(device.target_temp) if device and device.target_temp else None
        self._schedule = {
            "ready_at": ready_at,
            "target_temp": target,
            "device_id": device_id,
        }
        self.draft = None
        self._hold_until = (
            dt_util.utcnow() + dt.timedelta(seconds=PREHEAT_FIELD_SETTLE_SEC)
            if settle
            else None
        )
        self._started = False
        self._retries = 0
        await self._async_persist()
        self._arm_interval()
        self._recompute()
        self._coordinator.async_update_listeners()
        _LOGGER.info(
            "Preheat: scheduled ready-at %s (target %s°C, device %s)",
            ready_at.isoformat(),
            target,
            device_id,
        )

    async def async_cancel(self, draft: dt.datetime | None = None) -> None:
        """Cancel the active schedule."""
        self.draft = draft
        self._hold_until = None
        self._draft_target = None
        self._draft_device = None
        self._clear_timers()
        self._schedule = None
        self._planned_start = None
        self._started = False
        await self._store.async_remove()
        self._coordinator.async_update_listeners()
        _LOGGER.info("Preheat: schedule cancelled")

    async def async_disarm(self) -> None:
        """Drop the plan but keep it for async_arm: time, temperature, heater."""
        if self._schedule is None:
            return
        schedule = self._schedule
        await self.async_cancel(draft=schedule["ready_at"])
        self._draft_target = schedule["target_temp"]
        self._draft_device = schedule["device_id"]

    async def async_arm(self, device_id: str) -> None:
        """Plan the time shown in the datetime entity, also exactly midnight.

        A plan that was switched off stays with its heater, whichever switch
        turns it on: all heaters of an account share one plan.
        Without settle: the switch is a decision, not a field being filled in.
        """
        if self._schedule is not None:
            return
        if self.draft is None or self.draft <= dt_util.utcnow():
            raise HomeAssistantError(
                "Next session has no time in the future. Set a new time there "
                "first. Nothing was changed."
            )
        await self.async_set_schedule(
            self.draft, self._draft_target, self._draft_device or device_id
        )

    def async_teardown(self) -> None:
        """Remove timers (called on unload)."""
        self._clear_timers()

    # ── Internals ────────────────────────────────────────────────────

    def _default_device_id(self) -> str | None:
        data = self._coordinator.data
        if data and data.devices:
            return next(iter(data.devices))
        return None

    def _device(self, device_id: str | None):
        data = self._coordinator.data
        if not data or device_id is None:
            return None
        return data.devices.get(device_id)

    def _clear_timers(self) -> None:
        if self._unsub_interval is not None:
            self._unsub_interval()
            self._unsub_interval = None
        if self._unsub_start is not None:
            self._unsub_start()
            self._unsub_start = None
        if self._unsub_updates is not None:
            self._unsub_updates()
            self._unsub_updates = None

    def _arm_interval(self) -> None:
        if self._unsub_interval is not None:
            return
        self._unsub_interval = async_track_time_interval(
            self._hass,
            self._handle_interval,
            dt.timedelta(minutes=PREHEAT_RECOMPUTE_INTERVAL_MIN),
        )

    async def _handle_interval(self, _now: dt.datetime) -> None:
        self._recompute()

    def _recompute(self) -> None:
        """Recompute the start time and (re)arm the start trigger."""
        if self._schedule is None or self._started:
            return
        device_id = self._schedule["device_id"]
        device = self._device(device_id)
        if device is None:
            return

        ref = self._coordinator._get_external_temp_c(device)
        if ref is None and device._ext_sensor_holding and self._planned_start:
            # External sensor briefly gone (often right after a restart):
            # keep the plan instead of recomputing it from the internal
            # sensor - but still arm it below if the start is now due.
            start_at = self._planned_start
        else:
            model = getattr(self._coordinator, "heating_model", None)
            target = self._schedule["target_temp"]
            if ref is None:
                ref = device.current_temp
            if model is None or target is None or ref is None:
                return
            minutes = model.estimate_minutes(float(ref), float(target))
            if minutes is None:
                return
            total = minutes + self.buffer_min
            start_at = self._schedule["ready_at"] - dt.timedelta(minutes=total)
            self._planned_start = start_at

        now = dt_util.utcnow()
        # Start now if we're at/after the computed start, or it falls within
        # the next recompute interval (so we don't miss it between ticks).
        threshold = now + dt.timedelta(minutes=PREHEAT_RECOMPUTE_INTERVAL_MIN)

        # Already heating when the start is due? Then the schedule is
        # fulfilled. Up to 2.11.0b5 any running session absorbed it, at
        # every recompute: a plan for tomorrow morning set during this
        # evening's session was cancelled at once, without a notice.
        if device.active and start_at <= threshold:
            _LOGGER.info("Preheat: sauna already heating — schedule fulfilled")
            self._hass.async_create_background_task(
                self.async_cancel(), "harvia_preheat_absorb_cancel"
            )
            return

        if self._unsub_start is not None:
            self._unsub_start()
            self._unsub_start = None
        if start_at <= threshold:
            when = max(start_at, now)
            if self._hold_until is not None and when < self._hold_until:
                when = self._hold_until
                _LOGGER.info(
                    "Preheat: start is due, held until %s after a change in "
                    "Next session",
                    when.isoformat(),
                )
            self._unsub_start = async_track_point_in_time(
                self._hass, self._handle_start, when
            )
            _LOGGER.debug("Preheat: start armed for %s", when.isoformat())

    async def _handle_start(self, _now: dt.datetime) -> None:
        """Fire the heater start and begin verification."""
        self._unsub_start = None
        if self._schedule is None or self._started:
            return
        self._started = True
        self._start_answered = False
        if self._unsub_updates is None:
            self._unsub_updates = self._coordinator.async_add_listener(
                self._handle_update
            )
        await self._async_attempt_start()

    @callback
    def _handle_update(self) -> None:
        """Remember that the heater came on after our start."""
        if self._started and self._schedule is not None:
            device = self._device(self._schedule["device_id"])
            if device is not None and device.active:
                self._start_answered = True

    @callback
    def async_heater_switched_off(self, device_id: str) -> None:
        """Do not start again after a switch-off sent from Home Assistant."""
        if self._started and (self._schedule or {}).get("device_id") == device_id:
            self._start_answered = True

    async def _async_attempt_start(self) -> None:
        schedule = self._schedule
        if schedule is None:
            return
        device_id = schedule["device_id"]
        payload: dict[str, Any] = {"active": 1}
        if schedule["target_temp"] is not None:
            payload["targetTemp"] = int(schedule["target_temp"])
        _LOGGER.info(
            "Preheat: starting heater (device %s, attempt %d)",
            device_id,
            self._retries + 1,
        )
        try:
            await self._coordinator.async_request_state_change(
                device_id, payload
            )
        except Exception as err:  # noqa: BLE001 - surfaced via retry/event
            _LOGGER.warning("Preheat: start command failed: %s", err)
        self._unsub_start = async_call_later(
            self._hass, PREHEAT_START_VERIFY_DELAY_SEC, self._handle_verify
        )

    async def _handle_verify(self, _now: dt.datetime) -> None:
        self._unsub_start = None
        if self._schedule is None:
            return
        device = self._device(self._schedule["device_id"])
        if device is not None and device.active:
            _LOGGER.info("Preheat: heater confirmed running")
            self._hass.bus.async_fire(
                EVENT_PREHEAT_STARTED,
                {
                    "device_id": self._schedule["device_id"],
                    "target_temp": self._schedule["target_temp"],
                    "ready_at": self._schedule["ready_at"].isoformat(),
                },
            )
            await self.async_cancel()
            return

        if self._start_answered:
            _LOGGER.info("Preheat: heater was switched off again, not restarted")
            await self.async_cancel()
            return

        self._retries += 1
        if self._retries < PREHEAT_START_MAX_RETRIES:
            _LOGGER.warning(
                "Preheat: heater not running yet — retry %d/%d",
                self._retries,
                PREHEAT_START_MAX_RETRIES,
            )
            await self._async_attempt_start()
            return

        # Definitive failure
        device_id = self._schedule["device_id"]
        _LOGGER.error(
            "Preheat: heater failed to start after %d attempts (device %s)",
            PREHEAT_START_MAX_RETRIES,
            device_id,
        )
        self._hass.bus.async_fire(
            EVENT_PREHEAT_FAILED,
            {
                "device_id": device_id,
                "target_temp": self._schedule["target_temp"],
                "ready_at": self._schedule["ready_at"].isoformat(),
                "reason": "heater_not_running_after_retries",
            },
        )
        self._hass.async_create_background_task(
            self._hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": "Sauna-Vorheizen fehlgeschlagen",
                    "message": (
                        "Die Sauna konnte nicht automatisch gestartet werden. "
                        "Möglicherweise ist die Fernsteuerung am Panel nicht "
                        "freigegeben (z. B. nach einer Türöffnung). Bitte am "
                        "Panel prüfen."
                    ),
                    "notification_id": f"{DOMAIN}_preheat_failed_{device_id}",
                },
                blocking=False,
            ),
            "harvia_preheat_failed_notification",
        )
        await self.async_cancel()
