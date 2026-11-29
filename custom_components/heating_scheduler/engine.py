"""Evaluate heating schedules and apply them to climate entities.

Priority model: schedules are evaluated in list order, and the *last* schedule
in the list that currently matches (weekday, time window, conditions met,
enabled) wins for a given climate entity. This gives a simple "last one
overwrites" behaviour without needing an explicit priority field - reordering
schedules in the UI is how you change precedence.

Two global behaviours are controlled by select entities (see select.py) so
they can be changed live from any dashboard:

- "Ohne aktiven Plan" (no_schedule_action): if no schedule currently matches a
  managed entity, either force it to "off" (default) or leave it untouched.
- "Plandurchsetzung" (enforcement): "Plan erzwingen" (default) re-applies the
  active target every evaluation, overriding manual changes within minutes.
  "Manuelle Änderung respektieren" only applies a target when it actually
  changes (a different schedule/fallback takes over), so a manual change made
  while a schedule is active is left alone until the next transition.

A third switch, "Manueller Modus" (manual_mode), pauses applying entirely:
schedules are still evaluated (the card keeps showing their live state), but
no thermostat is touched - not even by the off-fallback. When it's turned off
again, the currently active targets are applied right away, regardless of the
enforcement setting.

Conditions use the exact same format and evaluation as automation conditions
(state, numeric_state, template, time, sun, and/or/not, ...), via Home
Assistant's own condition helpers.

The target temperature is either a fixed value or read from an entity
(input_number, number, temperature sensor) via `temperature_entity`, so it can
be driven by a variable instead of being hardcoded into the schedule.

Re-evaluation happens every minute and whenever any entity referenced by a
schedule's conditions or as its temperature entity - or either behaviour
select - changes state, so e.g.
"Kinder zuhause" turning off mid-window takes effect immediately instead of
waiting for the next scheduled boundary. Template conditions don't expose
their entities, so they are only picked up by the minute tick.
"""
from __future__ import annotations

import copy
import logging
from collections.abc import Callable
from datetime import datetime, time as dt_time
from typing import Any

import voluptuous as vol
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import condition, config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.util import dt as dt_util

from .const import (
    ENFORCEMENT_ENTITY_ID,
    ENFORCEMENT_FORCE,
    ENFORCEMENT_RESPECT_MANUAL,
    MANUAL_MODE_ENTITY_ID,
    NO_SCHEDULE_ACTION_ENTITY_ID,
    NO_SCHEDULE_OFF,
    SIGNAL_STATUS_UPDATED,
)
from .store import ScheduleStore

_LOGGER = logging.getLogger(__name__)

_FALLBACK_OFF_SOURCE = "__fallback_off__"


async def async_validate_conditions(
    hass: HomeAssistant, raw_conditions: list[dict[str, Any]]
) -> list[Any]:
    """Validate automation-style conditions, the same way automations do.

    Raises vol.Invalid or HomeAssistantError if a condition is invalid. The
    raw input is left untouched, so it can be stored as entered.
    """
    conditions = cv.CONDITIONS_SCHEMA(copy.deepcopy(raw_conditions))
    return await condition.async_validate_conditions_config(hass, conditions)


def _never_met(variables: Any = None) -> bool:
    return False


def _parse_time(value: str) -> dt_time:
    hour, minute = value.split(":")
    return dt_time(int(hour), int(minute))


def _in_window(now: dt_time, start: dt_time, end: dt_time) -> bool:
    """Return whether `now` falls in [start, end), handling overnight spans."""
    if start == end:
        return True
    if start < end:
        return start <= now < end
    return now >= start or now < end


def _matching_weekday(now: datetime, start: dt_time, end: dt_time) -> int:
    """Return the weekday (0=Mon) the currently active window belongs to.

    For an overnight window (e.g. 22:00-06:00), the hours after midnight still
    belong to the weekday the window started on.
    """
    if start <= end or now.time() >= start:
        return now.weekday()
    return (now.weekday() - 1) % 7


