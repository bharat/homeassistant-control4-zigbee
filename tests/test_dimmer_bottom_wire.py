"""
Tests for the dimmer's bottom paddle wire (issue #283).

A dimmer keeps its Bottom half on slot 5 (LED on wire 04), but on the
C4-APD120 the bottom paddle's firmware behaviour lives on wire 05. The
integration must write and audit wire 05 for that slot without renumbering
it, and must leave every other device type alone.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from custom_components.control4_dimmers.const import (
    AUDIT_MODE_HEAL,
    AUDIT_MODE_REPORT,
    BEHAVIOR_WIRES,
    DEVICE_TYPE_DIMMER,
    DEVICE_TYPE_KEYPAD,
    DEVICE_TYPE_KEYPADDIM,
    DEVICE_TYPE_OUTLET,
    DEVICE_TYPE_SLOTS,
    DEVICE_TYPE_SWITCH,
    DRIFT_LAYER_FIRMWARE,
    behavior_wire,
)
from custom_components.control4_dimmers.manager import Control4Manager
from custom_components.control4_dimmers.models import DeviceConfig, SlotConfig

from .test_audit import IEEE_A, NAMES, _build, _fast, _result, _switch_config

_FW_TO_BEHAVIOR = {0: "load_on", 1: "load_off", 2: "toggle_load", 3: "keypad"}


def _dimmer_config(ieee: str) -> DeviceConfig:
    """Build the default APD120 layout: Top on slot 2, Bottom on slot 5."""
    return DeviceConfig(
        ieee_address=ieee,
        friendly_name=NAMES[ieee],
        device_type="dimmer",
        slots=[
            SlotConfig(
                slot_id=2,
                name="Top",
                behavior="load_on",
                led_mode="follow_load",
                led_on_color="ffffff",
                led_off_color="000000",
            ),
            SlotConfig(
                slot_id=5,
                name="Bottom",
                behavior="load_off",
                led_mode="follow_load",
                led_on_color="000000",
                led_off_color="0000ff",
            ),
        ],
    )


def _dimmer(mock_hass: MagicMock) -> Control4Manager:
    mgr = _build(mock_hass, [IEEE_A], slot_count=1)
    mgr.store._devices[IEEE_A] = _dimmer_config(IEEE_A)
    mgr._devices[IEEE_A].device_type = "dimmer"
    return mgr


class _WireDevice:
    """
    Stand-in for the converter and firmware, modelled per wire.

    Like the real converter, a c4_verify_slot N read answers from wire
    N - 1 for every field, and a c4.dmx.btn write changes only the wire it
    names. behaviors maps wire -> behaviour name; a wire missing from
    silent_wires answers, one listed there never does.
    """

    def __init__(  # noqa: PLR0913
        self,
        mgr: Control4Manager,
        ieee: str,
        behaviors: dict[int, str],
        leds: dict[int, tuple[str, str]],
        *,
        silent_wires: frozenset[int] = frozenset(),
        omit_behavior_wires: frozenset[int] = frozenset(),
    ) -> None:
        self.mgr = mgr
        self.ieee = ieee
        self.behaviors = behaviors
        self.leds = leds
        self.silent_wires = silent_wires
        self.omit_behavior_wires = omit_behavior_wires
        self.reads: list[int] = []
        self.cmds: list[str] = []
        self.state_writes: list[dict[str, Any]] = []

    async def send(self, ieee: str, payload: dict[str, Any]) -> None:
        if "c4_verify_slot" in payload:
            slot_id = payload["c4_verify_slot"]
            wire = slot_id - 1
            self.reads.append(slot_id)
            if wire in self.silent_wires:
                return
            resp: dict[str, Any] = {"c4_verified_slot": slot_id}
            if wire in self.leds:
                resp[f"c4_led_{slot_id}_on"], resp[f"c4_led_{slot_id}_off"] = self.leds[
                    wire
                ]
                resp[f"button_{slot_id}_led_mode"] = "follow_load"
            if wire in self.behaviors and wire not in self.omit_behavior_wires:
                resp[f"button_{slot_id}_behavior"] = self.behaviors[wire]
            msg = MagicMock()
            msg.topic = f"zigbee2mqtt/{NAMES[ieee]}"
            msg.payload = json.dumps(resp)
            await self.mgr._handle_device_state(msg)
            return
        if "c4_cmd" in payload:
            cmd = payload["c4_cmd"]
            self.cmds.append(cmd)
            parts = cmd.split()
            if parts[0] == "c4.dmx.btn" and parts[2] == "01":
                self.behaviors[int(parts[1], 16)] = _FW_TO_BEHAVIOR[int(parts[3], 16)]
            return
        self.state_writes.append(payload)

    @property
    def btn_cmds(self) -> list[str]:
        return [c for c in self.cmds if c.startswith("c4.dmx.btn")]

    @property
    def led_cmds(self) -> list[str]:
        return [c for c in self.cmds if c.startswith("c4.dmx.led")]


# Live data from issue #283: both APD120s hold load_on on wire 01 and
# load_off on wire 04; wire 05 is load_off on the Kitchen (works) and 03
# (keypad) on the Island, whose bottom paddle ignored the load.
_LEDS = {1: ("ffffff", "000000"), 4: ("000000", "0000ff"), 5: ("000000", "000000")}
_KITCHEN = {1: "load_on", 4: "load_off", 5: "load_off"}
_ISLAND = {1: "load_on", 4: "load_off", 5: "keypad"}


class TestBehaviorWireMapping:
    def test_dimmer_bottom_slot_is_wire_05(self) -> None:
        assert behavior_wire(DEVICE_TYPE_DIMMER, 5) == 0x05

    def test_dimmer_top_slot_is_wire_01(self) -> None:
        assert behavior_wire(DEVICE_TYPE_DIMMER, 2) == 0x01

    def test_dimmer_slots_are_not_renumbered(self) -> None:
        assert DEVICE_TYPE_SLOTS[DEVICE_TYPE_DIMMER] == [2, 5]

    def test_only_the_dimmer_has_an_override(self) -> None:
        assert BEHAVIOR_WIRES == {DEVICE_TYPE_DIMMER: {5: 0x05}}

    @pytest.mark.parametrize(
        "device_type",
        [
            DEVICE_TYPE_KEYPADDIM,
            DEVICE_TYPE_KEYPAD,
            DEVICE_TYPE_SWITCH,
            DEVICE_TYPE_OUTLET,
            None,
            "",
        ],
    )
    def test_other_types_use_the_slots_own_wire(self, device_type: str | None) -> None:
        for slot_id in range(1, 7):
            assert behavior_wire(device_type, slot_id) == slot_id - 1


class TestDimmerPush:
    @pytest.mark.asyncio
    async def test_top_slot_writes_wire_01_only(self, mock_hass: MagicMock) -> None:
        mgr = _dimmer(mock_hass)
        config = mgr.store.get_device(IEEE_A)
        fake = _WireDevice(mgr, IEEE_A, dict(_ISLAND), _LEDS)
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr._push_single_slot(mgr.devices[IEEE_A], config, 2)
        assert fake.btn_cmds == ["c4.dmx.btn 01 01 00"]
        assert all(c.startswith("c4.dmx.led 01 ") for c in fake.led_cmds)

    @pytest.mark.asyncio
    async def test_bottom_slot_writes_wire_05(self, mock_hass: MagicMock) -> None:
        mgr = _dimmer(mock_hass)
        config = mgr.store.get_device(IEEE_A)
        fake = _WireDevice(mgr, IEEE_A, dict(_ISLAND), _LEDS)
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr._push_single_slot(mgr.devices[IEEE_A], config, 5)
        # Wire 05 governs the paddle; wire 04 (the slot's own wire, which
        # the converter reads button_5_behavior from) is kept in step.
        assert fake.btn_cmds == ["c4.dmx.btn 04 01 01", "c4.dmx.btn 05 01 01"]
        assert fake.behaviors[5] == "load_off"
        # The LED stays on wire 04, and the cache keys stay on slot 5.
        assert fake.led_cmds
        assert all(c.startswith("c4.dmx.led 04 ") for c in fake.led_cmds)
        assert fake.state_writes == [
            {"button_5_behavior": "load_off", "button_5_led_mode": "follow_load"}
        ]

    @pytest.mark.asyncio
    async def test_push_config_writes_wire_05(self, mock_hass: MagicMock) -> None:
        mgr = _dimmer(mock_hass)
        config = mgr.store.get_device(IEEE_A)
        fake = _WireDevice(mgr, IEEE_A, dict(_ISLAND), _LEDS)
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr._push_slot_config(mgr.devices[IEEE_A], config)
        assert fake.btn_cmds == [
            "c4.dmx.btn 01 01 00",
            "c4.dmx.btn 04 01 01",
            "c4.dmx.btn 05 01 01",
        ]

    @pytest.mark.asyncio
    async def test_type_override_to_dimmer_uses_the_mapping(
        self, mock_hass: MagicMock
    ) -> None:
        mgr = _dimmer(mock_hass)
        mgr._devices[IEEE_A].device_type = "keypaddim"
        config = mgr.store.get_device(IEEE_A)
        config.device_type_override = "dimmer"
        fake = _WireDevice(mgr, IEEE_A, dict(_ISLAND), _LEDS)
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr._push_single_slot(mgr.devices[IEEE_A], config, 5)
        assert "c4.dmx.btn 05 01 01" in fake.btn_cmds


class TestOtherTypesUnchanged:
    @pytest.mark.asyncio
    async def test_keypaddim_slot_5_writes_wire_04_only(
        self, mock_hass: MagicMock
    ) -> None:
        mgr = _build(mock_hass, [IEEE_A])
        config = mgr.store.get_device(IEEE_A)
        fake = _WireDevice(mgr, IEEE_A, {}, {})
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr._push_single_slot(mgr.devices[IEEE_A], config, 5)
        assert fake.btn_cmds == ["c4.dmx.btn 04 01 03"]

    @pytest.mark.asyncio
    async def test_keypad_slot_5_writes_wire_04_only(
        self, mock_hass: MagicMock
    ) -> None:
        mgr = _build(mock_hass, [IEEE_A])
        config = mgr.store.get_device(IEEE_A)
        config.device_type = "keypad"
        mgr._devices[IEEE_A].device_type = "keypad"
        fake = _WireDevice(mgr, IEEE_A, {}, {})
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr._push_single_slot(mgr.devices[IEEE_A], config, 5)
        assert fake.btn_cmds == ["c4.dmx.btn 04 01 03"]

    @pytest.mark.asyncio
    async def test_switch_writes_wires_01_and_05_once_each(
        self, mock_hass: MagicMock
    ) -> None:
        mgr = _build(mock_hass, [IEEE_A], slot_count=1)
        mgr.store._devices[IEEE_A] = _switch_config(IEEE_A)
        mgr._devices[IEEE_A].device_type = "switch"
        config = mgr.store.get_device(IEEE_A)
        fake = _WireDevice(mgr, IEEE_A, {}, {})
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr._push_slot_config(mgr.devices[IEEE_A], config)
        assert fake.btn_cmds == ["c4.dmx.btn 01 01 00", "c4.dmx.btn 05 01 01"]

    @pytest.mark.asyncio
    async def test_outlet_writes_wire_00_only(self, mock_hass: MagicMock) -> None:
        mgr = _build(mock_hass, [IEEE_A], slot_count=1)
        config = mgr.store.get_device(IEEE_A)
        config.device_type = "outlet"
        mgr._devices[IEEE_A].device_type = "outlet"
        fake = _WireDevice(mgr, IEEE_A, {}, {})
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr._push_slot_config(mgr.devices[IEEE_A], config)
        assert fake.btn_cmds == ["c4.dmx.btn 00 01 02"]

    @pytest.mark.asyncio
    async def test_keypaddim_audit_reads_each_slot_once(
        self, mock_hass: MagicMock
    ) -> None:
        mgr = _build(mock_hass, [IEEE_A])
        fake = _WireDevice(mgr, IEEE_A, {}, {})
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr.async_audit_device(IEEE_A, mode=AUDIT_MODE_REPORT)
        assert fake.reads == [1, 2, 3, 4, 5, 6]

    @pytest.mark.asyncio
    async def test_switch_audit_reads_led_and_behavior_wires(
        self, mock_hass: MagicMock
    ) -> None:
        mgr = _build(mock_hass, [IEEE_A], slot_count=1)
        mgr.store._devices[IEEE_A] = _switch_config(IEEE_A)
        mgr._devices[IEEE_A].device_type = "switch"
        fake = _WireDevice(mgr, IEEE_A, {}, {})
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr.async_audit_device(IEEE_A, mode=AUDIT_MODE_REPORT)
        assert fake.reads == [2, 5, 6]


class TestDimmerAudit:
    @pytest.mark.asyncio
    async def test_report_reads_wire_05_and_flags_the_island(
        self, mock_hass: MagicMock
    ) -> None:
        mgr = _dimmer(mock_hass)
        # Zigbee2MQTT's cache agrees with the store, as it did on the Island.
        mgr._devices[IEEE_A].button_configs[5] = {
            "behavior": "load_off",
            "led_mode": "follow_load",
        }
        fake = _WireDevice(mgr, IEEE_A, dict(_ISLAND), _LEDS)
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            summary = await mgr.async_audit_device(IEEE_A, mode=AUDIT_MODE_REPORT)
        # Slot 2 from wire 01; slot 5 from wire 04, then wire 05 (slot 6 on
        # the converter) for the behaviour.
        assert fake.reads == [2, 5, 6]
        assert summary["slots_checked"] == 2
        assert summary["slots_mismatched"] == 1
        assert summary["mismatches"] == [
            {
                "slot_id": 5,
                "layer": DRIFT_LAYER_FIRMWARE,
                "field": "behavior",
                "store": "load_off",
                "cache": "load_off",
                "firmware": "keypad",
            }
        ]
        assert not fake.cmds
        assert fake.behaviors[5] == "keypad"
        res = _result(mgr, IEEE_A, 5)
        assert res["in_sync"] is False
        assert res["observed_behavior"] == "keypad"
        assert _result(mgr, IEEE_A, 2)["in_sync"] is True

    @pytest.mark.asyncio
    async def test_heal_writes_wire_05(self, mock_hass: MagicMock) -> None:
        mgr = _dimmer(mock_hass)
        fake = _WireDevice(mgr, IEEE_A, dict(_ISLAND), _LEDS)
        with _fast(), patch.object(mgr, "async_send_mqtt", new=fake.send):
            summary = await mgr.async_audit_device(IEEE_A, mode=AUDIT_MODE_HEAL)
        assert "c4.dmx.btn 05 01 01" in fake.btn_cmds
        assert fake.behaviors[5] == "load_off"
        assert summary["slots_mismatched"] == 1
        assert summary["slots_healed"] == 1
        res = _result(mgr, IEEE_A, 5)
        assert res["in_sync"] is True
        assert res["observed_behavior"] == "load_off"

    @pytest.mark.asyncio
    async def test_working_dimmer_is_in_sync(self, mock_hass: MagicMock) -> None:
        mgr = _dimmer(mock_hass)
        fake = _WireDevice(mgr, IEEE_A, dict(_KITCHEN), _LEDS)
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            summary = await mgr.async_audit_device(IEEE_A, mode=AUDIT_MODE_HEAL)
        assert summary["slots_checked"] == 2
        assert summary["slots_mismatched"] == 0
        assert not fake.cmds
        # The LED fields still come from wire 04.
        res = _result(mgr, IEEE_A, 5)
        assert res["observed_off_color"] == "0000ff"
        assert res["observed_behavior"] == "load_off"

    @pytest.mark.asyncio
    async def test_wire_04_behavior_is_not_what_gets_judged(
        self, mock_hass: MagicMock
    ) -> None:
        # Wire 05 right, wire 04 stale: the paddle works, so no mismatch.
        mgr = _dimmer(mock_hass)
        behaviors = {1: "load_on", 4: "keypad", 5: "load_off"}
        fake = _WireDevice(mgr, IEEE_A, behaviors, _LEDS)
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr.async_audit_device(IEEE_A, mode=AUDIT_MODE_REPORT)
        assert _result(mgr, IEEE_A, 5)["observed_behavior"] == "load_off"

    @pytest.mark.asyncio
    async def test_silent_wire_05_leaves_the_slot_unread(
        self, mock_hass: MagicMock
    ) -> None:
        mgr = _dimmer(mock_hass)
        fake = _WireDevice(
            mgr, IEEE_A, dict(_ISLAND), _LEDS, silent_wires=frozenset({5})
        )
        with _fast(), patch.object(mgr, "async_send_mqtt", new=fake.send):
            summary = await mgr.async_audit_device(IEEE_A, mode=AUDIT_MODE_REPORT)
        assert summary["slots_checked"] == 1
        assert summary["slots_unread"] == 1
        assert mgr.get_verify_result(IEEE_A, 5) is None

    @pytest.mark.asyncio
    async def test_unanswered_wire_05_behavior_is_not_reported_in_sync(
        self, mock_hass: MagicMock
    ) -> None:
        # The converter omits a field whose read timed out. Wire 04's
        # behaviour must not stand in for it.
        mgr = _dimmer(mock_hass)
        fake = _WireDevice(
            mgr, IEEE_A, dict(_ISLAND), _LEDS, omit_behavior_wires=frozenset({5})
        )
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            await mgr.async_audit_device(IEEE_A, mode=AUDIT_MODE_REPORT)
        assert _result(mgr, IEEE_A, 5)["observed_behavior"] is None

    @pytest.mark.asyncio
    async def test_write_verify_reads_wire_05(self, mock_hass: MagicMock) -> None:
        mgr = _dimmer(mock_hass)
        slot = mgr.store.get_device(IEEE_A).slots[1]
        fake = _WireDevice(mgr, IEEE_A, dict(_ISLAND), _LEDS)
        with patch.object(mgr, "async_send_mqtt", new=fake.send):
            assert await mgr._verify_once(mgr.devices[IEEE_A], slot) is False
            fake.behaviors[5] = "load_off"
            assert await mgr._verify_once(mgr.devices[IEEE_A], slot) is True
        assert fake.reads == [5, 6, 5, 6]
