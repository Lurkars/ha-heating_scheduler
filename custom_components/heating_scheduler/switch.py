"""Manual mode switch for the Heating Scheduler.

While on, the engine keeps evaluating schedules (so the card still shows each
schedule's live state) but never touches a thermostat - neither schedules nor
the "no schedule active" fallback are applied. Like the behaviour selects it is
a plain entity, so it is restored across restarts and can be toggled from any
dashboard or automation.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN, MANUAL_MODE_ENTITY_ID


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the Heating Scheduler manual mode switch."""
    async_add_entities([_ManualModeSwitch(entry)])


class _ManualModeSwitch(SwitchEntity, RestoreEntity):
    """Pause all schedules so thermostats can be controlled by hand."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "manual_mode"
    _attr_is_on = False

    def __init__(self, entry: ConfigEntry) -> None:
        self.entity_id = MANUAL_MODE_ENTITY_ID
        self._attr_unique_id = f"{entry.entry_id}_manual_mode"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Heating Scheduler",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        """Restore the previous state, if any."""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is not None:
            self._attr_is_on = last_state.state == STATE_ON

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enter manual mode."""
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Leave manual mode; the engine re-applies the active schedules."""
        self._attr_is_on = False
        self.async_write_ha_state()
