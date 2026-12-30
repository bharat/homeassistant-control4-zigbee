"""
Tests for the relay switch's bottom LED wire (issue #277).

A C4-SW120277 reports its bottom presses on wire 05 (slot 6), but its bottom
LED is wire 04. LED writes and reads for that slot must use wire 04, while the
button behaviour, the slot id and the entity stay where they were.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from custom_components.control4_dimmers import _svc_set_led
from custom_components.control4_dimmers.const import (
    AUDIT_MODE_HEAL,
    AUDIT_MODE_REPORT,
    DEVICE_TYPE_DIMMER,
    DEVICE_TYPE_KEYPAD,
    DEVICE_TYPE_KEYPADDIM,
    DEVICE_TYPE_OUTLET,
    DEVICE_TYPE_SLOTS,
    DEVICE_TYPE_SWITCH,
    led_wire,
)
from custom_components.control4_dimmers.event import Control4ButtonEvent

from .test_audit import IEEE_A, _build, _call, _fast, _result, _switch_config
from .test_dimmer_bottom_wire import _WireDevice

if TYPE_CHECKING:
    from custom_components.control4_dimmers.manager import Control4Manager

# What a C4-SW120277 answers: wire 04 holds the bottom LED, wire 05 is unused.
_LEDS = {1: ("ffffff", "000000"), 4: ("000000", "0000ff"), 5: ("000000", "000000")}
_BEHAVIORS = {1: "load_on", 4: "keypad", 5: "load_off"}


def _switch(mock_hass: MagicMock) -> Control4Manager:
    mgr = _build(mock_hass, [IEEE_A], slot_count=1)
    mgr.store._devices[IEEE_A] = _switch_config(IEEE_A)
    mgr._devices[IEEE_A].device_type = "switch"
    return mgr


def _track(mgr: Control4Manager, mock_hass: MagicMock, state: str) -> None:
    """Make the Bottom LED track another light that is in the given state."""
    slot = mgr.store.get_device(IEEE_A).slots[1]
    slot.led_mode = "fixed"
    slot.led_track_entity_id = "light.other"
    slot.led_on_color = "00ff00"
    slot.led_off_color = "ff0000"
    mock_hass.states.get = MagicMock(return_value=MagicMock(state=state))


class TestLedWireMapping:
    def test_switch_bottom_led_is_wire_04(self) -> None:
        assert led_wire(DEVICE_TYPE_SWITCH, 6) == 0x04
        assert led_wire(DEVICE_TYPE_SWITCH, 2) == 0x01

    def test_switch_slots_are_not_renumbered(self) -> None:
        assert DEVICE_TYPE_SLOTS[DEVICE_TYPE_SWITCH] == [2, 6]

    @pytest.mark.parametrize(
        "device_type",
        [
            DEVICE_TYPE_DIMMER,
            DEVICE_TYPE_KEYPADDIM,
            DEVICE_TYPE_KEYPAD,
            DEVICE_TYPE_OUTLET,
            None,
        ],
    )
    def test_other_types_use_the_slots_own_wire(self, device_type: str | None) -> None:
        for slot_id in range(1, 7):
            assert led_wire(device_type, slot_id) == slot_id - 1


class TestSwitchLedWrites:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("led_mode", ["follow_load", "push_release", "fixed"])
    async def test_push_writes_led_04_and_behavior_05(
        self, mock_hass: MagicMock, led_mode: str
    ) -> None:
        mgr = _switch(mock_hass)
        config = mgr.store.get_device(IEEE_A)
        config.slots[1].led_mode = led_mode
        fake = _WireDevice(mgr, IEEE_A, dict(_BEHAVIORS), _LEDS)
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr._push_single_slot(mgr.devices[IEEE_A], config, 6)
        assert fake.btn_cmds == ["c4.dmx.btn 05 01 01"]
        assert fake.led_cmds
        assert all(c.startswith("c4.dmx.led 04 ") for c in fake.led_cmds)
        if led_mode == "push_release":
            # The LED on wire 04 reacts to the press on wire 05.
            assert "c4.dmx.led 04 00 05" in fake.led_cmds
        firmware_mode = "programmed" if led_mode == "fixed" else led_mode
        assert fake.state_writes == [
            {"button_6_behavior": "load_off", "button_5_led_mode": firmware_mode}
        ]

    @pytest.mark.asyncio
    async def test_set_led_service_writes_wire_04(self, mock_hass: MagicMock) -> None:
        mgr = _switch(mock_hass)
        fake = _WireDevice(mgr, IEEE_A, {}, {})
        data = {"entity_id": "event.fan_button_6", "mode": "off", "color": "ff0000"}
        with (
            patch.object(mgr, "async_send_mqtt", new=fake.send),
            patch(
                "custom_components.control4_dimmers._require_runtime",
                return_value={"manager": mgr},
            ),
            patch(
                "custom_components.control4_dimmers._entity_device",
                return_value=(IEEE_A, 6),
            ),
        ):
            await _svc_set_led(mock_hass, _call(data))
        assert fake.cmds == ["c4.dmx.led 04 05 ff0000"]
        assert mgr.store.get_device(IEEE_A).slots[1].led_off_color == "ff0000"

    @pytest.mark.asyncio
    async def test_tracked_led_uses_wire_04(self, mock_hass: MagicMock) -> None:
        mgr = _switch(mock_hass)
        _track(mgr, mock_hass, "on")
        mgr.setup_light_tracking()
        expected = [f"c4.dmx.led 04 {mode} 00ff00" for mode in ("05", "03", "04")]

        # The state listener.
        listener = mock_hass.bus.async_listen.call_args[0][1]
        fake = _WireDevice(mgr, IEEE_A, {}, {})
        event = MagicMock()
        event.data = {"entity_id": "light.other", "new_state": MagicMock(state="on")}
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await listener(event)
        assert fake.cmds == expected

        # The resync after an MQTT reconnect.
        mgr._tracked_load_colors.clear()
        fake = _WireDevice(mgr, IEEE_A, {}, {})
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr.async_resync_tracked_leds()
        assert fake.cmds == expected

        # The immediate update on a press.
        fake = _WireDevice(mgr, IEEE_A, {}, {})
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            writes = await mgr.async_optimistic_led(
                IEEE_A, 6, "light.turn_off", "light.other"
            )
        assert fake.cmds == ["c4.dmx.led 04 05 ff0000"]
        assert writes == [(0x04, "ff0000")]


class TestSwitchLedReads:
    @pytest.mark.asyncio
    async def test_audit_judges_the_led_on_wire_04(self, mock_hass: MagicMock) -> None:
        mgr = _switch(mock_hass)
        # Leftovers from the old behaviour must not count as cache drift.
        mgr._devices[IEEE_A].led_colors[6] = {"on": "123456", "off": "123456"}
        mgr._devices[IEEE_A].button_configs[6] = {
            "led_mode": "programmed",
            "behavior": "load_off",
        }
        fake = _WireDevice(mgr, IEEE_A, dict(_BEHAVIORS), _LEDS)
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            summary = await mgr.async_audit_device(IEEE_A, mode=AUDIT_MODE_REPORT)
        assert fake.reads == [2, 5, 6]
        assert summary["slots_mismatched"] == 0
        assert summary["slots_cache_refreshed"] == 0
        res = _result(mgr, IEEE_A, 6)
        assert res["observed_off_color"] == "0000ff"
        assert res["observed_behavior"] == "load_off"

    @pytest.mark.asyncio
    async def test_audit_heals_a_color_that_never_reached_the_led(
        self, mock_hass: MagicMock
    ) -> None:
        mgr = _switch(mock_hass)
        mgr.store.get_device(IEEE_A).slots[1].led_off_color = "ff0080"
        leds = dict(_LEDS)
        fake = _WireDevice(mgr, IEEE_A, dict(_BEHAVIORS), leds)

        async def send(ieee: str, payload: dict) -> None:
            await fake.send(ieee, payload)
            if payload.get("c4_cmd") == "c4.dmx.led 04 04 ff0080":
                leds[4] = ("000000", "ff0080")

        with _fast(), patch.object(mgr, "async_send_mqtt", new=send):
            summary = await mgr.async_audit_device(IEEE_A, mode=AUDIT_MODE_HEAL)
        assert summary["slots_mismatched"] == 1
        assert summary["slots_healed"] == 1

    def test_event_entity_shows_the_led_on_wire_04(self, mock_hass: MagicMock) -> None:
        mgr = _switch(mock_hass)
        device = mgr._devices[IEEE_A]
        device.led_colors = {
            5: {"on": "000000", "off": "0000ff"},
            6: {"on": "123456", "off": "123456"},
        }
        device.button_configs = {
            5: {"led_mode": "follow_load", "behavior": "keypad"},
            6: {"led_mode": "programmed", "behavior": "load_off"},
        }
        entity = Control4ButtonEvent(mgr, IEEE_A, "Fan", "C4-SW120277", 6)
        attrs = entity.extra_state_attributes
        assert attrs["observed_off_color"] == "#0000ff"
        assert attrs["observed_led_mode"] == "follow_load"
        assert attrs["observed_behavior"] == "load_off"
