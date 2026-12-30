"""Tests for button holds (c4.dmx.hc / c4.dmx.he)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.control4_dimmers.const import BUTTON_EVENT_TYPES
from custom_components.control4_dimmers.manager import (
    ACTION_RATE_LIMIT,
    HOLD_TIMEOUT,
    Control4Manager,
    _parse_ramp_action,
)
from custom_components.control4_dimmers.models import (
    DeviceConfig,
    DeviceState,
    SlotConfig,
)

from .conftest import IEEE_DIMMER, IEEE_KEYPAD

if TYPE_CHECKING:
    from collections.abc import Coroutine

Z2M_LIGHT = "light.living"
Z2M_IEEE = "0x000fff0000aaaaaa"
Z2M_TOPIC = f"zigbee2mqtt/{Z2M_IEEE}/set"
TAP = {"action": "light.toggle", "target": {"entity_id": Z2M_LIGHT}}
SCRIPT = {"action": "script.turn_on", "target": {"entity_id": "script.scene"}}


def _light(service: str, entity_id: str = Z2M_LIGHT, **data: Any) -> dict:
    action: dict = {"action": service, "target": {"entity_id": entity_id}}
    if data:
        action["data"] = data
    return action


@pytest.fixture(autouse=True)
def entity_registry() -> Any:
    """Patch the entity registry: light.living is a Zigbee2MQTT light."""
    entries = {
        Z2M_LIGHT: MagicMock(
            platform="mqtt", unique_id=f"{Z2M_IEEE}_light_zigbee2mqtt"
        ),
        "light.two_gang": MagicMock(
            platform="mqtt", unique_id=f"{Z2M_IEEE}_light_l1_zigbee2mqtt"
        ),
        "light.group": MagicMock(platform="mqtt", unique_id="3_light_zigbee2mqtt"),
        "light.wifi": MagicMock(platform="tuya_local", unique_id="abc"),
    }
    registry = MagicMock()
    registry.async_get = MagicMock(side_effect=entries.get)
    with patch(
        "custom_components.control4_dimmers.manager.er.async_get",
        return_value=registry,
    ):
        yield registry


class _Timers:
    """Stand-in for async_call_later that tests fire by hand."""

    def __init__(self) -> None:
        self.pending: list[Any] = []

    def __call__(self, _hass: Any, delay: float, action: Any) -> Any:
        assert delay == HOLD_TIMEOUT
        self.pending.append(action)
        return lambda: self.pending.remove(action)

    def expire(self) -> None:
        pending, self.pending = self.pending, []
        for action in pending:
            action(None)


@pytest.fixture(autouse=True)
def timers() -> Any:
    """Capture the hold timers."""
    fake = _Timers()
    with patch("custom_components.control4_dimmers.manager.async_call_later", fake):
        yield fake


def _finish(coro: Coroutine[Any, Any, None], _name: str) -> None:
    """Run a task's coroutine to the end; everything it awaits is a mock."""
    with pytest.raises(StopIteration):
        coro.send(None)


def _setup(
    manager: Control4Manager, keypad_state: DeviceState, **slot_fields: Any
) -> tuple[MagicMock, list[str]]:
    """Configure button 2, record fired events, and capture software actions."""
    manager._devices[IEEE_KEYPAD] = keypad_state
    manager._store._devices[IEEE_KEYPAD] = DeviceConfig(
        ieee_address=IEEE_KEYPAD,
        friendly_name="Keypad",
        device_type="keypad",
        slots=[SlotConfig(slot_id=2, behavior="keypad", **slot_fields)],
    )
    events: list[str] = []
    manager.register_event_callback(
        IEEE_KEYPAD, 2, lambda kind, _ctx: events.append(kind)
    )
    press = MagicMock(return_value=None)
    manager._schedule_action = press
    manager._hass.async_create_task = MagicMock(side_effect=_finish)
    return press, events


def _triggers(press: MagicMock) -> list[str]:
    return [c.args[2] for c in press.call_args_list]


def _light_state(manager: Control4Manager, state: str) -> None:
    light = MagicMock()
    light.state = state
    manager._hass.states.get = MagicMock(return_value=light)


def _run(
    manager: Control4Manager, keypad_state: DeviceState, actions: tuple[str, ...]
) -> MagicMock:
    """Dispatch actions, returning the mqtt.async_publish mock."""
    publish = AsyncMock(return_value=None)
    with patch(
        "custom_components.control4_dimmers.manager.mqtt.async_publish", publish
    ):
        for action in actions:
            manager._dispatch_button_action(keypad_state, action)
    return publish


