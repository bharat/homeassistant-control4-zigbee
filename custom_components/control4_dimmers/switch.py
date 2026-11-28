"""
Switch platform for Control4 Dimmers.

Creates a plain on/off load entity for relay-only devices (the switch
type, e.g. C4-SW120277, issue #189). These devices drive a load but
cannot dim it, so they get a switch entity and never a light entity:
a light would render a brightness slider the hardware ignores.

Also creates the "Ambient light push" setting on every device with an
ambient light sensor.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.const import STATE_ON, EntityCategory
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DEVICE_TYPE_OUTLET, DEVICE_TYPE_SWITCH, DOMAIN, LOGGER

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .manager import Control4Manager


def _effective_type(manager: Control4Manager, ieee: str) -> str | None:
    """Return the stored override if any, else the detected type."""
    config = manager.store.get_device(ieee)
    state = manager.devices.get(ieee)
    if config and config.effective_type:
        return config.effective_type
    return state.device_type if state else None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Control4 relay load switch entities from a config entry."""
    runtime = hass.data[DOMAIN].get(entry.entry_id)
    if runtime is None:
        return

    manager: Control4Manager = runtime["manager"]
    known: set[str] = set()
    known_push: set[str] = set()

    def _check_new_switches() -> None:
        new: list[SwitchEntity] = []
        for ieee, state in manager.devices.items():
            # The outlet has no ambient light sensor (amb answers n01).
            if ieee not in known_push and state.device_type != DEVICE_TYPE_OUTLET:
                known_push.add(ieee)
                new.append(
                    Control4AmbientPushSwitch(
                        manager=manager,
                        ieee_address=ieee,
                        friendly_name=state.friendly_name,
                        model_id=state.model_id,
                    )
                )
            if ieee in known:
                continue
            device_type = _effective_type(manager, ieee)
            # Before the type is known (it arrives in the device's state,
            # which a reload of this integration doesn't bring back),
            # recreate the switch the registry remembers.
            if device_type != DEVICE_TYPE_SWITCH and (
                device_type is not None
                or not manager.is_registered("switch", f"{ieee}_switch")
            ):
                continue
            known.add(ieee)
            new.append(
                Control4LoadSwitch(
                    manager=manager,
                    ieee_address=ieee,
                    friendly_name=state.friendly_name,
                    model_id=state.model_id,
                )
            )
        if new:
            async_add_entities(new)
            LOGGER.debug("Added %d switch entities", len(new))

    _check_new_switches()
    manager.add_listener(_check_new_switches)


class Control4LoadSwitch(SwitchEntity, RestoreEntity):
    """A switch entity representing a relay-only load (no brightness)."""

    # Push-based: the manager listener below writes state.
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "Load"
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(
        self,
        manager: Control4Manager,
        ieee_address: str,
        friendly_name: str,
        model_id: str,
    ) -> None:
        """Initialize the load switch entity."""
        self._manager = manager
        self._ieee = ieee_address
        self._unsub_listener: Callable[[], None] | None = None
        self._restored_on: bool | None = None
        self._attr_unique_id = f"{ieee_address}_switch"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, ieee_address)},
            "name": friendly_name,
            "manufacturer": "Control4",
            "model": model_id or None,
        }
        self._sync_state()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose ieee_address so the card and services can resolve the device."""
        return {"ieee_address": self._ieee}

    async def async_added_to_hass(self) -> None:
        """Restore the last state and subscribe to manager updates."""
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            self._restored_on = last.state == STATE_ON
        self._sync_state()
        self._unsub_listener = self._manager.add_listener(self._on_manager_update)

    async def async_will_remove_from_hass(self) -> None:
        """Unsubscribe from manager updates."""
        if self._unsub_listener:
            self._unsub_listener()
            self._unsub_listener = None

    def _on_manager_update(self) -> None:
        """Refresh state from the device when MQTT data arrives."""
        self._sync_state()
        self.async_write_ha_state()

    def _sync_state(self) -> None:
        """Read the current on/off state from DeviceState."""
        device = self._manager.devices.get(self._ieee)
        if device is None:
            self._attr_available = False
            return
        # A device re-typed away from switch (override or re-detection)
        # keeps its entity but goes unavailable rather than lying about a
        # load it no longer models. A type not known yet (see
        # async_setup_entry) keeps it available.
        device_type = _effective_type(self._manager, self._ieee)
        self._attr_available = device.available and device_type in (
            DEVICE_TYPE_SWITCH,
            None,
        )
        # Until the device reports, show the state it had before.
        if device.state is None:
            self._attr_is_on = self._restored_on
        else:
            self._attr_is_on = device.state == "ON"

    async def async_turn_on(self, **kwargs: Any) -> None:  # noqa: ARG002
        """Turn on the load. Same state write the lights use, minus brightness."""
        self._attr_is_on = True
        await self._manager.async_send_mqtt(self._ieee, {"state": "ON"})
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:  # noqa: ARG002
        """Turn off the load."""
        self._attr_is_on = False
        await self._manager.async_send_mqtt(self._ieee, {"state": "OFF"})
        self.async_write_ha_state()


class Control4AmbientPushSwitch(SwitchEntity):
    """
    Whether the device pushes its ambient light reading when it changes.

    Off by default, since push adds Zigbee traffic. With it off, the
    reading is read once when Home Assistant starts and when this is
    turned off, and not polled.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "Ambient light push"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:brightness-auto"

    def __init__(
        self,
        manager: Control4Manager,
        ieee_address: str,
        friendly_name: str,
        model_id: str,
    ) -> None:
        """Initialize the ambient light push switch."""
        self._manager = manager
        self._ieee = ieee_address
        self._unsub_listener: Callable[[], None] | None = None
        self._attr_unique_id = f"{ieee_address}_ambient_push"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, ieee_address)},
            "name": friendly_name,
            "manufacturer": "Control4",
            "model": model_id or None,
        }

    @property
    def available(self) -> bool:
        """Return False for a device without a sensor, such as the outlet."""
        return self._manager.has_ambient_sensor(self._ieee)

    @property
    def is_on(self) -> bool:
        """Return whether push is turned on."""
        return self._manager.ambient_push_enabled(self._ieee)

    async def async_turn_on(self, **kwargs: Any) -> None:  # noqa: ARG002
        """Turn on ambient light push."""
        await self._manager.async_set_ambient_push(self._ieee, enabled=True)

    async def async_turn_off(self, **kwargs: Any) -> None:  # noqa: ARG002
        """Turn off ambient light push."""
        await self._manager.async_set_ambient_push(self._ieee, enabled=False)

    async def async_added_to_hass(self) -> None:
        """Subscribe to manager updates."""
        self._unsub_listener = self._manager.add_listener(self._on_manager_update)

    async def async_will_remove_from_hass(self) -> None:
        """Unsubscribe from manager updates."""
        if self._unsub_listener:
            self._unsub_listener()
            self._unsub_listener = None

    def _on_manager_update(self) -> None:
        """Refresh state when the manager reports new data."""
        self.async_write_ha_state()