class SchedulerEngine:
    """Evaluate heating schedules and drive climate entities."""

    def __init__(self, hass: HomeAssistant, store: ScheduleStore) -> None:
        self.hass = hass
        self.store = store
        self._unsub_time = None
        self._unsub_state = None
        self._last_commanded: dict[str, tuple[str, str, float | None]] = {}
        self._checkers: dict[str, Callable[..., bool]] = {}
        self._condition_entities: set[str] = set()
        # Schedule id -> {"in_window", "conditions_met", "active_entities"},
        # pushed to the card so it can show each schedule's live state.
        self.status: dict[str, dict[str, Any]] = {}

    async def async_start(self) -> None:
        """Start periodic evaluation and condition-entity tracking."""
        self._unsub_time = async_track_time_change(
            self.hass, self._handle_time_tick, second=0
        )
        await self._async_build_checkers()
        self._resubscribe_conditions()
        await self.async_evaluate()

    @callback
    def async_stop(self) -> None:
        """Stop all listeners."""
        if self._unsub_time:
            self._unsub_time()
            self._unsub_time = None
        if self._unsub_state:
            self._unsub_state()
            self._unsub_state = None

    async def async_reload(self) -> None:
        """Call after schedules were changed via the frontend."""
        await self._async_build_checkers()
        self._resubscribe_conditions()
        await self.async_evaluate()

    async def _async_build_checkers(self) -> None:
        """Compile every schedule's conditions into a checker function."""
        checkers: dict[str, Callable[..., bool]] = {}
        entities: set[str] = set()

        for schedule in self.store.schedules:
            # Not a condition, but changes to it must re-apply the target too.
            if schedule.get("temperature_entity"):
                entities.add(schedule["temperature_entity"])

            raw_conditions = schedule.get("conditions", [])
            if not raw_conditions:
                continue
            name = f"Heating schedule '{schedule['name']}'"
            try:
                validated = await async_validate_conditions(self.hass, raw_conditions)
                checker = await condition.async_conditions_from_config(
                    self.hass, validated, _LOGGER, name
                )
            except (vol.Invalid, HomeAssistantError) as err:
                # Never let a broken schedule apply - treat it as "not met".
                _LOGGER.warning("Invalid conditions in %s: %s", name, err)
                checker = _never_met
            else:
                for config in validated:
                    entities |= condition.async_extract_entities(config)
            checkers[schedule["id"]] = checker

        self._checkers = checkers
        self._condition_entities = entities

    def _check_conditions(self, schedule: dict[str, Any]) -> bool:
        checker = self._checkers.get(schedule["id"])
        if checker is None:
            # Not compiled (yet) - only safe to treat as met without conditions.
            return not schedule.get("conditions")
        try:
            return checker(None)
        except HomeAssistantError as err:
            _LOGGER.warning(
                "Error evaluating conditions of %s: %s", schedule["name"], err
            )
            return False

    def _resubscribe_conditions(self) -> None:
        if self._unsub_state:
            self._unsub_state()
            self._unsub_state = None

        condition_entities = sorted(
            self._condition_entities
            | {NO_SCHEDULE_ACTION_ENTITY_ID, ENFORCEMENT_ENTITY_ID, MANUAL_MODE_ENTITY_ID}
        )
        self._unsub_state = async_track_state_change_event(
            self.hass, condition_entities, self._handle_condition_change
        )

    @callback
    def _handle_time_tick(self, now: datetime) -> None:
        self.hass.async_create_task(self.async_evaluate(now))

    @callback
    def _handle_condition_change(self, event) -> None:
        self.hass.async_create_task(self.async_evaluate())

    async def async_evaluate(self, now: datetime | None = None) -> None:
        """Re-evaluate every scheduled climate entity and apply the winner."""
        now = now or dt_util.now()

        # Evaluate each schedule's time window and conditions once per run,
        # not per entity.
        status = {
            schedule["id"]: {
                "in_window": self._in_schedule_window(schedule, now),
                "conditions_met": self._check_conditions(schedule),
                "active_entities": [],
            }
            for schedule in self.store.schedules
        }

        entities = sorted(
            {
                entity_id
                for schedule in self.store.schedules
                for entity_id in schedule.get("entities", [])
            }
        )

        targets = []
        for entity_id in entities:
            winner = self._find_winner(entity_id, status)
            if winner is not None:
                status[winner["id"]]["active_entities"].append(entity_id)
            targets.append((entity_id, self._resolve_target(winner)))

        if status != self.status:
            self.status = status
            async_dispatcher_send(self.hass, SIGNAL_STATUS_UPDATED, status)

        if self._manual_mode():
            # Forget what was commanded, so leaving manual mode re-applies the
            # active targets even with "respect manual changes".
            self._last_commanded.clear()
            return

        for entity_id, target in targets:
            if target is not None:
                await self._maybe_apply(entity_id, target)

    @staticmethod
    def _in_schedule_window(schedule: dict[str, Any], now: datetime) -> bool:
        """Return whether weekday and time window of a schedule match now."""
        start = _parse_time(schedule["time_from"])
        end = _parse_time(schedule["time_to"])
        if not _in_window(now.time(), start, end):
            return False
        return _matching_weekday(now, start, end) in schedule.get("weekdays", [])

    def _find_winner(
        self, entity_id: str, status: dict[str, dict[str, Any]]
    ) -> dict[str, Any] | None:
        for schedule in reversed(self.store.schedules):
            if not schedule.get("enabled", True):
                continue
            if entity_id not in schedule.get("entities", []):
                continue

            schedule_status = status[schedule["id"]]
            if schedule_status["in_window"] and schedule_status["conditions_met"]:
                return schedule
        return None

    def _resolve_target(
        self, winner: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Turn a winning schedule (or the lack of one) into a concrete target."""
        if winner is not None:
            return {
                "source": winner["id"],
                "mode": winner["mode"],
                "temperature": self._resolve_temperature(winner),
            }

        no_schedule_state = self.hass.states.get(NO_SCHEDULE_ACTION_ENTITY_ID)
        no_schedule_action = (
            no_schedule_state.state if no_schedule_state else NO_SCHEDULE_OFF
        )
        if no_schedule_action == NO_SCHEDULE_OFF:
            return {"source": _FALLBACK_OFF_SOURCE, "mode": "off", "temperature": None}
        return None

    def _resolve_temperature(self, schedule: dict[str, Any]) -> float | None:
        """Return the fixed temperature, or the current value of its entity.

        An unavailable or non-numeric entity yields None, so only the mode is
        applied and the thermostat keeps its current setpoint.
        """
        entity_id = schedule.get("temperature_entity")
        if not entity_id:
            return schedule.get("temperature")

        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            _LOGGER.debug(
                "Temperature entity %s of %s has no value", entity_id, schedule["name"]
            )
            return None
        try:
            return float(state.state)
        except ValueError:
            _LOGGER.warning(
                "Temperature entity %s of %s is not numeric: %s",
                entity_id,
                schedule["name"],
                state.state,
            )
            return None

    def _manual_mode(self) -> bool:
        state = self.hass.states.get(MANUAL_MODE_ENTITY_ID)
        return state is not None and state.state == STATE_ON

    def _enforcement(self) -> str:
        state = self.hass.states.get(ENFORCEMENT_ENTITY_ID)
        return state.state if state else ENFORCEMENT_FORCE

    async def _maybe_apply(self, entity_id: str, target: dict[str, Any]) -> None:
        desired_key = (target["source"], target["mode"], target["temperature"])

        if self._enforcement() == ENFORCEMENT_RESPECT_MANUAL:
            if self._last_commanded.get(entity_id) == desired_key:
                # Same schedule/fallback as last time we actively commanded -
                # any drift since then is a manual change we intentionally
                # leave alone until the target itself changes.
                return

        await self._apply(entity_id, target)
        self._last_commanded[entity_id] = desired_key

    async def _apply(self, entity_id: str, target: dict[str, Any]) -> None:
        mode = target["mode"]
        temperature = target.get("temperature")

        state = self.hass.states.get(entity_id)
        if state is None:
            _LOGGER.debug("Skipping unknown entity %s", entity_id)
            return

        if state.state != mode:
            await self.hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {"entity_id": entity_id, "hvac_mode": mode},
                blocking=True,
            )

        if mode != "off" and temperature is not None:
            current_temp = state.attributes.get("temperature")
            if current_temp != temperature:
                try:
                    await self.hass.services.async_call(
                        "climate",
                        "set_temperature",
                        {"entity_id": entity_id, "temperature": temperature},
                        blocking=True,
                    )
                except HomeAssistantError as err:
                    # E.g. a variable outside the thermostat's min/max range -
                    # must not stop the remaining thermostats from being set.
                    _LOGGER.warning(
                        "Could not set %s to %s °C: %s", entity_id, temperature, err
                    )