def _payloads(publish: MagicMock) -> list[tuple[str, dict]]:
    return [(c.args[1], json.loads(c.args[2])) for c in publish.call_args_list]


HOLD_AND_RELEASE = (
    "button_2_press",
    "button_2_hold",
    "button_2_hold",
    "button_2_hold",
    "button_2_hold_release",
)


class TestHoldEvents:
    """The hold event fires once per hold, released on release."""

    def test_hold_is_a_declared_event_type(self) -> None:
        assert "hold" in BUTTON_EVENT_TYPES

    def test_one_hold_event_per_hold(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _press, events = _setup(manager, keypad_state)
        _run(manager, keypad_state, HOLD_AND_RELEASE)
        assert events == ["pressed", "hold", "released"]

    def test_next_hold_fires_again(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _press, events = _setup(manager, keypad_state)
        _run(
            manager,
            keypad_state,
            (
                "button_2_press",
                "button_2_hold",
                "button_2_hold_release",
                "button_2_press",
                "button_2_hold",
            ),
        )
        assert events.count("hold") == 2

    def test_stray_release_fires_nothing(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _press, events = _setup(manager, keypad_state)
        _run(manager, keypad_state, ("button_2_hold_release",))
        assert events == []


class TestRepeatingHoldAction:
    """A hold action that isn't a light ramp runs on every hold repeat."""

    def test_runs_each_repeat(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        press, _events = _setup(manager, keypad_state, hold_action=SCRIPT)
        _run(manager, keypad_state, HOLD_AND_RELEASE)
        assert _triggers(press) == ["hold", "hold", "hold"]

    def test_no_hold_action_runs_nothing(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        press, _events = _setup(manager, keypad_state)
        _run(manager, keypad_state, ("button_2_hold",))
        press.assert_not_called()

    def test_load_button_hold_runs_nothing(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        # The firmware dims its own load while a load button is held.
        press, events = _setup(manager, keypad_state, hold_action=SCRIPT)
        manager._store._devices[IEEE_KEYPAD].slots[0].behavior = "toggle_load"
        publish = _run(manager, keypad_state, ("button_2_hold",))
        press.assert_not_called()
        publish.assert_not_called()
        assert events == ["hold"]

    @pytest.mark.asyncio
    async def test_press_button_hold_executes_hold_action(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _setup(manager, keypad_state, hold_action=SCRIPT)
        manager._hass.services.async_call = AsyncMock()
        await manager.press_button(IEEE_KEYPAD, 2, "hold")
        manager._hass.services.async_call.assert_awaited_once_with(
            "script", "turn_on", {"entity_id": "script.scene"}, context=None
        )


class TestTapWaitsForRelease:
    """With a hold_action, the tap runs on release (scene), not on press."""

    def test_tap_runs_on_scene_with_hold_action(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        press, _events = _setup(manager, keypad_state, tap_action=TAP, hold_action=TAP)
        _run(manager, keypad_state, ("button_2_press",))
        press.assert_not_called()
        _run(manager, keypad_state, ("button_2_scene",))
        assert _triggers(press) == ["pressed"]

    def test_hold_never_taps(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        # A hold sends hc instead of sc, so the tap action never runs.
        press, _events = _setup(
            manager, keypad_state, tap_action=TAP, hold_action=SCRIPT
        )
        _run(manager, keypad_state, ("button_2_press", "button_2_hold"))
        assert _triggers(press) == ["hold"]

    def test_tap_still_runs_on_press_without_hold_action(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        press, _events = _setup(manager, keypad_state, tap_action=TAP)
        _run(manager, keypad_state, ("button_2_press", "button_2_scene"))
        assert _triggers(press) == ["pressed"]

    @pytest.mark.parametrize("last", ["button_2_release", "button_2_click_1"])
    def test_tap_runs_without_a_scene(
        self, manager: Control4Manager, keypad_state: DeviceState, last: str
    ) -> None:
        press, _events = _setup(manager, keypad_state, tap_action=TAP, hold_action=TAP)
        _run(manager, keypad_state, ("button_2_press", last))
        assert _triggers(press) == ["pressed"]

    @pytest.mark.parametrize(
        "frames",
        [
            ("button_2_press", "button_2_scene", "button_2_release"),
            ("button_2_press", "button_2_release", "button_2_scene"),
            ("button_2_press", "button_2_scene", "button_2_click_1"),
        ],
    )
    def test_tap_never_runs_twice(
        self,
        manager: Control4Manager,
        keypad_state: DeviceState,
        frames: tuple[str, ...],
    ) -> None:
        press, _events = _setup(manager, keypad_state, tap_action=TAP, hold_action=TAP)
        _run(manager, keypad_state, frames)
        assert _triggers(press) == ["pressed"]

    def test_scene_without_a_press_still_taps(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        press, _events = _setup(manager, keypad_state, tap_action=TAP, hold_action=TAP)
        _run(manager, keypad_state, ("button_2_scene",))
        assert _triggers(press) == ["pressed"]

    def test_release_after_a_hold_does_not_tap(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        press, _events = _setup(
            manager, keypad_state, tap_action=TAP, hold_action=SCRIPT
        )
        _run(
            manager,
            keypad_state,
            ("button_2_press", "button_2_hold", "button_2_release", "button_2_click_1"),
        )
        assert _triggers(press) == ["hold"]

    def test_double_tap_still_waits_for_click_count(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        press, _events = _setup(
            manager,
            keypad_state,
            tap_action=TAP,
            hold_action=TAP,
            double_tap_action=SCRIPT,
        )
        _run(manager, keypad_state, ("button_2_press", "button_2_scene"))
        press.assert_not_called()
        _run(manager, keypad_state, ("button_2_click_1",))
        assert _triggers(press) == ["single_tap"]


class TestRampParsing:
    """Which hold actions are dimming ramps."""

    @pytest.mark.parametrize(
        ("action", "expected"),
        [
            (_light("light.turn_on"), ("light.turn_on", Z2M_LIGHT, 15)),
            (_light("light.turn_off"), ("light.turn_off", Z2M_LIGHT, 15)),
            (_light("light.toggle"), ("light.toggle", Z2M_LIGHT, 15)),
            (
                _light("light.turn_on", brightness_step_pct=-25, transition=1),
                ("light.turn_on", Z2M_LIGHT, -25),
            ),
            (
                {"action": "light.toggle", "target": {"entity_id": [Z2M_LIGHT]}},
                ("light.toggle", Z2M_LIGHT, 15),
            ),
        ],
    )
    def test_ramps(self, action: dict, expected: tuple) -> None:
        assert _parse_ramp_action(action) == expected

    @pytest.mark.parametrize(
        "action",
        [
            SCRIPT,
            _light("light.turn_on", brightness=100),
            _light("light.turn_on", brightness_step_pct=0),
            _light("light.toggle", "switch.fan"),
            {"action": "light.toggle", "target": {"entity_id": [Z2M_LIGHT, "light.b"]}},
            {"action": "light.toggle"},
        ],
    )
    def test_not_ramps(self, action: dict) -> None:
        assert _parse_ramp_action(action) is None


class TestSmoothRamp:
    """A ramp on a Zigbee2MQTT light is one brightness_move and a stop."""

    def test_turn_on_brightens_and_release_stops(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        press, _events = _setup(
            manager, keypad_state, tap_action=TAP, hold_action=_light("light.turn_on")
        )
        publish = _run(manager, keypad_state, HOLD_AND_RELEASE)
        assert _payloads(publish) == [
            (Z2M_TOPIC, {"brightness_move_onoff": 38}),
            (Z2M_TOPIC, {"brightness_move": 0}),
        ]
        press.assert_not_called()

    def test_turn_off_dims_without_onoff(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _setup(
            manager,
            keypad_state,
            hold_action=_light("light.turn_off", brightness_step_pct=20),
        )
        publish = _run(manager, keypad_state, ("button_2_press", "button_2_hold"))
        assert _payloads(publish) == [(Z2M_TOPIC, {"brightness_move": -51})]

    def test_new_press_stops_a_lost_release(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        # If the he frame is lost, the next press still stops the ramp.
        _setup(manager, keypad_state, hold_action=_light("light.turn_on"))
        publish = _run(
            manager, keypad_state, ("button_2_press", "button_2_hold", "button_2_press")
        )
        assert _payloads(publish)[-1] == (Z2M_TOPIC, {"brightness_move": 0})


class TestLostRelease:
    """A hold whose repeats stop ends by itself."""

    def _expire(self, timers: _Timers) -> MagicMock:
        publish = AsyncMock(return_value=None)
        with patch(
            "custom_components.control4_dimmers.manager.mqtt.async_publish", publish
        ):
            timers.expire()
        return publish

    def test_ramp_stops_when_repeats_stop(
        self, manager: Control4Manager, keypad_state: DeviceState, timers: _Timers
    ) -> None:
        _press, events = _setup(
            manager, keypad_state, hold_action=_light("light.turn_on")
        )
        _run(manager, keypad_state, ("button_2_press", "button_2_hold"))
        publish = self._expire(timers)
        assert _payloads(publish) == [(Z2M_TOPIC, {"brightness_move": 0})]
        assert events == ["pressed", "hold", "released"]
        # The release turning up late changes nothing.
        late = _run(manager, keypad_state, ("button_2_hold_release",))
        late.assert_not_called()
        assert events == ["pressed", "hold", "released"]

    def test_each_repeat_restarts_the_timer(
        self, manager: Control4Manager, keypad_state: DeviceState, timers: _Timers
    ) -> None:
        _setup(manager, keypad_state, hold_action=_light("light.turn_on"))
        _run(manager, keypad_state, ("button_2_hold",))
        first = timers.pending[0]
        _run(manager, keypad_state, ("button_2_hold",))
        assert len(timers.pending) == 1
        assert timers.pending[0] is not first

    @pytest.mark.parametrize("end", ["button_2_hold_release", "button_2_press"])
    def test_ended_hold_leaves_no_timer(
        self,
        manager: Control4Manager,
        keypad_state: DeviceState,
        timers: _Timers,
        end: str,
    ) -> None:
        _setup(manager, keypad_state, hold_action=_light("light.turn_on"))
        _run(manager, keypad_state, ("button_2_hold", end))
        assert not timers.pending

    @pytest.mark.asyncio
    async def test_stopping_the_manager_stops_the_ramp(
        self, manager: Control4Manager, keypad_state: DeviceState, timers: _Timers
    ) -> None:
        _setup(manager, keypad_state, hold_action=_light("light.turn_on"))
        _run(manager, keypad_state, ("button_2_press", "button_2_hold"))
        publish = AsyncMock(return_value=None)
        with patch(
            "custom_components.control4_dimmers.manager.mqtt.async_publish", publish
        ):
            await manager.async_stop()
        assert _payloads(publish) == [(Z2M_TOPIC, {"brightness_move": 0})]
        assert not manager._held
        assert not timers.pending


class TestToggleAlternates:
    """A toggle hold brightens an off light, then reverses each hold."""

    def _hold(self, manager: Control4Manager, keypad_state: DeviceState) -> dict:
        publish = _run(
            manager,
            keypad_state,
            ("button_2_press", "button_2_hold", "button_2_hold_release"),
        )
        return _payloads(publish)[0][1]

    def test_off_light_brightens(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _setup(manager, keypad_state, hold_action=_light("light.toggle"))
        _light_state(manager, "off")
        assert self._hold(manager, keypad_state) == {"brightness_move_onoff": 38}

    def test_on_light_dims_first(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _setup(manager, keypad_state, hold_action=_light("light.toggle"))
        _light_state(manager, "on")
        assert self._hold(manager, keypad_state) == {"brightness_move": -38}

    def test_holds_alternate(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _setup(manager, keypad_state, hold_action=_light("light.toggle"))
        _light_state(manager, "off")
        first = self._hold(manager, keypad_state)
        _light_state(manager, "on")
        second = self._hold(manager, keypad_state)
        third = self._hold(manager, keypad_state)
        assert first == {"brightness_move_onoff": 38}
        assert second == {"brightness_move": -38}
        assert third == {"brightness_move_onoff": 38}

    def test_direction_holds_within_one_hold(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        # Repeats of the same hold must not flip the direction.
        _setup(manager, keypad_state, hold_action=_light("light.toggle", "light.wifi"))
        _light_state(manager, "on")
        manager._hass.services.async_call = AsyncMock(return_value=None)
        _run(
            manager, keypad_state, ("button_2_press", "button_2_hold", "button_2_hold")
        )
        steps = [
            c.args[2]["brightness_step_pct"]
            for c in manager._hass.services.async_call.call_args_list
        ]
        assert steps == [-15, -15]


class TestNonZ2MFallback:
    """A ramp on a light that isn't on Zigbee2MQTT steps once per repeat."""

    def test_steps_each_repeat(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        press, _events = _setup(
            manager, keypad_state, hold_action=_light("light.turn_on", "light.wifi")
        )
        manager._hass.services.async_call = AsyncMock(return_value=None)
        publish = _run(manager, keypad_state, HOLD_AND_RELEASE)
        publish.assert_not_called()
        press.assert_not_called()
        calls = manager._hass.services.async_call.call_args_list
        assert [c.args for c in calls] == [
            (
                "light",
                "turn_on",
                {
                    "entity_id": "light.wifi",
                    "brightness_step_pct": 15,
                    "transition": 1,
                },
            )
        ] * 3

    @pytest.mark.parametrize("target", ["light.two_gang", "light.group"])
    def test_multi_endpoint_and_group_lights_step(
        self, manager: Control4Manager, keypad_state: DeviceState, target: str
    ) -> None:
        # A plain brightness_move on the device topic can't address these.
        _setup(manager, keypad_state, hold_action=_light("light.turn_on", target))
        manager._hass.services.async_call = AsyncMock(return_value=None)
        publish = _run(manager, keypad_state, ("button_2_hold",))
        publish.assert_not_called()
        manager._hass.services.async_call.assert_called_once()

    def test_failed_step_is_logged_not_raised(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _setup(manager, keypad_state, hold_action=_light("light.turn_on", "light.wifi"))
        manager._hass.services.async_call = AsyncMock(side_effect=HomeAssistantError)
        _run(manager, keypad_state, ("button_2_hold",))
        manager._hass.services.async_call.assert_called_once()


class TestSlotsAndCleanup:
    """Holds follow the same slot rules as presses."""

    def test_dimmer_bottom_half_maps_to_slot_5(
        self,
        manager: Control4Manager,
        dimmer_state: DeviceState,
        dimmer_config: DeviceConfig,
    ) -> None:
        # The bottom half reports as button 6.
        manager._devices[IEEE_DIMMER] = dimmer_state
        bottom = dimmer_config.slots[1]
        bottom.behavior = "keypad"
        bottom.hold_action = _light("light.turn_off")
        manager._store._devices[IEEE_DIMMER] = dimmer_config
        manager._hass.async_create_task = MagicMock(side_effect=_finish)
        publish = _run(
            manager, dimmer_state, ("button_6_hold", "button_6_hold_release")
        )
        assert _payloads(publish) == [
            (Z2M_TOPIC, {"brightness_move": -38}),
            (Z2M_TOPIC, {"brightness_move": 0}),
        ]

    def test_self_load_target_is_resolved(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _setup(
            manager, keypad_state, hold_action=_light("light.turn_on", "__self_load__")
        )
        manager._find_light_entity = MagicMock(return_value=Z2M_LIGHT)
        publish = _run(manager, keypad_state, ("button_2_hold",))
        assert _payloads(publish) == [(Z2M_TOPIC, {"brightness_move_onoff": 38})]

    def test_rate_is_capped(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _setup(
            manager,
            keypad_state,
            hold_action=_light("light.turn_on", brightness_step_pct=500),
        )
        publish = _run(manager, keypad_state, ("button_2_hold",))
        assert _payloads(publish) == [(Z2M_TOPIC, {"brightness_move_onoff": 254})]

    def test_removed_device_stops_its_ramp(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _setup(manager, keypad_state, hold_action=_light("light.toggle"))
        _light_state(manager, "off")
        _run(manager, keypad_state, ("button_2_hold",))
        publish = AsyncMock(return_value=None)
        with patch(
            "custom_components.control4_dimmers.manager.mqtt.async_publish", publish
        ):
            manager._prune_device_state(IEEE_KEYPAD)
        assert _payloads(publish) == [(Z2M_TOPIC, {"brightness_move": 0})]
        assert not manager._held
        assert not manager._ramp_directions

    def test_flood_of_holds_is_rate_limited(
        self, manager: Control4Manager, keypad_state: DeviceState
    ) -> None:
        _setup(manager, keypad_state, hold_action=_light("light.turn_on"))
        publish = _run(
            manager, keypad_state, ("button_2_hold", "button_2_hold_release") * 10
        )
        starts = [p for _, p in _payloads(publish) if "brightness_move_onoff" in p]
        assert len(starts) == ACTION_RATE_LIMIT


class TestAuxiliaryHolds:
    """An auxiliary switch's hold fires events; the firmware dims the load."""

    @pytest.mark.parametrize("paddle", ["paddle_up", "paddle_down"])
    def test_hold_and_release_events(
        self, manager: Control4Manager, dimmer_state: DeviceState, paddle: str
    ) -> None:
        events: list[str] = []
        manager.register_event_callback(
            IEEE_DIMMER, paddle, lambda kind, _context: events.append(kind)
        )
        publish = _run(
            manager,
            dimmer_state,
            (
                f"{paddle}_press",
                f"{paddle}_hold",
                f"{paddle}_hold",
                f"{paddle}_hold_release",
            ),
        )
        assert events == ["pressed", "hold", "released"]
        publish.assert_not_called()

    def test_lost_release_does_not_swallow_the_next_hold(
        self, manager: Control4Manager, dimmer_state: DeviceState
    ) -> None:
        events: list[str] = []
        manager.register_event_callback(
            IEEE_DIMMER, "paddle_up", lambda kind, _context: events.append(kind)
        )
        _run(manager, dimmer_state, ("paddle_up_press", "paddle_up_hold") * 2)
        assert events.count("hold") == 2
