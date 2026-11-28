"""Tests for the ambient light sensor and its push settings."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.sensor import SensorStateClass
from homeassistant.exceptions import HomeAssistantError

from custom_components.control4_dimmers.const import DOMAIN
from custom_components.control4_dimmers.manager import Control4Manager
from custom_components.control4_dimmers.models import DeviceConfig, DeviceState
from custom_components.control4_dimmers.number import (
    Control4AmbientCooldownNumber,
)
from custom_components.control4_dimmers.number import (
    async_setup_entry as number_async_setup_entry,
)
from custom_components.control4_dimmers.sensor import Control4AmbientLightSensor
from custom_components.control4_dimmers.switch import (
    Control4AmbientPushSwitch,
)
from custom_components.control4_dimmers.switch import (
    async_setup_entry as switch_async_setup_entry,
)

from .conftest import IEEE_DIMMER, IEEE_KEYPAD, make_bridge_device

READ = {"c4_query": "c4.dmx.amb 00"}


def _add(manager: Control4Manager, state: DeviceState) -> None:
    manager.devices[state.ieee_address] = state


def _sensor(manager: Control4Manager) -> Control4AmbientLightSensor:
    return Control4AmbientLightSensor(
        manager=manager,
        ieee_address=IEEE_DIMMER,
        friendly_name="Kitchen",
        model_id="C4-APD120",
    )


def _push_switch(manager: Control4Manager) -> Control4AmbientPushSwitch:
    entity = Control4AmbientPushSwitch(
        manager=manager,
        ieee_address=IEEE_DIMMER,
        friendly_name="Kitchen",
        model_id="C4-APD120",
    )
    entity.async_write_ha_state = MagicMock()
    return entity


def _sent(manager: Control4Manager) -> list[dict]:
    return [call.args[1] for call in manager.async_send_mqtt.await_args_list]


def _no_tasks(manager: Control4Manager) -> None:
    """Keep the read queue from starting a real background task."""
    manager._hass.async_create_background_task = MagicMock(
        side_effect=lambda coro, _name: coro.close()
    )


class TestSensor:
    def test_raw_reading_without_unit(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        """The value is the raw 0-255 reading, with no lux class or unit."""
        _add(manager, dimmer_state)
        sensor = _sensor(manager)
        assert sensor.device_class is None
        assert sensor.native_unit_of_measurement is None
        assert sensor.state_class is SensorStateClass.MEASUREMENT

        dimmer_state.update_from_mqtt({"ambient_light": 177})
        assert sensor.native_value == 177
        assert sensor.available

    def test_unavailable_on_the_outlet(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        """A device without a sensor shows unavailable, not unknown."""
        dimmer_state.device_type = "outlet"
        _add(manager, dimmer_state)
        assert not _sensor(manager).available


class TestPushSwitchSetup:
    async def test_created_for_devices_with_a_sensor(
        self,
        manager: Control4Manager,
        dimmer_state: DeviceState,
        keypad_state: DeviceState,
        mock_hass: MagicMock,
        mock_entry: MagicMock,
    ) -> None:
        """Dimmers and keypads get the setting, off by default, once each."""
        _add(manager, dimmer_state)
        _add(manager, keypad_state)
        mock_hass.data = {DOMAIN: {mock_entry.entry_id: {"manager": manager}}}
        added: list = []
        await switch_async_setup_entry(mock_hass, mock_entry, added.extend)
        manager.notify_listeners()

        push = [e for e in added if isinstance(e, Control4AmbientPushSwitch)]
        assert {e.unique_id for e in push} == {
            f"{IEEE_DIMMER}_ambient_push",
            f"{IEEE_KEYPAD}_ambient_push",
        }
        assert not any(e.is_on for e in push)

    async def test_not_created_for_the_outlet(
        self,
        manager: Control4Manager,
        dimmer_state: DeviceState,
        mock_hass: MagicMock,
        mock_entry: MagicMock,
    ) -> None:
        dimmer_state.device_type = "outlet"
        _add(manager, dimmer_state)
        mock_hass.data = {DOMAIN: {mock_entry.entry_id: {"manager": manager}}}
        added: list = []
        await switch_async_setup_entry(mock_hass, mock_entry, added.extend)
        assert not any(isinstance(e, Control4AmbientPushSwitch) for e in added)

    def test_unavailable_if_the_device_becomes_an_outlet(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        _add(manager, dimmer_state)
        entity = _push_switch(manager)
        assert entity.available
        dimmer_state.device_type = "outlet"
        assert not entity.available


class TestPushSwitchWrites:
    async def test_turn_on_writes_cooldown_then_push_mode(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        """On sets a 60 s cooldown first, then push-on-change, and is saved."""
        _add(manager, dimmer_state)
        manager.async_send_mqtt = AsyncMock()
        entity = _push_switch(manager)
        with patch.object(manager.store, "async_save", AsyncMock()) as save:
            await entity.async_turn_on()

        assert _sent(manager) == [
            {"c4_cmd": "c4.dmx.amb 04 0000ea60"},
            {"c4_cmd": "c4.dmx.amb 01 02"},
        ]
        save.assert_awaited_once()
        assert entity.is_on
        config = manager.store.get_device(IEEE_DIMMER)
        assert config is not None
        assert config.ambient_push
        # A config made just for this flag still records the live type.
        assert config.device_type == "dimmer"
        assert config.slots == []

    async def test_turn_off_restores_mode_00_and_reads_once(
        self,
        manager: Control4Manager,
        dimmer_state: DeviceState,
        dimmer_config: DeviceConfig,
    ) -> None:
        """Off writes 01 00 back and reads the level, keeping other config."""
        _add(manager, dimmer_state)
        dimmer_config.ambient_push = True
        manager.store.devices[IEEE_DIMMER] = dimmer_config
        manager.async_send_mqtt = AsyncMock()
        entity = _push_switch(manager)
        assert entity.is_on
        with patch.object(manager.store, "async_save", AsyncMock()):
            await entity.async_turn_off()

        assert _sent(manager) == [{"c4_cmd": "c4.dmx.amb 01 00"}, READ]
        assert not entity.is_on
        assert len(manager.store.get_device(IEEE_DIMMER).slots) == 2

    async def test_failed_read_after_off_still_saves(
        self,
        manager: Control4Manager,
        dimmer_state: DeviceState,
        dimmer_config: DeviceConfig,
    ) -> None:
        """Once 01 00 is written, push shows off even if the read fails."""
        _add(manager, dimmer_state)
        dimmer_config.ambient_push = True
        manager.store.devices[IEEE_DIMMER] = dimmer_config
        manager.async_send_mqtt = AsyncMock(
            side_effect=[None, HomeAssistantError("down")]
        )
        entity = _push_switch(manager)
        with patch.object(manager.store, "async_save", AsyncMock()) as save:
            await entity.async_turn_off()

        assert _sent(manager) == [{"c4_cmd": "c4.dmx.amb 01 00"}, READ]
        save.assert_awaited_once()
        assert not entity.is_on

    async def test_failed_write_is_not_saved(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        """A publish that fails leaves the setting as it was."""
        _add(manager, dimmer_state)
        manager.async_send_mqtt = AsyncMock(side_effect=HomeAssistantError("down"))
        entity = _push_switch(manager)
        with (
            patch.object(manager.store, "async_save", AsyncMock()) as save,
            pytest.raises(HomeAssistantError),
        ):
            await entity.async_turn_on()
        save.assert_not_awaited()
        assert not entity.is_on

    async def test_unknown_device_raises(self, manager: Control4Manager) -> None:
        with pytest.raises(HomeAssistantError):
            await manager.async_set_ambient_push(IEEE_DIMMER, enabled=True)


class TestStartupRead:
    def test_read_queued_once_per_device(
        self,
        manager: Control4Manager,
        dimmer_state: DeviceState,
        keypad_state: DeviceState,
    ) -> None:
        """Every device with a sensor is read once, keypads included."""
        _add(manager, dimmer_state)
        _add(manager, keypad_state)
        _no_tasks(manager)

        manager._maybe_read_ambient(dimmer_state)
        manager._ambient_task = MagicMock(done=lambda: False)
        manager._maybe_read_ambient(dimmer_state)
        manager._maybe_read_ambient(keypad_state)
        assert list(manager._ambient_queue) == [IEEE_DIMMER, IEEE_KEYPAD]

    def test_outlet_not_read(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        dimmer_state.device_type = "outlet"
        _add(manager, dimmer_state)
        manager._maybe_read_ambient(dimmer_state)
        assert not manager._ambient_queue

    def test_cached_value_still_read_when_push_is_off(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        """With push off, a value from Z2M's cache may be stale, so it's read."""
        _add(manager, dimmer_state)
        _no_tasks(manager)
        dimmer_state.update_from_mqtt({"ambient_light": 4})
        manager._maybe_read_ambient(dimmer_state)
        assert list(manager._ambient_queue) == [IEEE_DIMMER]

    def test_cached_value_still_read_when_push_is_on(
        self,
        manager: Control4Manager,
        dimmer_state: DeviceState,
        dimmer_config: DeviceConfig,
    ) -> None:
        """A device that was factory reset no longer pushes, so it's read."""
        _add(manager, dimmer_state)
        dimmer_config.ambient_push = True
        manager.store.devices[IEEE_DIMMER] = dimmer_config
        _no_tasks(manager)

        dimmer_state.update_from_mqtt({"ambient_light": 4})
        manager._maybe_read_ambient(dimmer_state)
        assert list(manager._ambient_queue) == [IEEE_DIMMER]

    def test_push_on_without_a_value_is_read(
        self,
        manager: Control4Manager,
        dimmer_state: DeviceState,
        dimmer_config: DeviceConfig,
    ) -> None:
        """Pushes only come on change, so a start with no value reads once."""
        _add(manager, dimmer_state)
        dimmer_config.ambient_push = True
        manager.store.devices[IEEE_DIMMER] = dimmer_config
        _no_tasks(manager)
        manager._maybe_read_ambient(dimmer_state)
        assert list(manager._ambient_queue) == [IEEE_DIMMER]

    async def test_device_list_queues_the_read(self, manager: Control4Manager) -> None:
        """A device is read as soon as the device list brings it in."""
        _no_tasks(manager)
        msg = MagicMock()
        msg.payload = json.dumps([make_bridge_device()])
        await manager._handle_bridge_devices(msg)
        assert list(manager._ambient_queue) == [IEEE_DIMMER]

    async def test_queue_sends_the_read(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        _add(manager, dimmer_state)
        manager.async_send_mqtt = AsyncMock()
        manager._ambient_queue.append(IEEE_DIMMER)
        with patch(
            "custom_components.control4_dimmers.manager.asyncio.sleep", AsyncMock()
        ):
            await manager._async_read_ambient_queue()
        assert _sent(manager) == [READ]

    async def test_failed_read_can_be_queued_again(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        _add(manager, dimmer_state)
        manager.async_send_mqtt = AsyncMock(side_effect=HomeAssistantError("down"))
        manager._ambient_requested.add(IEEE_DIMMER)
        manager._ambient_queue.append(IEEE_DIMMER)
        with patch(
            "custom_components.control4_dimmers.manager.asyncio.sleep", AsyncMock()
        ):
            await manager._async_read_ambient_queue()
        assert IEEE_DIMMER not in manager._ambient_requested


def _cooldown(manager: Control4Manager) -> Control4AmbientCooldownNumber:
    entity = Control4AmbientCooldownNumber(
        manager=manager,
        ieee_address=IEEE_DIMMER,
        friendly_name="Kitchen",
        model_id="C4-APD120",
    )
    entity.async_write_ha_state = MagicMock()
    return entity


class TestCooldown:
    async def test_created_disabled_except_on_the_outlet(
        self,
        manager: Control4Manager,
        dimmer_state: DeviceState,
        keypad_state: DeviceState,
        mock_hass: MagicMock,
        mock_entry: MagicMock,
    ) -> None:
        keypad_state.device_type = "outlet"
        _add(manager, dimmer_state)
        _add(manager, keypad_state)
        mock_hass.data = {DOMAIN: {mock_entry.entry_id: {"manager": manager}}}
        added: list = []
        await number_async_setup_entry(mock_hass, mock_entry, added.extend)
        manager.notify_listeners()

        cooldown = [e for e in added if isinstance(e, Control4AmbientCooldownNumber)]
        assert [e.unique_id for e in cooldown] == [
            f"{IEEE_DIMMER}_ambient_push_cooldown"
        ]
        assert not cooldown[0].entity_registry_enabled_default

    def test_defaults_to_60_seconds(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        _add(manager, dimmer_state)
        entity = _cooldown(manager)
        assert entity.native_value == 60
        assert entity.native_unit_of_measurement == "s"
        assert (entity.native_min_value, entity.native_max_value) == (5, 3600)

    async def test_saved_without_writing_while_push_is_off(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        _add(manager, dimmer_state)
        manager.async_send_mqtt = AsyncMock()
        entity = _cooldown(manager)
        with patch.object(manager.store, "async_save", AsyncMock()):
            await entity.async_set_native_value(30)
        assert _sent(manager) == []
        assert entity.native_value == 30
        assert not manager.ambient_push_enabled(IEEE_DIMMER)

    async def test_written_at_once_while_push_is_on(
        self,
        manager: Control4Manager,
        dimmer_state: DeviceState,
        dimmer_config: DeviceConfig,
    ) -> None:
        _add(manager, dimmer_state)
        dimmer_config.ambient_push = True
        manager.store.devices[IEEE_DIMMER] = dimmer_config
        manager.async_send_mqtt = AsyncMock()
        with patch.object(manager.store, "async_save", AsyncMock()):
            await _cooldown(manager).async_set_native_value(30)
        assert _sent(manager) == [{"c4_cmd": "c4.dmx.amb 04 00007530"}]

    async def test_turning_push_on_uses_the_saved_cooldown(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        _add(manager, dimmer_state)
        manager.async_send_mqtt = AsyncMock()
        with patch.object(manager.store, "async_save", AsyncMock()):
            await manager.async_set_ambient_push_cooldown(IEEE_DIMMER, 5)
            await manager.async_set_ambient_push(IEEE_DIMMER, enabled=True)
        assert _sent(manager) == [
            {"c4_cmd": "c4.dmx.amb 04 00001388"},
            {"c4_cmd": "c4.dmx.amb 01 02"},
        ]

    @pytest.mark.parametrize("seconds", [4, 3601])
    async def test_out_of_range_is_refused(
        self, manager: Control4Manager, dimmer_state: DeviceState, seconds: int
    ) -> None:
        _add(manager, dimmer_state)
        manager.async_send_mqtt = AsyncMock()
        with pytest.raises(HomeAssistantError):
            await manager.async_set_ambient_push_cooldown(IEEE_DIMMER, seconds)
        assert manager.ambient_push_cooldown(IEEE_DIMMER) == 60

    def test_unavailable_on_the_outlet(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        dimmer_state.device_type = "outlet"
        _add(manager, dimmer_state)
        assert not _cooldown(manager).available


class TestStoredFlag:
    def test_off_is_not_written(self) -> None:
        config = DeviceConfig(ieee_address=IEEE_DIMMER, friendly_name="Kitchen")
        assert "ambient_push" not in config.to_dict()

    def test_round_trip(self) -> None:
        config = DeviceConfig(
            ieee_address=IEEE_DIMMER, friendly_name="Kitchen", ambient_push=True
        )
        assert DeviceConfig.from_dict(config.to_dict()).ambient_push

    @pytest.mark.parametrize("value", ["yes", 1, None])
    def test_only_true_turns_it_on(self, value: object) -> None:
        data = {"ieee_address": IEEE_DIMMER, "friendly_name": "K"}
        assert not DeviceConfig.from_dict({**data, "ambient_push": value}).ambient_push

    def test_cooldown_round_trip(self) -> None:
        config = DeviceConfig(
            ieee_address=IEEE_DIMMER, friendly_name="K", ambient_push_cooldown=30
        )
        assert DeviceConfig.from_dict(config.to_dict()).ambient_push_cooldown == 30
        assert (
            "ambient_push_cooldown"
            not in DeviceConfig(ieee_address=IEEE_DIMMER, friendly_name="K").to_dict()
        )

    @pytest.mark.parametrize("value", [True, "30", 2, 99999, 30.5])
    def test_invalid_stored_cooldown_is_dropped(self, value: object) -> None:
        data = {"ieee_address": IEEE_DIMMER, "friendly_name": "K"}
        config = DeviceConfig.from_dict({**data, "ambient_push_cooldown": value})
        assert config.ambient_push_cooldown is None
