"""Switch platform for the VIPA PLC integration."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_ADDRESS_OFF,
    CONF_ADDRESS_ON,
    CONF_ADDRESS_STATE,
    CONF_ENTITIES,
    CONF_ENTITY_NAME,
    CONF_ENTITY_TYPE,
    CONF_PULSE_DURATION,
    DEFAULT_PULSE_DURATION,
    DOMAIN,
    ENTITY_TYPE_SWITCH,
    STATE_CONFIRM_TIMEOUT,
)
from .coordinator import VipaPlcCoordinator
from .plc_client import PLCClient, PLCCommunicationError

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up switch entities for this config entry."""
    entry_data = hass.data[DOMAIN][entry.entry_id]
    client: PLCClient = entry_data["client"]
    coordinator: VipaPlcCoordinator = entry_data["coordinator"]

    entity_configs = entry.options.get(CONF_ENTITIES, [])
    entities = [
        VipaSwitch(coordinator, client, entry, cfg)
        for cfg in entity_configs
        if cfg.get(CONF_ENTITY_TYPE) == ENTITY_TYPE_SWITCH
    ]
    async_add_entities(entities)


class VipaSwitch(CoordinatorEntity[VipaPlcCoordinator], SwitchEntity, RestoreEntity):
    """A switch entity that sends ON/OFF impulses to the PLC.

    If address_state is configured, the switch reads its state from the PLC
    via the coordinator. Otherwise it operates in optimistic mode.
    """

    def __init__(
        self,
        coordinator: VipaPlcCoordinator,
        client: PLCClient,
        entry: ConfigEntry,
        cfg: dict[str, Any],
    ) -> None:
        super().__init__(coordinator)
        self._client = client
        self._entry = entry
        self._cfg = cfg
        self._address_on: str = cfg[CONF_ADDRESS_ON]
        self._address_off: str = cfg[CONF_ADDRESS_OFF]
        self._address_state: str | None = cfg.get(CONF_ADDRESS_STATE) or None
        self._pulse_duration: float = cfg.get(CONF_PULSE_DURATION, DEFAULT_PULSE_DURATION)

        entity_id_safe = cfg["id"].replace("-", "_")
        self._attr_unique_id = f"{entry.entry_id}_{entity_id_safe}"
        self._attr_name = cfg[CONF_ENTITY_NAME]
        self._attr_has_entity_name = False

        # Optimistic mode when no state address is configured
        self._attr_assumed_state = self._address_state is None
        self._optimistic_state: bool = False

        # Commanded state, shown until the PLC confirms it or the timeout expires
        self._pending: bool | None = None
        self._commands = 0
        self._pulse_lock = asyncio.Lock()
        self._confirm_unsub: Callable[[], None] | None = None

    async def async_added_to_hass(self) -> None:
        """Restore last known state on startup (optimistic mode only)."""
        await super().async_added_to_hass()
        if self._address_state is not None:
            return
        last_state = await self.async_get_last_state()
        if last_state is not None:
            self._optimistic_state = last_state.state == "on"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info so this entity appears under the PLC device."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._entry.entry_id)},
            name=self._entry.title,
            manufacturer="VIPA / YASKAWA",
            model="SPEED7 CPU",
        )

    @property
    def is_on(self) -> bool | None:
        """Return the switch state."""
        if self._pending is not None:
            return self._pending
        if self._address_state is None:
            return self._optimistic_state
        if self.coordinator.data is None:
            return None
        value = self.coordinator.data.get(self._address_state)
        if value is None:
            return None
        return bool(value)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on by pulsing the ON address."""
        await self._async_switch(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off by pulsing the OFF address."""
        await self._async_switch(False)

    async def _async_switch(self, target: bool) -> None:
        """Show the target state at once, pulse the PLC, then confirm the state."""
        address = self._address_on if target else self._address_off
        _LOGGER.debug("Switch '%s' -> %s – pulsing %s", self._attr_name, target, address)
        self._cancel_confirm_timeout()
        self._commands += 1
        self._pending = target
        self.async_write_ha_state()
        try:
            async with self._pulse_lock:  # never overlap ON and OFF pulses
                await self.hass.async_add_executor_job(
                    self._client.pulse_bool, address, self._pulse_duration
                )
            if self._address_state is None:
                self._optimistic_state = target
        except BaseException as exc:
            self._commands -= 1
            if self._commands == 0:
                self._drop_pending()
            if isinstance(exc, PLCCommunicationError):
                raise HomeAssistantError(
                    f"Failed to turn {'on' if target else 'off'} {self._attr_name}: {exc}"
                ) from exc
            raise
        self._commands -= 1
        if self._commands:
            return  # a newer command is under way and will confirm the state
        if self._address_state is None:
            self._drop_pending()
            return
        self._cancel_confirm_timeout()
        self._confirm_unsub = async_call_later(
            self.hass, STATE_CONFIRM_TIMEOUT, self._async_confirm_timeout
        )
        # Not async_request_refresh(): its debouncer delays follow-up commands.
        await self.coordinator.async_refresh()
        self._handle_coordinator_update()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Release the pending state once the PLC reports it."""
        if (
            self._pending is not None
            and self._commands == 0
            and self._address_state is not None
            and (self.coordinator.data or {}).get(self._address_state) == self._pending
        ):
            self._cancel_confirm_timeout()
            self._pending = None
        super()._handle_coordinator_update()

    @callback
    def _async_confirm_timeout(self, _now: Any) -> None:
        """Fall back to the real state if the PLC never confirmed the command."""
        self._confirm_unsub = None
        _LOGGER.debug("Switch '%s': no confirmation from PLC", self._attr_name)
        self._drop_pending()

    @callback
    def _drop_pending(self) -> None:
        self._pending = None
        self.async_write_ha_state()

    @callback
    def _cancel_confirm_timeout(self) -> None:
        if self._confirm_unsub is not None:
            self._confirm_unsub()
            self._confirm_unsub = None

    async def async_will_remove_from_hass(self) -> None:
        """Clean up the confirmation timer."""
        self._cancel_confirm_timeout()
        await super().async_will_remove_from_hass()
