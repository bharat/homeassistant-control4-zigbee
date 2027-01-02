"""Device manager for Control4 Dimmers."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar

from homeassistant.components import mqtt
from homeassistant.const import (
    EVENT_STATE_CHANGED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Context
from homeassistant.core import callback as ha_callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from .audit import (
    AuditMismatch,
    compare_three_way,
    is_cache_only,
    pick_stalest,
    summarize_layers,
)
from .const import (
    AMBIENT_PUSH_COOLDOWN_DEFAULT,
    AUDIT_MODE_HEAL,
    AUDIT_MODES,
    BUTTON_EVENT_TYPES,
    C4_MANUFACTURER_NAME,
    CONF_AUDIT_INTERVAL,
    CONF_AUDIT_MODE,
    CONF_MQTT_TOPIC,
    DEFAULT_AUDIT_INTERVAL,
    DEFAULT_AUDIT_MODE,
    DEFAULT_MQTT_TOPIC,
    DEVICE_TYPE_DIMMER,
    DEVICE_TYPE_KEYPADDIM,
    DEVICE_TYPE_OUTLET,
    DEVICE_TYPE_SLOTS,
    DEVICE_TYPE_SWITCH,
    DEVICE_TYPES,
    DOMAIN,
    LOAD_BEARING_TYPES,
    LOGGER,
    OUTLET_MODELS,
    RELAY_MODELS,
    SLOT_COUNT,
    behavior_wire,
    led_wire,
)
from .models import (
    DeviceConfig,
    DeviceState,
    SlotConfig,
    _extract_color,
    sanitize_payload,
    valid_cooldown,
    valid_hex,
)
from .store import Control4Store  # noqa: TC001

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

# Minimum interval (seconds) between consecutive MQTT sends to the same
# device. C4 config pushes are bursts of ~25 raw c4_cmd messages; sent
# back to back they overrun the Zigbee mesh and some are silently dropped
# (issue #144). Pacing sends this far apart makes delivery reliable.
MIN_SEND_INTERVAL = 0.05

# Minimum interval (seconds) between consecutive MQTT sends to any two
# devices (issue #292). The mesh is shared: two keypads each written at
# the per-device rate double the traffic, and a restore that started in
# the same second as another automation's LED burst lost most of its
# writes. Spacing every send this far apart keeps the mesh-wide rate at
# the one a single device is known to take reliably. A send reserves the
# next free time and sleeps until then, so there is no queue to grow:
# each device has at most one send waiting (its own send lock), and the
# extra wait is bounded by this interval times the number of devices
# that are sending at the same moment.
MESH_SEND_INTERVAL = MIN_SEND_INTERVAL

# Seconds between dimming table reads of different devices.
DIMMING_READ_INTERVAL = 5

# Seconds between ambient light reads of different devices. A read is one
# frame each way, much less than a dimming table read.
AMBIENT_READ_INTERVAL = 1

# Read-after-write verification (issue #145). After a single-slot push we
# read the slot's written parameters back and compare desired vs observed,
# so a silently dropped mesh write becomes a loud, visible failure instead
# of a wrong-colored LED that nobody notices.
#
# VERIFY_SETTLE_MS is how long we wait after a push before reading. The
# measured firmware settle threshold is under 100ms on a quiescent
# single-device mesh; 250ms is roughly 2.5x margin and is flagged for
# tuning. A read taken before the device has settled returns the PRIOR
# value, so reading too early would look like a drop when it is not.
VERIFY_SETTLE_MS = 250
# Longer settle used for the single retry, giving a congested mesh more
# room before we call the write a hard failure.
VERIFY_RETRY_SETTLE_MS = 750
# One retry only; verification must never turn into a polling loop.
VERIFY_MAX_RETRIES = 1
# The audit sweep's heal gets one extra paced re-push (issue #212). The
# interactive verify path keeps its single retry because the user is
# waiting on it, but the sweep is a background pass: giving up after one
# dropped write parks the slot out of sync until the next cycle (up to a
# full day at MAX_AUDIT_INTERVAL), while a second attempt costs one more
# VERIFY_RETRY_SETTLE_MS wait. Still strictly bounded.
AUDIT_HEAL_MAX_RETRIES = 2
# How long to wait (ms) for the converter's seq-matched read to come back
# before giving up on a verify pass.
VERIFY_TIMEOUT_MS = 5000

# A tracked entity in one of these states is neither on nor off, for example a
# light that has not reported yet after a Home Assistant restart. LEDs that
# track it keep the color they have until it reports.
NO_STATE = (STATE_UNAVAILABLE, STATE_UNKNOWN)

# What one read-after-write verify pass ended with (issue #292).
VERIFY_OK = "verified"  # the first read matched
VERIFY_REPUSHED = "repushed"  # mismatch, the re-push landed
VERIFY_FAILED = "failed"  # still mismatched after the re-push
VERIFY_UNREAD = "unread"  # read timed out, publish failed or pass errored

# A single tap emits both c4.dmx.bp (press) and c4.dmx.sc (scene) back to
# back, and both map to the "pressed" event. Whichever arrives first fires
# the event; the other half of the pair is swallowed if it lands within this
# many seconds. Pairing (rather than a plain time debounce) keeps the second
# press of a fast double tap, and a device that only ever sends one of the
# two still gets exactly one "pressed" per tap.
PRESS_PAIR_WINDOW = 2.0

# Default hold-to-dim speed in percent per second (a native C4 hold ramps at
# roughly 18%/s).
HOLD_RAMP_PCT_PER_SECOND = 15
# Fastest rate a Zigbee level "move" command can carry, in steps per second
# (255 means "use the device's default rate").
HOLD_RATE_MAX = 254
# A held button repeats its hold frame about once a second. After this many
# seconds without one, the release frame was lost and the hold is over.
HOLD_TIMEOUT = 3.0

# Inbound MQTT is untrusted: any client that can publish to the broker can
# write a device's state topic or the bridge/devices list. These bound what
# such a publisher can make the integration do.
#
# Software-run button actions per (ieee, slot) within ACTION_RATE_WINDOW
# seconds. A burst beyond this (a replayed or flooded action topic) is
# dropped instead of starting one service call per message.
ACTION_RATE_LIMIT = 4
ACTION_RATE_WINDOW = 1.0
# State payloads buffered for devices not yet in a device list. Buffering
# stops for good once the first list arrives.
PENDING_STATES_MAX = 64
# A device is dropped only after it is missing from this many consecutive
# bridge/devices lists, so one forged or truncated list cannot remove every
# device at once.
MISSING_LISTS_TO_DROP = 2

_IEEE_RE = re.compile(r"0x[0-9a-f]{16}")
_FRIENDLY_NAME_MAX = 128
# Anchored button grammar from the frozen MQTT contract. Click counts above
# 4 still arrive from the converter (issue #178) and are clamped later.
_BUTTON_PRESS_RE = re.compile(r"button_([1-6])_(press|scene)")
_BUTTON_RELEASE_RE = re.compile(r"button_([1-6])_release")
_BUTTON_CLICK_RE = re.compile(r"button_([1-6])_click_([1-9][0-9]?)")
_BUTTON_HOLD_RE = re.compile(r"button_([1-6])_hold(_release)?")
_PADDLE_HOLD_RE = re.compile(r"(paddle_up|paddle_down)_hold(_release)?")
_PADDLE_RE = re.compile(
    r"(paddle_up|paddle_down)_(?:(press|scene|release)|click_([1-9][0-9]?))"
)

# Z2M model strings that identify C4 devices
C4_MODEL_IDS = {
    "C4-APD120",
    "C4-DIM",
    "C4-KD120",
    "C4-KD277",
    "C4-FPD120",
    "C4-KC120277",
    "LDZ-102",
}


class Control4Manager:
    """Manage Control4 device discovery, state, and configuration."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        store: Control4Store,
    ) -> None:
        """Initialize the manager."""
        self._hass = hass
        self._entry = entry
        self._store = store
        self._devices: dict[str, DeviceState] = {}
        self._subscriptions: list[Callable[[], None]] = []
        self._listeners: list[Callable[[], None]] = []
        self._pending_states: dict[str, dict] = {}  # buffered state payloads
        # True once the first bridge/devices list has been processed; after
        # that, state for unknown names is dropped instead of buffered.
        self._device_list_seen = False
        # ieee -> consecutive device lists the device was missing from.
        self._missing_lists: dict[str, int] = {}
        # (ieee, slot) -> monotonic times of recent software-run actions.
        self._action_times: dict[tuple[str, int | str], deque[float]] = {}
        self._detect_sent: set[str] = set()  # IEEEs we've already sent c4_detect to
        # (ieee, slot_id | paddle_id) -> callback(event_type, context)
        self._event_callbacks: dict[
            tuple[str, int | str], Callable[[str, Context | None], None]
        ] = {}
        # (ieee, slot_id | paddle_id) -> (verb that fired "pressed", monotonic
        # time), waiting for the other half of the press/scene pair.
        self._press_pairs: dict[tuple[str, int | str], tuple[str, float]] = {}
        # Buttons held right now, so "hold" fires once per hold even though
        # the device repeats c4.dmx.hc about once a second.
        self._held: set[tuple[str, int | str]] = set()
        # Context of a press whose tap waits for the release, so the event and
        # the action still share one.
        self._waiting_taps: dict[tuple[str, int], Context] = {}
        # Held buttons ramping a Zigbee2MQTT light -> that light's IEEE, so
        # the release can stop it.
        self._moving: dict[tuple[str, int | str], str] = {}
        # Cancels the timer that ends each running hold if its repeats stop.
        self._hold_timers: dict[tuple[str, int | str], Callable[[], None]] = {}
        # Last ramp direction (+1 / -1) per button, for toggle holds.
        self._ramp_directions: dict[tuple[str, int], int] = {}
        self._light_track_unsubs: list[Callable[[], None]] = []  # state listeners
        # resolved tracked entity_id -> [(ieee, slot_id, on_color, off_color)],
        # rebuilt by setup_light_tracking. Kept so a reconnect can re-send
        # every tracked LED (issue #246).
        self._led_tracking: dict[str, list[tuple[str, SlotConfig, str, str]]] = {}
        # Last MQTT connection state reported by HA; None until the first
        # report. A False -> True edge triggers the tracked LED resync.
        self._mqtt_connected: bool | None = None
        self._led_resync_task: asyncio.Task[None] | None = None
        self._led_cooldowns: dict[
            tuple[str, int], float
        ] = {}  # (ieee, slot) -> timestamp
        # (ieee, wire_id) -> color last written to a tracked LED's load-on
        # and load-off slots (modes 03/04), so a state update that doesn't
        # change the color (a brightness step, an attribute change) doesn't
        # write them again.
        self._tracked_load_colors: dict[tuple[str, int], str] = {}
        # Per-device send pacing/serialization (issue #144). _send_locks
        # serializes individual publishes to one device and, together with
        # _next_send_at, spaces them >= MIN_SEND_INTERVAL apart. _push_locks
        # serializes whole config pushes so a second push cannot interleave
        # with one already in flight. Both are keyed by IEEE and created
        # lazily, so sends to different devices stay independent.
        self._send_locks: dict[str, asyncio.Lock] = {}
        self._push_locks: dict[str, asyncio.Lock] = {}
        self._next_send_at: dict[str, float] = {}  # ieee -> monotonic deadline
        # Earliest monotonic time the next send to any device may go out
        # (MESH_SEND_INTERVAL, issue #292).
        self._next_mesh_send_at = 0.0
        # Read-after-write verification state (issue #145). _pending_verifies
        # holds one future per (ieee, slot) we are waiting to read back; it is
        # resolved when a device-state payload carries the matching
        # c4_verified_slot marker. _verify_results holds the last verify
        # outcome per (ieee, slot) so the event entity can surface in_sync /
        # observed values. _verifying is the in-flight guard: a (ieee, slot) is
        # present for the entire verify lifecycle (settle delay plus every
        # retry), so a second schedule for the same slot coalesces instead of
        # racing and overwriting the pending future.
        self._pending_verifies: dict[tuple[str, int], asyncio.Future[None]] = {}
        self._verify_results: dict[tuple[str, int], dict[str, Any]] = {}
        self._verifying: set[tuple[str, int]] = set()
        # Dimming table reads, spaced out so a fresh start doesn't flood the mesh.
        self._dimming_requested: set[str] = set()
        self._dimming_queue: deque[str] = deque()
        self._dimming_task: asyncio.Task[None] | None = None
        # Ambient light reads (c4.dmx.amb 00), one per device per start,
        # spaced out the same way.
        self._ambient_requested: set[str] = set()
        self._ambient_queue: deque[str] = deque()
        self._ambient_task: asyncio.Task[None] | None = None
        # The exact field values the converter's last read-back carried for
        # a slot, captured in _handle_device_state before the pending future
        # resolves. DeviceState merges reads into whatever it already held,
        # so it cannot tell a freshly read field from a stale cached one;
        # this can.
        self._verify_reads: dict[
            tuple[str, int], tuple[dict[str, str], dict[str, str]]
        ] = {}
        # Periodic audit sweep state (issue #199). _audit_unsub cancels the
        # interval timer. _audit_attempts records when each device was last
        # picked (whether or not its reads succeeded) so an unreachable
        # device goes to the back of the queue instead of being picked
        # every tick. _audit_summaries holds the last pass per device for
        # the coverage sensor. _audit_running keeps ticks from overlapping.
        self._audit_unsub: Callable[[], None] | None = None
        self._audit_attempts: dict[str, datetime] = {}
        self._audit_summaries: dict[str, dict[str, Any]] = {}
        self._audit_running = False

    def _option(self, key: str, default: Any) -> Any:
        """Read a setting from entry options, falling back to entry data."""
        options = self._entry.options or {}
        if key in options:
            return options[key]
        return (self._entry.data or {}).get(key, default)

    @property
    def mqtt_topic(self) -> str:
        """Return the configured MQTT base topic."""
        return self._option(CONF_MQTT_TOPIC, DEFAULT_MQTT_TOPIC)

    @property
    def audit_interval(self) -> int:
        """Return the audit sweep interval in minutes (0 disables)."""
        raw = self._option(CONF_AUDIT_INTERVAL, DEFAULT_AUDIT_INTERVAL)
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return DEFAULT_AUDIT_INTERVAL

    @property
    def audit_mode(self) -> str:
        """Return the audit mode: heal (re-push on mismatch) or report."""
        mode = self._option(CONF_AUDIT_MODE, DEFAULT_AUDIT_MODE)
        return mode if mode in AUDIT_MODES else DEFAULT_AUDIT_MODE

    @property
    def devices(self) -> dict[str, DeviceState]:
        """Return all discovered devices keyed by IEEE address."""
        return self._devices

    @property
    def store(self) -> Control4Store:
        """Return the persistent store."""
        return self._store

    def is_registered(self, domain: str, unique_id: str) -> bool:
        """
        Return whether this integration registered an entity before.

        A device's type, load readings and dimming values all arrive in its
        Zigbee2MQTT state, which is not sent again when only this
        integration reloads. Until it is, the entity registry is what
        remembers which entities a device had, so a platform can create
        them right away instead of leaving them as restored placeholders
        (shown unavailable, and offered for deletion).
        """
        registry = er.async_get(self._hass)
        return registry.async_get_entity_id(domain, DOMAIN, unique_id) is not None

    def add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a callback for state changes. Returns unsubscribe function."""
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback)

    def notify_listeners(self) -> None:
        """
        Notify all registered listeners of a state change.

        Each listener runs on its own: one entity that raises (say, a
        sensor handed a value Home Assistant rejects) must not stop every
        entity after it from updating.
        """
        for callback in list(self._listeners):
            try:
                callback()
            except Exception:  # noqa: BLE001
                LOGGER.exception("Control4 state listener %r failed", callback)

    def register_event_callback(
        self,
        ieee_address: str,
        slot_id: int | str,
        callback: Callable[[str, Context | None], None],
    ) -> Callable[[], None]:
        """
        Register a callback for button events on a specific slot or paddle.

        slot_id is an int (1..6) for a button-array slot, or a paddle id
        string ("paddle_up" / "paddle_down") for a local load paddle half.
        The callback receives the event_type string (e.g. "pressed",
        "double_tap") and the Context of the press, so the event entity's
        state write and any action the press runs share one context.
        Returns an unsubscribe callable.
        """
        key = (ieee_address, slot_id)
        self._event_callbacks[key] = callback
        return lambda: self._event_callbacks.pop(key, None)

    def _dispatch_paddle_action(self, device: DeviceState, action_str: str) -> bool:
        """
        Dispatch a local load paddle action (issue #117).

        paddle_up / paddle_down share the button grammar. Firmware drives the
        load directly, so we only surface the event for automations; there is
        no software action to run. Returns True if the action was a paddle.
        """
        hold_match = _PADDLE_HOLD_RE.fullmatch(action_str)
        if hold_match:
            self._track_hold(
                (device.ieee_address, hold_match.group(1)),
                Context(),
                released=hold_match.group(2) is not None,
            )
            return True
        paddle_match = _PADDLE_RE.fullmatch(action_str)
        if not paddle_match:
            return False
        paddle_id = paddle_match.group(1)
        verb = paddle_match.group(2)
        context = Context()
        if verb == "release":
            self.fire_button_event(device.ieee_address, paddle_id, "released", context)
        elif verb in ("press", "scene"):
            if verb == "press":
                self._end_hold((device.ieee_address, paddle_id))
            self._fire_pressed(device.ieee_address, paddle_id, verb, context)
        else:  # click_N
            event_type = _click_count_to_event_type(int(paddle_match.group(3)))
            self.fire_button_event(device.ieee_address, paddle_id, event_type, context)
        return True

    def _fire_pressed(
        self, ieee: str, slot_id: int | str, verb: str, context: Context | None = None
    ) -> bool:
        """
        Fire one "pressed" event per tap from a press/scene pair.

        The firmware sends c4.dmx.bp and c4.dmx.sc for the same tap. The
        first of the two fires "pressed"; the other is dropped if it arrives
        within PRESS_PAIR_WINDOW. A repeat of the same verb is a new tap.
        Returns whether this frame fired the event.
        """
        key = (ieee, slot_id)
        now = time.monotonic()
        pending = self._press_pairs.pop(key, None)
        if pending and pending[0] != verb and now - pending[1] < PRESS_PAIR_WINDOW:
            return False
        self._press_pairs[key] = (verb, now)
        self.fire_button_event(ieee, slot_id, "pressed", context)
        return True

    def _slot_exists(self, device: DeviceState, slot_id: int) -> bool:
        """Return whether a slot belongs to the device's type (True if untyped)."""
        allowed = DEVICE_TYPE_SLOTS.get(self._effective_type(device) or "")
        return allowed is None or slot_id in allowed

    def _allow_action(self, ieee: str, slot_id: int | str) -> bool:
        """Rate-limit software-run actions per (ieee, slot)."""
        key = (ieee, slot_id)
        now = time.monotonic()
        times = self._action_times.setdefault(key, deque())
        while times and now - times[0] >= ACTION_RATE_WINDOW:
            times.popleft()
        if len(times) >= ACTION_RATE_LIMIT:
            return False
        times.append(now)
        return True

    def _schedule_action(
        self, ieee: str, slot_id: int, event_type: str, context: Context
    ) -> None:
        """Run a slot's software action in a task, subject to the rate limit."""
        if not self._allow_action(ieee, slot_id):
            LOGGER.debug(
                "Dropping %s action for %s slot %s: rate limit reached",
                event_type,
                ieee,
                slot_id,
            )
            return
        self._hass.async_create_task(
            self._press_button_task(ieee, slot_id, event_type, context),
            f"c4_action_{ieee}_{slot_id}",
        )

    def _dispatch_button_action(  # noqa: PLR0911, PLR0912
        self, device: DeviceState, action_str: str
    ) -> None:
        """Parse an action string from Z2M and dispatch to event entities."""
        if not action_str or not isinstance(action_str, str):
            return

        if self._dispatch_paddle_action(
            device, action_str
        ) or self._dispatch_hold_action(device, action_str):
            return

        # One context per physical press, shared by the event entity's state
        # write and any action the press runs, so the logbook and automation
        # traces can tie the two together.
        context = Context()

        # Press or scene: button_N_press (c4.dmx.bp), button_N_scene (c4.dmx.sc)
        press_match = _BUTTON_PRESS_RE.fullmatch(action_str)
        if press_match:
            slot_id = self._button_slot(device, int(press_match.group(1)))
            if not self._slot_exists(device, slot_id):
                return
            is_scene = press_match.group(2) == "scene"
            if not is_scene:
                # A new press means any earlier hold is over, even if its
                # release frame was lost.
                self._end_hold((device.ieee_address, slot_id))
            new_tap = self._fire_pressed(
                device.ieee_address, slot_id, press_match.group(2), context
            )
            config = self._store.get_device(device.ieee_address)
            slot = self._find_slot(config, slot_id) if config else None
            behavior = slot.behavior if slot else "keypad"
            # Load-control behaviors: the firmware switches the load itself
            # on a physical press (push_config writes the matching firmware
            # mode: 00=on, 01=off, 02=toggle) and a follow_load LED tracks
            # the light state, so neither the press nor the scene frame may
            # drive the load from software. Doing so switched the load a
            # second time about a second later, and a toggle landing
            # mid-ramp left the dimmer's remembered level near zero
            # (issue #242). Explicit press_button service calls still act.
            # Programmable buttons: the press frame executes tap_action
            # immediately, unless double_tap is configured, in which case
            # the click_count frame decides. With a hold_action the tap waits
            # for the scene frame instead: the device sends it when a short
            # press is released and never for a hold, so a hold does not
            # tap first. If no scene frame comes, the release or click_count
            # frame runs the waiting tap.
            if behavior in ("load_on", "load_off", "toggle_load") or (
                slot and slot.double_tap_action
            ):
                return
            if slot and slot.hold_action:
                key = (device.ieee_address, slot_id)
                if not is_scene:
                    self._waiting_taps[key] = context
                elif not self._run_waiting_tap(key) and new_tap:
                    # A scene frame without its press frame is still a tap.
                    self._schedule_action(*key, "pressed", context)
            elif not is_scene:
                self._schedule_action(device.ieee_address, slot_id, "pressed", context)
            return

        # button_N_release  (from c4.dmx.br)
        release_match = _BUTTON_RELEASE_RE.fullmatch(action_str)
        if release_match:
            slot_id = self._button_slot(device, int(release_match.group(1)))
            if not self._slot_exists(device, slot_id):
                return
            self.fire_button_event(device.ieee_address, slot_id, "released", context)
            self._run_waiting_tap((device.ieee_address, slot_id))
            return

        # button_N_click_C  (from c4.dmx.cc)
        click_match = _BUTTON_CLICK_RE.fullmatch(action_str)
        if click_match:
            slot_id = self._button_slot(device, int(click_match.group(1)))
            if not self._slot_exists(device, slot_id):
                return
            count = int(click_match.group(2))
            event_type = _click_count_to_event_type(count)
            self.fire_button_event(device.ieee_address, slot_id, event_type, context)
            self._run_waiting_tap((device.ieee_address, slot_id))
            # Load-control buttons: firmware handles load, skip software actions
            config = self._store.get_device(device.ieee_address)
            slot = self._find_slot(config, slot_id) if config else None
            if slot and slot.behavior in ("load_on", "load_off", "toggle_load"):
                return
            # Programmable buttons: execute action based on click count
            if count == 1:
                # Only fires when double_tap is configured (debounced)
                if slot and slot.double_tap_action:
                    self._schedule_action(
                        device.ieee_address, slot_id, "single_tap", context
                    )
            elif count == 2:  # noqa: PLR2004
                self._schedule_action(
                    device.ieee_address, slot_id, "double_tap", context
                )
            return

    def _run_waiting_tap(self, key: tuple[str, int]) -> bool:
        """Run the tap a press left waiting, once. Returns whether one was."""
        context = self._waiting_taps.pop(key, None)
        if context is None:
            return False
        self._schedule_action(*key, "pressed", context)
        return True

    def _dispatch_hold_action(self, device: DeviceState, action_str: str) -> bool:
        """
        Handle button_N_hold / button_N_hold_release (c4.dmx.hc / c4.dmx.he).

        Returns True if the action was a hold frame. The device sends
        c4.dmx.hc about 400 ms into a press, repeats it about once a second
        while the button stays down, and sends c4.dmx.he on release. "hold"
        fires once per hold and "released" when it ends. A hold_action aimed
        at a light ramps it until the release; any other hold_action runs on
        every repeat.
        """
        hold_match = _BUTTON_HOLD_RE.fullmatch(action_str)
        if not hold_match:
            return False
        ieee = device.ieee_address
        slot_id = self._button_slot(device, int(hold_match.group(1)))
        if not self._slot_exists(device, slot_id):
            return True
        key = (ieee, slot_id)
        context = Context()
        released = hold_match.group(2) is not None
        new_hold = self._track_hold(key, context, released=released)
        if released:
            return True
        self._waiting_taps.pop(key, None)
        config = self._store.get_device(ieee)
        slot = self._find_slot(config, slot_id) if config else None
        # The firmware dims its own load while a load button is held.
        if (
            slot is not None
            and slot.hold_action
            and slot.behavior not in ("load_on", "load_off", "toggle_load")
        ):
            self._run_hold_action(key, slot.hold_action, context, new_hold=new_hold)
        return True

    def _track_hold(
        self, key: tuple[str, int | str], context: Context, *, released: bool
    ) -> bool:
        """
        Fire "hold" once per hold and "released" when it ends.

        Returns whether this frame started a new hold.
        """
        if released:
            if key in self._held:
                self.fire_button_event(*key, "released", context)
            self._end_hold(key)
            return False
        self._restart_hold_timer(key)
        if key in self._held:
            return False
        self._held.add(key)
        self.fire_button_event(*key, "hold", context)
        return True

    def _restart_hold_timer(self, key: tuple[str, int | str]) -> None:
        """End the hold by itself if no repeat follows within HOLD_TIMEOUT."""
        if cancel := self._hold_timers.pop(key, None):
            cancel()

        @ha_callback
        def _timed_out(_now: datetime) -> None:
            self._hold_timers.pop(key, None)
            LOGGER.debug("Hold on %s slot %s ended without a release", *key)
            self._track_hold(key, Context(), released=True)

        self._hold_timers[key] = async_call_later(self._hass, HOLD_TIMEOUT, _timed_out)

    def _run_hold_action(
        self, key: tuple[str, int], action: Any, context: Context, *, new_hold: bool
    ) -> None:
        """Start or continue a ramp, or run any other hold action once more."""
        ieee, slot_id = key
        ramp = self._hold_ramp(key, action, new_hold=new_hold)
        if ramp is None:
            self._schedule_action(ieee, slot_id, "hold", context)
            return
        target, step = ramp
        target_ieee = self._z2m_light_ieee(target)
        if target_ieee is not None and not new_hold:
            return  # already ramping by itself until the release
        if not self._allow_action(ieee, slot_id):
            return
        if target_ieee is None:
            # Not a plain Zigbee2MQTT light: step it once per repeat instead.
            self._hass.async_create_task(
                self._async_step_light(target, step, context),
                f"c4_hold_step_{ieee}_{slot_id}",
            )
            return
        rate = min(HOLD_RATE_MAX, max(1, round(abs(step) * 255 / 100)))
        self._moving[key] = target_ieee
        # Brightening also turns an off light on.
        self._publish_move(
            target_ieee,
            {"brightness_move_onoff": rate} if step > 0 else {"brightness_move": -rate},
        )

    def _end_hold(self, key: tuple[str, int | str]) -> None:
        """Forget a hold and stop the light it was ramping, if any."""
        self._held.discard(key)
        if cancel := self._hold_timers.pop(key, None):
            cancel()
        target_ieee = self._moving.pop(key, None)
        if target_ieee is not None:
            self._publish_move(target_ieee, {"brightness_move": 0})

    def _publish_move(self, ieee: str, payload: dict[str, int]) -> None:
        """Send a brightness_move to any Zigbee2MQTT light, by IEEE."""
        self._hass.async_create_task(
            self._async_publish_move(ieee, payload), f"c4_hold_move_{ieee}"
        )

    async def _async_publish_move(self, ieee: str, payload: dict[str, int]) -> None:
        """Publish a brightness_move; nothing awaits this, so log a failure."""
        try:
            await mqtt.async_publish(
                self._hass, f"{self.mqtt_topic}/{ieee}/set", json.dumps(payload), qos=1
            )
        except HomeAssistantError as err:
            LOGGER.warning("Hold-to-dim command for %s not sent: %s", ieee, err)

    async def _async_step_light(
        self, entity_id: str, step: float, context: Context
    ) -> None:
        """Step a light's brightness once; nothing awaits this, so log a failure."""
        try:
            await self._hass.services.async_call(
                "light",
                "turn_on",
                {"entity_id": entity_id, "brightness_step_pct": step, "transition": 1},
                context=context,
            )
        except HomeAssistantError as err:
            LOGGER.warning("Hold-to-dim step for %s failed: %s", entity_id, err)

    def _hold_ramp(
        self, key: tuple[str, int], action: Any, *, new_hold: bool
    ) -> tuple[str, float] | None:
        """
        Read a hold action as a ramp: (target light, signed % per second).

        light.turn_on brightens, light.turn_off dims, and light.toggle
        alternates: it brightens an off light, otherwise it reverses this
        button's last direction, starting with dim. Returns None for any
        other action, which then simply repeats while held.
        """
        parsed = _parse_ramp_action(action)
        if parsed is None:
            return None
        service, entity_id, step = parsed
        target = self._resolve_entity_id(key[0], entity_id)
        if target is None:
            return None
        if service == "light.turn_on":
            return target, step
        if service == "light.turn_off":
            return target, -abs(step)
        if new_hold or key not in self._ramp_directions:
            state = self._hass.states.get(target)
            if state is None or state.state != "on":
                direction = 1
            else:
                direction = -self._ramp_directions.get(key, 1)
            self._ramp_directions[key] = direction
        return target, abs(step) * self._ramp_directions[key]

    def _z2m_light_ieee(self, entity_id: str) -> str | None:
        """
        Return the IEEE of a single-endpoint Zigbee2MQTT light, or None.

        Zigbee2MQTT's unique ID for one is <ieee>_light_<base topic>. A
        multi-endpoint light (light_l1) or a group doesn't match and is
        stepped instead.
        """
        entry = er.async_get(self._hass).async_get(entity_id)
        if entry is None or entry.platform != "mqtt":
            return None
        ieee, _, rest = entry.unique_id.partition("_")
        if not _IEEE_RE.fullmatch(ieee) or rest != f"light_{self.mqtt_topic}":
            return None
        return ieee

    def _button_slot(self, device: DeviceState, button: int) -> int:
        """
        Map a reported button number to the slot it belongs to.

        A dimmer or relay switch has only a top and a bottom half, but the
        wire a half reports on varies by hardware: an APD120 and an SW120277
        both send the bottom half as button 6 (wire 05) while the dimmer
        layout keeps Bottom on slot 5, where its LED lives (its load
        behaviour is written to wire 05 as well, see BEHAVIOR_WIRES). On those types
        buttons 1-3 are the top half and 4-6 the bottom half. Numbers outside
        1-6 (an older converter reporting the paddle as button 8 or 9) pass
        through unmapped so they match no slot and drive no load action.
        """
        device_type = self._effective_type(device)
        if device_type not in (DEVICE_TYPE_DIMMER, DEVICE_TYPE_SWITCH):
            return button
        if not 1 <= button <= SLOT_COUNT:
            return button
        top, bottom = DEVICE_TYPE_SLOTS[device_type]
        return top if button <= SLOT_COUNT // 2 else bottom

    def fire_button_event(
        self,
        ieee: str,
        slot_id: int | str,
        event_type: str,
        context: Context | None = None,
    ) -> None:
        """Fire a button/paddle event on the event entity for a slot."""
        if event_type not in BUTTON_EVENT_TYPES:
            # Defense in depth (issue #178): an undeclared type makes HA's
            # EventEntity raise, aborting the MQTT message handler and
            # dropping the rest of the payload with it.
            LOGGER.debug(
                "Dropping undeclared button event type %s for %s slot %s",
                event_type,
                ieee,
                slot_id,
            )
            return
        cb = self._event_callbacks.get((ieee, slot_id))
        if cb is not None:
            cb(event_type, context)
            LOGGER.debug("Button event: %s slot %s -> %s", ieee, slot_id, event_type)

    async def async_start(self) -> None:
        """Start MQTT subscriptions for device discovery and state."""
        topic = self.mqtt_topic

        unsub_bridge = await mqtt.async_subscribe(
            self._hass,
            f"{topic}/bridge/devices",
            self._handle_bridge_devices,
        )
        self._subscriptions.append(unsub_bridge)

        unsub_state = await mqtt.async_subscribe(
            self._hass,
            f"{topic}/+",
            self._handle_device_state,
        )
        self._subscriptions.append(unsub_state)

        # A publish while the broker is away fails, and a failed LED
        # tracking push leaves the keypad showing the wrong color until
        # the tracked light next changes. Re-sync every tracked LED once
        # the connection is back (issue #246).
        self._subscriptions.append(
            mqtt.async_subscribe_connection_status(
                self._hass, self._on_mqtt_connection_change
            )
        )

        self.start_audit_sweep()
        LOGGER.debug("Control4 manager started, subscribed to %s", topic)

    async def async_stop(self) -> None:
        """Unsubscribe from MQTT and state listeners."""
        self.stop_audit_sweep()
        if self._dimming_task is not None:
            self._dimming_task.cancel()
            self._dimming_task = None
        if self._ambient_task is not None:
            self._ambient_task.cancel()
            self._ambient_task = None
        if self._led_resync_task is not None:
            self._led_resync_task.cancel()
            self._led_resync_task = None
        for unsub in self._subscriptions:
            unsub()
        self._subscriptions.clear()
        # No release frame will reach this instance, so stop moving lights now.
        for held in list(self._held):
            self._end_hold(held)
        self._waiting_taps.clear()
        for unsub in self._light_track_unsubs:
            unsub()
        self._light_track_unsubs.clear()

    async def _handle_bridge_devices(self, msg: mqtt.ReceiveMessage) -> None:
        """
        Handle zigbee2mqtt/bridge/devices message to discover C4 devices.

        The list is untrusted input. Entries need a well-formed IEEE
        address and a plain friendly name, a name already held by another
        device is refused (so a forged list cannot swap two devices'
        names and redirect their traffic), and a device is only dropped
        after it is missing from MISSING_LISTS_TO_DROP lists in a row.
        """
        payload = msg.payload
        if isinstance(payload, bytes):
            payload = payload.decode(errors="replace")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                return

        if not isinstance(payload, list):
            return

        seen: set[str] = set()
        claimed: dict[str, str] = {}  # friendly name -> ieee, this list
        for device_info in payload:
            if not isinstance(device_info, dict):
                continue
            if not _is_control4_device(device_info):
                continue
            ieee = self._accept_device_entry(device_info, claimed)
            if ieee is not None:
                seen.add(ieee)

        self._drop_missing_devices(seen)
        self._device_list_seen = True
        self._replay_pending_states()
        for ieee in seen:
            if (device := self._devices.get(ieee)) is not None:
                self._maybe_read_ambient(device)
        self.setup_light_tracking()
        self.notify_listeners()

    def _accept_device_entry(
        self, device_info: dict[str, Any], claimed: dict[str, str]
    ) -> str | None:
        """
        Apply one Control4 entry of a device list.

        Returns the IEEE if the device is (still) known afterwards, so the
        caller counts it as present, or None if the entry was refused.
        """
        ieee = device_info.get("ieee_address")
        if not isinstance(ieee, str) or not _IEEE_RE.fullmatch(ieee):
            LOGGER.warning("Ignoring Control4 device with invalid IEEE %r", ieee)
            return None
        friendly_name = device_info.get("friendly_name", ieee)
        # Some devices prefix their Zigbee modelID (the ROS reports
        # "c4:control4_light:C4-V-ROSW120"); keep only the model.
        model_id = _str_field(device_info, "model_id").rsplit(":", 1)[-1]
        existing = self._devices.get(ieee)

        name_ok = _valid_friendly_name(friendly_name)
        if not name_ok:
            LOGGER.warning(
                "Ignoring invalid friendly name %r for Control4 device %s",
                friendly_name,
                ieee,
            )
        else:
            holder = self._find_device_by_name(friendly_name)
            taken = (holder is not None and holder.ieee_address != ieee) or (
                claimed.get(friendly_name, ieee) != ieee
            )
            if taken:
                LOGGER.warning(
                    "Ignoring friendly name %r for Control4 device %s: "
                    "another device already uses it",
                    friendly_name,
                    ieee,
                )
                name_ok = False

        if existing is None:
            if not name_ok:
                return None
            claimed[friendly_name] = ieee
            existing = DeviceState(
                ieee_address=ieee,
                friendly_name=friendly_name,
                model_id=model_id,
            )
            self._devices[ieee] = existing
            LOGGER.info(
                "Discovered Control4 device: %r (%s) model=%r",
                friendly_name,
                ieee,
                model_id,
            )
        else:
            if name_ok and existing.friendly_name != friendly_name:
                LOGGER.warning(
                    "Control4 device renamed: %r -> %r (%s)",
                    existing.friendly_name,
                    friendly_name,
                    ieee,
                )
                existing.friendly_name = friendly_name
                self._update_device_registry_name(ieee, friendly_name)
            claimed[existing.friendly_name] = ieee
            existing.model_id = model_id
        # The outlet relay has no c4.dmx.dim answer, so its type comes
        # from the model. Setting it also keeps c4_detect from being
        # sent to a device whose converter can't take it.
        if _is_outlet(device_info):
            existing.device_type = DEVICE_TYPE_OUTLET
        return ieee

    def _drop_missing_devices(self, seen: set[str]) -> None:
        """Drop devices missing from MISSING_LISTS_TO_DROP lists in a row."""
        for ieee in list(self._devices):
            if ieee in seen:
                self._missing_lists.pop(ieee, None)
                continue
            misses = self._missing_lists.get(ieee, 0) + 1
            if misses < MISSING_LISTS_TO_DROP:
                self._missing_lists[ieee] = misses
                LOGGER.info(
                    "Control4 device %s missing from the device list; it is "
                    "removed if the next list leaves it out too",
                    ieee,
                )
                continue
            LOGGER.warning("Control4 device removed: %s", ieee)
            del self._devices[ieee]
            self._missing_lists.pop(ieee, None)
            self._prune_device_state(ieee)

    def _replay_pending_states(self) -> None:
        """Apply state payloads that arrived before the first device list."""
        pending, self._pending_states = self._pending_states, {}
        applied = 0
        for name, payload in pending.items():
            device = self._find_device_by_name(name)
            if device is None:
                continue
            try:
                device.update_from_mqtt(payload)
                self._maybe_auto_detect(device)
            except Exception:  # noqa: BLE001
                LOGGER.exception("Could not apply buffered state for %r", name)
                continue
            applied += 1
        if applied:
            LOGGER.debug("Applied %d buffered state payloads after discovery", applied)

    def _prune_device_state(self, ieee: str) -> None:
        """
        Drop a removed device's per-device bookkeeping.

        Pacing locks and deadlines (issue #144), verify results and
        in-flight guards (issue #145), and audit records (issue #199) are
        all keyed by IEEE and would otherwise grow unbounded as devices
        come and go. Pending verify futures are left in place; the verify
        pass aborts on its own when it wakes to find the device gone (see
        _read_slot), so we never cancel a coroutine that is mid-await.
        """
        self._send_locks.pop(ieee, None)
        self._push_locks.pop(ieee, None)
        self._next_send_at.pop(ieee, None)
        for key in [k for k in self._verify_results if k[0] == ieee]:
            del self._verify_results[key]
        for key in [k for k in self._verifying if k[0] == ieee]:
            self._verifying.discard(key)
        for key in [k for k in self._verify_reads if k[0] == ieee]:
            del self._verify_reads[key]
        for key in [k for k in self._press_pairs if k[0] == ieee]:
            del self._press_pairs[key]
        for held in [k for k in self._held if k[0] == ieee]:
            self._end_hold(held)
        for held in [k for k in self._waiting_taps if k[0] == ieee]:
            del self._waiting_taps[held]
        for held in [k for k in self._ramp_directions if k[0] == ieee]:
            del self._ramp_directions[held]
        for key in [k for k in self._action_times if k[0] == ieee]:
            del self._action_times[key]
        for key in [k for k in self._led_cooldowns if k[0] == ieee]:
            del self._led_cooldowns[key]
        self._detect_sent.discard(ieee)
        self._dimming_requested.discard(ieee)
        self._ambient_requested.discard(ieee)
        self._audit_attempts.pop(ieee, None)
        self._audit_summaries.pop(ieee, None)

    async def _handle_device_state(self, msg: mqtt.ReceiveMessage) -> None:
        """Handle per-device state messages from Z2M."""
        topic = msg.topic
        base = self.mqtt_topic

        if topic.startswith(f"{base}/bridge/"):
            return

        device_name = topic[len(base) + 1 :]
        if not device_name or "/" in device_name:
            return

        payload = msg.payload
        if isinstance(payload, bytes):
            payload = payload.decode(errors="replace")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                return
        if not isinstance(payload, dict):
            return
        payload = sanitize_payload(payload)

        device = self._find_device_by_name(device_name)
        if device is None:
            # Device not yet known (bridge/devices may not have arrived).
            # Buffer the payload so it can be applied after discovery, but
            # only until the first device list, and only up to a cap: every
            # non-C4 Zigbee device (and any name a broker client invents)
            # lands here too.
            if not self._device_list_seen and (
                device_name in self._pending_states
                or len(self._pending_states) < PENDING_STATES_MAX
            ):
                self._pending_states[device_name] = payload
            return

        device.update_from_mqtt(payload)

        # A retained message is a replay of old state (from the broker, at
        # every Home Assistant start and reload), not something the device
        # just did. Its state is still applied above, but it must not run a
        # button's action or answer a verify read.
        if getattr(msg, "retain", False) is not True:
            # Resolve a pending read-back verify (issue #145). The converter
            # echoes c4_verified_slot alongside the observed values in the
            # same payload, so by the time we get here DeviceState already
            # holds the observed values the verify pass will compare against.
            verified_slot = payload.get("c4_verified_slot")
            if verified_slot is not None:
                self._resolve_verify(device.ieee_address, verified_slot, payload)

            # Dispatch button action events (press / click) to event entities.
            action = payload.get("action")
            if action:
                self._dispatch_button_action(device, action)

        self._maybe_auto_detect(device)
        self._maybe_read_dimming(device)
        self._maybe_read_ambient(device)

        self.notify_listeners()

    def _find_device_by_name(self, friendly_name: str) -> DeviceState | None:
        """Find a device by its Z2M friendly name."""
        for device in self._devices.values():
            if device.friendly_name == friendly_name:
                return device
        return None

    def get_device_info(
        self, ieee_address: str, *, include_action_data: bool = True
    ) -> dict[str, Any] | None:
        """
        Get combined device state + config for the websocket API.

        include_action_data=False drops the data of every stored slot
        action. Action data can hold secrets (an alarm code, a token for a
        REST call), so only administrators get to read it.
        """
        state = self._devices.get(ieee_address)
        if state is None:
            return None
        config = self._store.get_device(ieee_address)
        config_dict = config.to_dict() if config else None
        if config_dict is not None and not include_action_data:
            config_dict = _strip_action_data(config_dict)
        return {
            "ieee_address": ieee_address,
            "friendly_name": state.friendly_name,
            "model_id": state.model_id,
            "device_type": state.device_type,
            "available": state.available,
            "brightness": state.brightness,
            "state": state.state,
            "led_colors": {str(k): v for k, v in state.led_colors.items()},
            "button_configs": {str(k): v for k, v in state.button_configs.items()},
            "config": config_dict,
            # The entity that drives this device's own load, resolved here
            # through the registries so the card never has to guess it
            # from a friendly name.
            "load_entity_id": self.load_entity_id(ieee_address),
        }

    def get_all_devices_info(
        self, *, include_action_data: bool = True
    ) -> list[dict[str, Any]]:
        """Get info for all discovered devices."""
        return [
            info
            for ieee in self._devices
            if (
                info := self.get_device_info(
                    ieee, include_action_data=include_action_data
                )
            )
            is not None
        ]

    async def async_configure_device(
        self,
        ieee_address: str,
        device_type_override: str | None = None,
        slots: list[dict[str, Any]] | None = None,
        faceplate_color: str | None = None,
        backlight_color: str | None = None,
    ) -> None:
        """Save device configuration and push LED colors via MQTT."""
        state = self._devices.get(ieee_address)
        if state is None:
            LOGGER.error("Cannot configure unknown device: %r", ieee_address)
            return

        config = self._store.get_device(ieee_address) or DeviceConfig(
            ieee_address=ieee_address,
            friendly_name=state.friendly_name,
            device_type=state.device_type or "",
        )

        if device_type_override is not None:
            config.device_type_override = device_type_override or None

        if slots is not None:
            config.slots = [SlotConfig.from_dict(s) for s in slots]

        if faceplate_color is not None:
            config.faceplate_color = faceplate_color

        backlight_changed = (
            backlight_color is not None and backlight_color != config.backlight_color
        )
        if backlight_changed:
            config.backlight_color = backlight_color

        config.friendly_name = state.friendly_name
        # The live type comes from MQTT and is untrusted. Record it only
        # when the stored config has no type yet (the type the user saw in
        # the card is then this live one); never let a live report replace
        # a stored type.
        if state.device_type and not config.effective_type:
            config.device_type = state.device_type

        # Seed default slots when a device is typed but has no slots yet.
        # Only seed when the caller did not provide slots at all (slots is None),
        # so an explicit empty list is respected as "clear my slots".
        seeded = False
        if slots is None and not config.slots and config.effective_type in DEVICE_TYPES:
            config.slots = self.get_default_slots(config.effective_type)
            seeded = True
            LOGGER.info(
                "Seeded %d default slots for %s (type %s)",
                len(config.slots),
                config.friendly_name,
                config.effective_type,
            )

        await self._store.async_save_device(config)

        if slots is not None or seeded:
            await self._push_slot_config(state, config)
        elif backlight_changed:
            async with self._device_lock(self._push_locks, state.ieee_address):
                await self._send_backlight(state, config)

        self.setup_light_tracking()
        self.notify_listeners()

    async def async_push_config(self, ieee_address: str) -> bool:
        """
        Re-push a device's stored config to firmware.

        Resends the stored slot config over MQTT, rebuilds light
        tracking, and notifies listeners without mutating anything in
        the store. Returns False if the device or its config is unknown.
        Raises HomeAssistantError if a push to the device is already in
        flight, so repeated calls cannot queue up bursts of mesh traffic
        (issue #144).
        """
        state = self._devices.get(ieee_address)
        config = self._store.get_device(ieee_address)
        if state is None or config is None:
            LOGGER.error("Cannot push config for unknown device: %s", ieee_address)
            return False
        lock = self._push_locks.get(ieee_address)
        if lock is not None and lock.locked():
            msg = f"A config push to {state.friendly_name} is already in progress"
            raise HomeAssistantError(msg)
        await self._push_slot_config(state, config)
        self.setup_light_tracking()
        self.notify_listeners()
        return True

    # Map our behavior names to c4.dmx.btn firmware values:
    #   00=load_on, 01=load_off, 02=toggle, 03=programmable
    #   (sends events, no load control), 04=momentary hold, 05=disabled
    _BEHAVIOR_TO_FIRMWARE: ClassVar[dict[str, int]] = {
        "keypad": 3,  # programmable: sends events, software handles actions
        "toggle_load": 2,
        "load_on": 0,
        "load_off": 1,
    }

    # LED-mode selector trio over the wire. Each tuple is
    # (param 00, param 01, param 02-or-None):
    #   param 00 = which wire to listen to for press triggers. For
    #     push_release this must be the slot's own wire; the integration
    #     overrides this dynamically below. For fixed and follow_load,
    #     the value is 0x00 (no press listener).
    #   param 01 = behavior mode (00 = Programmed, 01 = Follow Load,
    #                             02 = Push/Release)
    #   param 02 = connection/load ID, only written for Follow Load
    # Mode 03 (RGB) is reused as "on color" / "load-on color" / "press color"
    # and mode 04 as "off color" / "load-off color" / "release color"
    # depending on the selected mode. Mode 05 is the persistent override
    # used by the integration to drive the LED in software for "fixed".
    _LED_MODE_TO_FIRMWARE: ClassVar[dict[str, tuple[int, int, int | None]]] = {
        "fixed": (0x00, 0x00, None),
        "follow_load": (0x00, 0x01, 0x00),
        # param 00 here is a placeholder; _push_slot_config substitutes
        # the slot's own wire so each push_release LED listens to its
        # own button press, not wire 04's.
        "push_release": (0x00, 0x02, None),
    }

    @staticmethod
    def _device_lock(locks: dict[str, asyncio.Lock], ieee_address: str) -> asyncio.Lock:
        """Return the per-device lock for an IEEE, creating it on first use."""
        lock = locks.get(ieee_address)
        if lock is None:
            lock = asyncio.Lock()
            locks[ieee_address] = lock
        return lock

    async def _push_slot_config(self, state: DeviceState, config: DeviceConfig) -> None:
        """Push every slot's LED colors and button config to the device."""
        LOGGER.debug(
            "Pushing config for %d slots to %s",
            len(config.slots),
            state.friendly_name,
        )
        # Hold the per-device push lock for the whole push so a second push
        # to the same device cannot interleave its commands with this one
        # (issue #144). async_send_mqtt takes a separate, finer send lock,
        # so there is no self-deadlock.
        async with self._device_lock(self._push_locks, state.ieee_address):
            for slot in config.slots:
                await self._send_slot_commands(state, slot)
            await self._send_backlight(state, config)

    async def _send_backlight(self, state: DeviceState, config: DeviceConfig) -> None:
        """
        Write the stored keypad backlight color, if one is set.

        Param 05 of c4.dmx.blc set 00 is the backlight color; the firmware
        applies it to the hidden backlight LEDs (06-0c) at once, and
        000000 turns the backlight off. Devices without backlight hardware
        (APD120 dimmers) accept the command and show nothing.
        """
        if config.backlight_color is None:
            return
        color = _cmd_color(config.backlight_color, state, "backlight")
        if color is None:
            return
        await self.async_send_mqtt(
            state.ieee_address,
            {"c4_cmd": f"c4.dmx.blc 00 05 {color}"},
        )

    async def _push_single_slot(
        self, state: DeviceState, config: DeviceConfig, slot_id: int
    ) -> bool:
        """
        Push only one slot's commands, for a single-slot change (issue #144).

        Avoids re-publishing the whole device when just one slot changed.
        Returns False if the slot is not in the config.
        """
        slot = self._find_slot(config, slot_id)
        if slot is None:
            LOGGER.warning(
                "Cannot push unknown slot %d for %s; nothing sent",
                slot_id,
                state.friendly_name,
            )
            return False
        LOGGER.debug(
            "Pushing config for slot %d to %s",
            slot_id,
            state.friendly_name,
        )
        async with self._device_lock(self._push_locks, state.ieee_address):
            await self._send_slot_commands(state, slot)
        return True

    # Whole-device _push_slot_config / push_config are intentionally NOT
    # auto-verified: verifying every slot would multiply mesh read traffic.
    # The one exception is a snapshot restore (schedule_config_verify).

    def schedule_config_verify(self, ieee_address: str) -> None:
        """
        Schedule a read-back verify for every stored slot of a device.

        Used after a snapshot restore (issue #219). The restore pushes raw
        firmware commands that Zigbee2MQTT does not cache, so without a
        read-back its cached LED colors keep the pre-restore values until
        the next audit. Each read confirms the restore landed (re-pushing
        once if not) and refreshes the cache. Reads are paced like every
        other send to the device. Once every slot's pass has finished, one
        line reports the outcome for the whole device (issue #292).
        """
        state = self._devices.get(ieee_address)
        config = self._store.get_device(ieee_address)
        if state is None or config is None:
            return
        passes: dict[int, asyncio.Task[str]] = {}
        for slot in config.slots:
            task = self.schedule_slot_verify(state, config, slot.slot_id)
            if task is not None:
                passes[slot.slot_id] = task
        if passes:
            self._hass.async_create_task(
                self._log_config_verify(state.friendly_name, passes),
                f"c4_verify_summary_{ieee_address}",
            )

    @staticmethod
    async def _log_config_verify(
        friendly_name: str, passes: dict[int, asyncio.Task[str]]
    ) -> None:
        """
        Log how a restore's read-back went, once every slot has finished.

        One INFO line when every slot is verified (naming the slots whose
        re-push landed), or one WARNING naming the slots that still miss
        after the re-push and the slots that could not be read back.
        """
        results = await asyncio.gather(*passes.values(), return_exceptions=True)
        outcomes = dict(zip(passes, results, strict=True))
        repushed = [s for s, o in outcomes.items() if o == VERIFY_REPUSHED]
        failed = [s for s, o in outcomes.items() if o == VERIFY_FAILED]
        unread = [
            s
            for s, o in outcomes.items()
            if o not in (VERIFY_OK, VERIFY_REPUSHED, VERIFY_FAILED)
        ]
        if failed or unread:
            LOGGER.warning(
                "Restore verify for %s incomplete: slots %s still out of sync "
                "after the re-push, slots %s not read back, slots %s verified "
                "after a re-push (%d of %d verified)",
                friendly_name,
                failed or "none",
                unread or "none",
                repushed or "none",
                len(outcomes) - len(failed) - len(unread),
                len(outcomes),
            )
            return
        LOGGER.info(
            "Restore verify for %s: all %d slot(s) verified, re-pushed slots: %s",
            friendly_name,
            len(outcomes),
            repushed or "none",
        )

    def schedule_slot_verify(
        self, state: DeviceState, config: DeviceConfig, slot_id: int
    ) -> asyncio.Task[str] | None:
        """
        Schedule a non-blocking read-back verify for one slot (issue #145).

        Fire-and-forget: the caller's service returns immediately and a
        failed or timed-out verify cannot wedge it. Called after a
        single-slot push has landed.

        At most one verify per (ieee, slot) runs at a time. A second schedule
        while one is in flight coalesces (logs and returns) rather than
        starting a racing pass that could orphan the first's pending future.

        Coalescing is only safe because the slot handed to the in-flight
        verify is a live reference into the store (store.get_device returns
        the stored object; set_slot_led mutates it in place before pushing).
        A write that coalesces is therefore still verified: the pending
        verify compares the device read against the slot's current values
        and its retry re-pushes them on mismatch. If get_device is ever
        changed to return a copy, coalescing would silently skip verifying
        the later write; revisit this guard before making that refactor.

        Returns the verify task (its result is one of the VERIFY_*
        outcomes), or None when nothing was started.
        """
        slot = self._find_slot(config, slot_id)
        if slot is None:
            return None
        key = (state.ieee_address, slot_id)
        if key in self._verifying:
            LOGGER.debug(
                "verify already in flight for %s slot %d, coalescing",
                state.friendly_name,
                slot_id,
            )
            return None
        # Mark in flight synchronously (before the task actually runs) so a
        # second schedule in the same tick sees the guard. The slot object is
        # passed through so _verify_slot / _verify_once do not look it up again.
        self._verifying.add(key)
        return self._hass.async_create_task(
            self._verify_slot(state, config, slot),
            f"c4_verify_{state.ieee_address}_{slot_id}",
        )

    async def _verify_slot(
        self, state: DeviceState, config: DeviceConfig, slot: SlotConfig
    ) -> str:
        """
        Read a slot back after a push and reconcile desired vs observed.

        Waits for the firmware to settle, reads the slot, compares. On a
        mismatch it re-pushes the slot once (bounded by VERIFY_MAX_RETRIES)
        and reads again. A re-push that lands is logged at INFO (issue
        #292), so the log shows the mismatch was fixed; a mismatch that
        survives the retry is logged as an ERROR (the loud, visible failure
        issue #145 wants). A read timeout stops the pass without retrying
        forever. Returns one of the VERIFY_* outcomes.
        """
        slot_id = slot.slot_id
        key = (state.ieee_address, slot_id)
        settle = VERIFY_SETTLE_MS / 1000
        attempt = 0
        try:
            while True:
                await asyncio.sleep(settle)
                result = await self._verify_once(state, slot)
                if result is None:
                    # Read timed out or the device was removed mid-flight;
                    # already logged. Do not retry forever.
                    return VERIFY_UNREAD
                if result:
                    # Observed matches desired; recorded verified in _verify_once.
                    if not attempt:
                        return VERIFY_OK
                    LOGGER.info(
                        "Re-push of %s slot %d landed, verified on read-back",
                        state.friendly_name,
                        slot_id,
                    )
                    return VERIFY_REPUSHED
                if attempt >= VERIFY_MAX_RETRIES:
                    LOGGER.error(
                        "Verify failed for %s slot %d after %d retry attempt(s); "
                        "slot left out of sync",
                        state.friendly_name,
                        slot_id,
                        attempt,
                    )
                    return VERIFY_FAILED
                attempt += 1
                # Re-push the slot, then read again after a longer settle. The
                # re-push does not schedule its own verify (this loop owns it).
                # The re-lookup inside _push_single_slot is intentional: it is
                # the shared push path and needs its own slot resolution.
                await self._push_single_slot(state, config, slot_id)
                settle = VERIFY_RETRY_SETTLE_MS / 1000
        except HomeAssistantError as err:
            # A re-push could not be published (MQTT away, issue #246).
            LOGGER.warning(
                "Verify pass for %s slot %d stopped, MQTT publish failed: %s",
                state.friendly_name,
                slot_id,
                err,
            )
        except Exception:  # noqa: BLE001
            LOGGER.exception(
                "Verify pass errored for %s slot %d", state.friendly_name, slot_id
            )
        finally:
            # Clear the in-flight guard after the whole lifecycle (settle, every
            # retry, and any exit path: success, mismatch, timeout, abort, or
            # error). This is what guarantees at most one in-flight verify per
            # (ieee, slot), so _pending_verifies[key] can never be overwritten.
            self._verifying.discard(key)
        return VERIFY_UNREAD

    def led_wire(self, ieee: str, slot_id: int) -> int:
        """Return the wire that drives a slot's LED on this device."""
        state = self._devices.get(ieee)
        return led_wire(self._effective_type(state) if state else None, slot_id)

    def cached_slot(
        self, ieee: str, slot_id: int
    ) -> tuple[dict[str, str], dict[str, str]]:
        """
        Return a slot's (led, button) fields from the mirror of Z2M's cache.

        The converter numbers LED fields after the LED's wire, so they are
        looked up there; the behaviour is kept under the slot's own number.
        """
        device = self._devices.get(ieee)
        if device is None:
            return {}, {}
        led_slot = self.led_wire(ieee, slot_id) + 1
        btn = dict(device.button_configs.get(slot_id, {}))
        if led_slot != slot_id:
            btn.pop("led_mode", None)
            led_btn = device.button_configs.get(led_slot, {})
            if "led_mode" in led_btn:
                btn["led_mode"] = led_btn["led_mode"]
        return dict(device.led_colors.get(led_slot, {})), btn

    async def _read_slot(
        self, state: DeviceState, slot_id: int
    ) -> tuple[dict[str, str], dict[str, str]] | None:
        """
        Read one slot back from the device: its LED fields and behaviour.

        The converter's c4_verify_slot N reads everything from wire N - 1,
        so the slot is read from its LED's wire (see LED_WIRES). Where the
        button behaviour is stored on another wire (the Bottom slot of a
        dimmer or a switch, see BEHAVIOR_WIRES), the behaviour that read
        returned belongs to the wrong wire, so it is replaced with the one
        read from the right wire, or dropped when that wire did not answer
        (unreadable, never "in sync"). Returns None if a read timed out.
        """
        led_id = self.led_wire(state.ieee_address, slot_id)
        read = await self._read_converter_slot(state, led_id + 1)
        if read is None:
            return None
        wire = behavior_wire(self._effective_type(state), slot_id)
        if wire == led_id:
            return read
        behavior_read = await self._read_converter_slot(state, wire + 1)
        if behavior_read is None:
            return None
        led, btn = read
        btn = {k: v for k, v in btn.items() if k != "behavior"}
        if "behavior" in behavior_read[1]:
            btn["behavior"] = behavior_read[1]["behavior"]
        return led, btn

    async def _read_converter_slot(
        self, state: DeviceState, slot_id: int
    ) -> tuple[dict[str, str], dict[str, str]] | None:
        """
        Read the converter's slot N (wire N - 1) back from the device.

        Publishes a targeted read, awaits the converter's seq-matched
        response (correlated by a future keyed on (ieee, slot)), and
        returns the (led, button) fields that response carried. Returns
        None if the read timed out or the device was removed meanwhile.
        """
        ieee = state.ieee_address
        key = (ieee, slot_id)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        self._pending_verifies[key] = future
        self._verify_reads.pop(key, None)
        try:
            if not await self.async_try_send_mqtt(
                ieee, {"c4_verify_slot": slot_id}, f"verify read of slot {slot_id}"
            ):
                # The read never left HA (typically the MQTT client is
                # disconnected). Treat it like a timeout: the caller counts
                # the slot unread and moves on (issue #246).
                return None
            try:
                await asyncio.wait_for(future, timeout=VERIFY_TIMEOUT_MS / 1000)
            except TimeoutError:
                LOGGER.warning(
                    "Verify read timed out for %s slot %d",
                    state.friendly_name,
                    slot_id,
                )
                return None
        finally:
            # With per-slot coalescing there is at most one in-flight verify,
            # so this pop can never drop a different pass's future. A response
            # that arrives in the narrow window between wait_for raising
            # TimeoutError and this pop is harmless: _resolve_verify only acts
            # on a future that is not done, and nothing awaits the result once
            # the timeout has fired.
            self._pending_verifies.pop(key, None)

        device = self._devices.get(ieee)
        if device is None:
            # The device was removed while we awaited the read. Observed values
            # would all be absent, which a compare would read as "in sync"
            # for a device that is gone. Abort; record nothing.
            LOGGER.debug("device %s removed during verify, aborting", ieee)
            self._verify_reads.pop(key, None)
            return None
        read = self._verify_reads.pop(key, None)
        if read is None:
            # Resolved without a payload (should not happen via MQTT); fall
            # back to the merged device state so the pass still completes.
            read = (
                dict(device.led_colors.get(slot_id, {})),
                dict(device.button_configs.get(slot_id, {})),
            )
        return read

    async def _verify_once(self, state: DeviceState, slot: SlotConfig) -> bool | None:
        """
        Run one read-back cycle for a slot.

        Reads the slot, then compares desired vs observed. Returns True on
        a full match, False on a mismatch, or None if the read timed out.
        Records the per-slot verify result whenever a read completes so the
        entity can surface it.
        """
        ieee = state.ieee_address
        slot_id = slot.slot_id
        read = await self._read_slot(state, slot_id)
        if read is None:
            return None
        observed_led, observed_btn = read
        mismatches = self._compare_slot(
            slot, observed_led, observed_btn, self._tracked_led_color(slot)
        )
        for field_name, expected, actual in mismatches:
            LOGGER.warning(
                "Verify mismatch on %s slot %d: %s expected %s, observed %s",
                state.friendly_name,
                slot_id,
                field_name,
                expected,
                actual,
            )
        self._record_verify_result(
            ieee, slot_id, observed_led, observed_btn, in_sync=not mismatches
        )
        return not mismatches

    @staticmethod
    def _compare_slot(
        slot: SlotConfig,
        observed_led: dict[str, str],
        observed_btn: dict[str, str],
        tracked_color: str | None = None,
    ) -> list[tuple[str, str, str]]:
        """
        Compare a desired slot config against observed device-read values.

        Only fields present in the observed payload are checked; a field the
        firmware could not read is absent and is skipped (unreadable, not a
        mismatch). Colors are compared case-insensitively without a leading
        #. Returns a list of (field, expected, actual) mismatches.
        """
        # "fixed" is the integration's name for the firmware "programmed"
        # LED mode, so map it before comparing against the observed value.
        firmware_mode = "programmed" if slot.led_mode == "fixed" else slot.led_mode
        mismatches: list[tuple[str, str, str]] = []
        on_color, off_color = slot.led_on_color, slot.led_off_color
        if slot.tracks_other_entity:
            # Both slots hold the tracked entity's current color, not the
            # stored colors. Without it, the colors can't be judged.
            if tracked_color is None:
                observed_led = {}
            else:
                on_color = off_color = tracked_color
        if "on" in observed_led and not _color_eq(on_color, observed_led["on"]):
            mismatches.append(("on_color", on_color, observed_led["on"]))
        if "off" in observed_led and not _color_eq(off_color, observed_led["off"]):
            mismatches.append(("off_color", off_color, observed_led["off"]))
        if "led_mode" in observed_btn and observed_btn["led_mode"] != firmware_mode:
            mismatches.append(("led_mode", firmware_mode, observed_btn["led_mode"]))
        if "behavior" in observed_btn and observed_btn["behavior"] != slot.behavior:
            mismatches.append(("behavior", slot.behavior, observed_btn["behavior"]))
        return mismatches

    def _record_verify_result(  # noqa: PLR0913
        self,
        ieee: str,
        slot_id: int,
        observed_led: dict[str, str],
        observed_btn: dict[str, str],
        *,
        in_sync: bool,
        verified_by: str = "write",
        diverged_layer: str | None = None,
    ) -> None:
        """
        Store the outcome of a verify read for one slot (issue #145).

        verified_by is "write" for the read-after-write loop and "audit"
        for the periodic sweep; diverged_layer is the audit's three-way
        verdict (cache / firmware / both) or None when in sync or when the
        pass did not classify.
        """
        now = dt_util.utcnow()
        self._verify_results[(ieee, slot_id)] = {
            "in_sync": in_sync,
            "last_verified": now.isoformat(),
            "last_verified_at": now,
            "verified_by": verified_by,
            "diverged_layer": diverged_layer,
            "observed_on_color": observed_led.get("on"),
            "observed_off_color": observed_led.get("off"),
            "observed_led_mode": observed_btn.get("led_mode"),
            "observed_behavior": observed_btn.get("behavior"),
        }

    def get_verify_result(self, ieee: str, slot_id: int) -> dict[str, Any] | None:
        """Return the last verify outcome for a slot, or None if never run."""
        return self._verify_results.get((ieee, slot_id))

    def _resolve_verify(
        self, ieee: str, slot_id: Any, payload: dict[str, Any] | None = None
    ) -> None:
        """
        Resolve the pending verify future for a slot, if any (issue #145).

        The exact fields the read-back payload carried are stashed first so
        the waiting pass compares against what was actually read, not
        against DeviceState's merge of this read over older cached values.
        """
        if isinstance(slot_id, bool):
            return
        try:
            key = (ieee, int(slot_id))
        except (TypeError, ValueError, OverflowError):
            return
        future = self._pending_verifies.get(key)
        # Only keep a read-back somebody is waiting for, so a publisher
        # cannot grow _verify_reads with arbitrary slot numbers.
        if future is None or future.done():
            return
        if payload is not None:
            self._verify_reads[key] = _extract_slot_fields(payload, key[1])
        future.set_result(None)

    # ── Periodic config audit sweep (issue #199) ─────────────────────
    #
    # Read-after-write verification only covers slots something writes to.
    # A device nothing touches is never audited, so a drift there stays
    # invisible until a button misbehaves. The sweep closes that gap with a
    # rolling schedule: every audit_interval minutes it picks the single
    # stalest device and verifies every one of its stored slots, so the
    # worst-case staleness is bounded (interval x device count) without a
    # mesh-wide burst. Reads go through async_send_mqtt (paced, issue
    # #144) and take the per-device push lock so they cannot interleave
    # with an in-flight config push.

    def start_audit_sweep(self) -> None:
        """Arm the interval timer that drives the audit sweep."""
        self.stop_audit_sweep()
        interval = self.audit_interval
        if interval <= 0:
            LOGGER.info("Config audit sweep disabled (interval 0)")
            return
        self._audit_unsub = async_track_time_interval(
            self._hass, self._audit_tick, timedelta(minutes=interval)
        )
        LOGGER.info(
            "Config audit sweep armed: one device every %d min, mode=%s",
            interval,
            self.audit_mode,
        )

    def stop_audit_sweep(self) -> None:
        """Cancel the audit interval timer, if armed."""
        if self._audit_unsub is not None:
            self._audit_unsub()
            self._audit_unsub = None

    @ha_callback
    def _audit_tick(self, _now: datetime) -> None:
        """Interval callback: audit the stalest device in a background task."""
        if self._audit_running:
            LOGGER.debug("audit tick skipped: previous pass still running")
            return
        self._hass.async_create_task(self.async_audit_next(), "c4_audit_sweep")

    def _device_verified_at(self, ieee: str, config: DeviceConfig) -> datetime | None:
        """
        Effective verification time of a device for sweep ordering.

        The oldest last_verified across the device's stored slots (None if
        any slot has never been verified), floored at the device's last
        audit attempt so a device whose reads keep timing out still yields
        its turn to the others.
        """
        oldest: datetime | None = None
        for slot in config.slots:
            result = self._verify_results.get((ieee, slot.slot_id))
            when = result.get("last_verified_at") if result else None
            if when is None:
                oldest = None
                break
            if oldest is None or when < oldest:
                oldest = when
        attempted = self._audit_attempts.get(ieee)
        if attempted is None:
            return oldest
        if oldest is None:
            return attempted
        return max(oldest, attempted)

    def _audit_candidates(self) -> dict[str, datetime | None]:
        """Discovered devices with stored slots, keyed to their staleness."""
        candidates: dict[str, datetime | None] = {}
        for ieee in self._devices:
            config = self._store.get_device(ieee)
            if config is None or not config.slots:
                continue
            lock = self._push_locks.get(ieee)
            if lock is not None and lock.locked():
                # A config push is in flight; its own verify covers it and
                # auditing now would queue behind it. Pick another device.
                continue
            candidates[ieee] = self._device_verified_at(ieee, config)
        return candidates

    def pick_audit_target(self) -> str | None:
        """Return the IEEE of the device the sweep should audit next."""
        return pick_stalest(self._audit_candidates())

    async def async_audit_next(self) -> dict[str, Any] | None:
        """Audit the stalest device. Returns its summary, or None if idle."""
        if self._audit_running:
            return None
        ieee = self.pick_audit_target()
        if ieee is None:
            LOGGER.debug("audit sweep: no device with stored config to audit")
            return None
        return await self.async_audit_device(ieee)

    async def async_audit_device(
        self, ieee: str, mode: str | None = None
    ) -> dict[str, Any] | None:
        """
        Verify every stored slot of one device against cache and firmware.

        mode overrides the configured audit mode for this pass ("heal" or
        "report"). Returns a summary dict (also kept for the coverage
        sensor), or None if the device or its config is unknown.
        """
        state = self._devices.get(ieee)
        config = self._store.get_device(ieee)
        if state is None or config is None:
            LOGGER.error("Cannot audit unknown device: %s", ieee)
            return None
        mode = mode if mode in AUDIT_MODES else self.audit_mode
        # Only the pass that raised the flag may lower it. A manual
        # audit_config that runs while a sweep pass is in flight must not
        # clear the sweep's flag, or the next tick would overlap it.
        owns_running_flag = not self._audit_running
        self._audit_running = True
        started = dt_util.utcnow()
        self._audit_attempts[ieee] = started
        summary: dict[str, Any] = {
            "ieee_address": ieee,
            "friendly_name": state.friendly_name,
            "mode": mode,
            "started": started.isoformat(),
            "slots_checked": 0,
            "slots_skipped": 0,
            "slots_unread": 0,
            "slots_mismatched": 0,
            "slots_cache_refreshed": 0,
            "slots_healed": 0,
            "slots_unhealed": 0,
            "mismatches": [],
        }
        LOGGER.info(
            "Audit start device=%s ieee=%s slots=%d mode=%s",
            state.friendly_name,
            ieee,
            len(config.slots),
            mode,
        )
        try:
            for slot in list(config.slots):
                if ieee not in self._devices:
                    break
                key = (ieee, slot.slot_id)
                if key in self._verifying:
                    # A write-triggered verify owns this slot right now.
                    summary["slots_skipped"] += 1
                    continue
                self._verifying.add(key)
                try:
                    await self._audit_slot(state, config, slot, mode, summary)
                finally:
                    self._verifying.discard(key)
        except HomeAssistantError as err:
            # A heal could not be published (MQTT away, issue #246). The
            # sweep picks this device up again on a later tick.
            LOGGER.warning(
                "Audit pass for %s stopped, MQTT publish failed: %s",
                state.friendly_name,
                err,
            )
        except Exception:  # noqa: BLE001
            LOGGER.exception("Audit pass errored for %s", state.friendly_name)
        finally:
            if owns_running_flag:
                self._audit_running = False
        summary["finished"] = dt_util.utcnow().isoformat()
        self._audit_summaries[ieee] = summary
        LOGGER.info(
            "Audit done device=%s checked=%d mismatched=%d cache_refreshed=%d "
            "healed=%d unhealed=%d unread=%d skipped=%d",
            state.friendly_name,
            summary["slots_checked"],
            summary["slots_mismatched"],
            summary["slots_cache_refreshed"],
            summary["slots_healed"],
            summary["slots_unhealed"],
            summary["slots_unread"],
            summary["slots_skipped"],
        )
        self.notify_listeners()
        return summary

    async def _audit_slot(
        self,
        state: DeviceState,
        config: DeviceConfig,
        slot: SlotConfig,
        mode: str,
        summary: dict[str, Any],
    ) -> None:
        """
        Audit one slot: snapshot the cache, read firmware, compare, act.

        Order matters. The cache snapshot is taken BEFORE the read because
        the converter publishes the read-back values under the same
        button_N_* / c4_led_N_* keys, which refreshes both Z2M's cache and
        our mirror of it. On a mismatch the full evidence is logged before
        anything is re-pushed, so a heal never destroys the evidence of
        what drifted (the gap the Entry keypad incident left us with).
        """
        ieee = state.ieee_address
        slot_id = slot.slot_id
        if ieee not in self._devices:
            return
        cached_led, cached_btn = self.cached_slot(ieee, slot_id)

        # Hold the push lock across the read so a config push to this
        # device cannot interleave with it (issue #144 serialization). It
        # is released before any heal, which takes the lock itself.
        async with self._device_lock(self._push_locks, ieee):
            read = await self._read_slot(state, slot_id)
        if read is None:
            summary["slots_unread"] += 1
            return
        fw_led, fw_btn = read
        summary["slots_checked"] += 1

        mismatches = compare_three_way(
            slot,
            cached_led,
            cached_btn,
            fw_led,
            fw_btn,
            tracked_color=self._tracked_led_color(slot),
        )
        layer = summarize_layers(mismatches)
        if not mismatches:
            self._record_verify_result(
                ieee, slot_id, fw_led, fw_btn, in_sync=True, verified_by="audit"
            )
            LOGGER.debug("Audit ok device=%s slot=%d", state.friendly_name, slot_id)
            return

        if is_cache_only(mismatches) and self._cache_refreshed_by_read(slot, ieee):
            # Firmware holds the stored values and only Zigbee2MQTT's cache
            # was stale (issue #219). The read above already refreshed that
            # cache and our mirror of it, so there is nothing to heal: no
            # drift warning, no firmware write, not counted as a mismatch.
            summary["slots_cache_refreshed"] += 1
            self._record_verify_result(
                ieee, slot_id, fw_led, fw_btn, in_sync=True, verified_by="audit"
            )
            LOGGER.debug(
                "Audit cache refresh device=%s ieee=%s slot=%d fields=%s; "
                "firmware matches the store, stale cache refreshed by the read",
                state.friendly_name,
                ieee,
                slot_id,
                ",".join(f"{m.field}({m.cache}->{m.firmware})" for m in mismatches),
            )
            return

        # Evidence first: every field, every layer, before any heal.
        summary["slots_mismatched"] += 1
        self._log_audit_mismatch(state, slot_id, mode, mismatches, layer)
        summary["mismatches"].extend(
            {
                "slot_id": slot_id,
                "layer": m.layer,
                "field": m.field,
                "store": m.store,
                "cache": m.cache,
                "firmware": m.firmware,
            }
            for m in mismatches
        )
        self._record_verify_result(
            ieee,
            slot_id,
            fw_led,
            fw_btn,
            in_sync=False,
            verified_by="audit",
            diverged_layer=layer,
        )
        if mode != AUDIT_MODE_HEAL:
            return

        # Heal like the read-after-write loop (re-push, longer settle,
        # read again), but with one extra paced attempt so a single
        # dropped write does not wait a whole audit cycle for its retry.
        healed = False
        for _attempt in range(AUDIT_HEAL_MAX_RETRIES):
            await self._push_single_slot(state, config, slot_id)
            await asyncio.sleep(VERIFY_RETRY_SETTLE_MS / 1000)
            async with self._device_lock(self._push_locks, ieee):
                reread = await self._read_slot(state, slot_id)
            if reread is None:
                break
            fw_led, fw_btn = reread
            remaining = self._compare_slot(
                slot, fw_led, fw_btn, self._tracked_led_color(slot)
            )
            healed = not remaining
            self._record_verify_result(
                ieee,
                slot_id,
                fw_led,
                fw_btn,
                in_sync=healed,
                verified_by="audit",
                diverged_layer=None if healed else layer,
            )
            if healed:
                break
        if healed:
            summary["slots_healed"] += 1
            LOGGER.warning(
                "Audit healed device=%s ieee=%s slot=%d layer=%s",
                state.friendly_name,
                ieee,
                slot_id,
                layer,
            )
        else:
            summary["slots_unhealed"] += 1
            LOGGER.error(
                "Audit heal failed device=%s ieee=%s slot=%d layer=%s after %d "
                "re-push attempt(s); slot left out of sync",
                state.friendly_name,
                ieee,
                slot_id,
                layer,
                AUDIT_HEAL_MAX_RETRIES,
            )

    def _cache_refreshed_by_read(self, slot: SlotConfig, ieee: str) -> bool:
        """
        Tell whether the mirror of Zigbee2MQTT's cache now matches the store.

        The converter publishes a read-back under the same button_N_* /
        c4_led_N_* keys it caches, so a read normally refreshes the cache.
        This checks that it really did for this slot. Where it did not (a
        value read from another wire, see BEHAVIOR_WIRES), the cache is
        still stale and the caller falls back to the loud heal.
        """
        if ieee not in self._devices:
            return False
        cached_led, cached_btn = self.cached_slot(ieee, slot.slot_id)
        return not compare_three_way(
            slot,
            cached_led,
            cached_btn,
            {},
            {},
            tracked_color=self._tracked_led_color(slot),
        )

    @staticmethod
    def _log_audit_mismatch(
        state: DeviceState,
        slot_id: int,
        mode: str,
        mismatches: list[AuditMismatch],
        layer: str | None,
    ) -> None:
        """Log one greppable WARNING line per drifted field, plus a verdict."""
        for m in mismatches:
            LOGGER.warning(
                "Audit mismatch device=%s ieee=%s slot=%d field=%s store=%s "
                "cache=%s firmware=%s layer=%s mode=%s",
                state.friendly_name,
                state.ieee_address,
                slot_id,
                m.field,
                m.store,
                m.cache if m.cache is not None else "absent",
                m.firmware if m.firmware is not None else "absent",
                m.layer,
                mode,
            )
        LOGGER.warning(
            "Audit verdict device=%s ieee=%s slot=%d layer=%s fields=%s mode=%s",
            state.friendly_name,
            state.ieee_address,
            slot_id,
            layer,
            ",".join(m.field for m in mismatches),
            mode,
        )

    def get_audit_status(self) -> dict[str, Any]:
        """
        Coverage snapshot for the diagnostic sensor.

        Counts devices with stored config whose slots have all been
        verified at least once (by either loop) versus never, and reports
        the age of the stalest fully verified device. Verification state
        lives in memory, so after a Home Assistant restart every device
        starts as never verified until the sweep reaches it.
        """
        now = dt_util.utcnow()
        total = 0
        never: list[str] = []
        out_of_sync: list[str] = []
        stalest_name: str | None = None
        stalest_at: datetime | None = None
        for ieee, state in self._devices.items():
            config = self._store.get_device(ieee)
            if config is None or not config.slots:
                continue
            total += 1
            oldest: datetime | None = None
            fully = True
            for slot in config.slots:
                result = self._verify_results.get((ieee, slot.slot_id))
                if result is None:
                    fully = False
                    continue
                if result.get("in_sync") is False:
                    out_of_sync.append(f"{state.friendly_name} slot {slot.slot_id}")
                when = result.get("last_verified_at")
                if when is not None and (oldest is None or when < oldest):
                    oldest = when
            if not fully:
                never.append(state.friendly_name)
                continue
            if oldest is not None and (stalest_at is None or oldest < stalest_at):
                stalest_at = oldest
                stalest_name = state.friendly_name
        last = max(
            self._audit_summaries.values(),
            key=lambda s: s.get("finished") or "",
            default=None,
        )
        return {
            "devices_total": total,
            "devices_verified": total - len(never),
            "devices_never_verified": len(never),
            "never_verified": sorted(never),
            "out_of_sync": sorted(out_of_sync),
            "stalest_device": stalest_name,
            "stalest_last_verified": stalest_at.isoformat() if stalest_at else None,
            "stalest_age_minutes": (
                round((now - stalest_at).total_seconds() / 60) if stalest_at else None
            ),
            "interval_minutes": self.audit_interval,
            "mode": self.audit_mode,
            "last_audit_device": last["friendly_name"] if last else None,
            "last_audit_finished": last.get("finished") if last else None,
            "next_audit_device": (
                self._devices[n].friendly_name
                if (n := self.pick_audit_target()) in self._devices
                else None
            ),
        }

    async def _send_slot_commands(self, state: DeviceState, slot: SlotConfig) -> None:
        """Emit the firmware command sequence for a single slot."""
        wire_id = slot.slot_id - 1
        led_id = self.led_wire(state.ieee_address, slot.slot_id)
        # Set firmware button behavior via c4.dmx.btn. The slot's own wire
        # is always written: the converter reads button_N_behavior back from
        # it, and a dimmer whose bottom half is on wire 04 needs it. Where
        # the presses are governed by another wire (a dimmer's Bottom slot,
        # wire 05 on the APD120, issue #283), that wire is written as well.
        fw_behavior = self._BEHAVIOR_TO_FIRMWARE.get(slot.behavior, 3)
        btn_wire = behavior_wire(self._effective_type(state), slot.slot_id)
        for wire in dict.fromkeys((wire_id, btn_wire)):
            await self.async_send_mqtt(
                state.ieee_address,
                {"c4_cmd": f"c4.dmx.btn {wire:02x} 01 {fw_behavior:02x}"},
            )
        # Select the LED behavior mode via the param 00 / 01 / 02
        # selector trio. Param 00 is the wire whose press triggers
        # the behavior; for push_release this must be the slot's
        # own wire (otherwise the LED ends up reacting to a
        # different button's press, which is what produced the
        # original cross-flash bug). Param 02 is only written for
        # follow_load (the load/connection ID slot).
        param_00, param_01, param_02 = self._LED_MODE_TO_FIRMWARE.get(
            slot.led_mode, (0x00, 0x00, None)
        )
        if slot.led_mode == "push_release":
            param_00 = wire_id
        await self.async_send_mqtt(
            state.ieee_address,
            {"c4_cmd": f"c4.dmx.led {led_id:02x} 00 {param_00:02x}"},
        )
        await self.async_send_mqtt(
            state.ieee_address,
            {"c4_cmd": f"c4.dmx.led {led_id:02x} 01 {param_01:02x}"},
        )
        if param_02 is not None:
            await self.async_send_mqtt(
                state.ieee_address,
                {"c4_cmd": f"c4.dmx.led {led_id:02x} 02 {param_02:02x}"},
            )
        # Mode-03 / mode-04 RGB color slots. Active LED behavior
        # decides their meaning:
        #   - follow_load: load-on color / load-off color
        #   - push_release: press color / release color
        #   - fixed (Programmed): mode 03 / mode 04 alone don't light
        #     the LED; the mode-05 override below is what drives it.
        # Stored colors are validated on input and on load; check again
        # here, where they are spliced into a firmware command.
        on_color = _cmd_color(slot.led_on_color, state, f"slot {slot.slot_id} on")
        off_color = _cmd_color(slot.led_off_color, state, f"slot {slot.slot_id} off")
        # An LED tracking another entity gets that entity's current color
        # instead (see _send_tracked_led_color for why all three). While that
        # state is not known the colors are left alone.
        tracked_color = self._tracked_led_color(slot)
        if tracked_color is not None:
            await self._send_tracked_led_color(
                state.ieee_address, led_id, tracked_color, strict=True
            )
        elif not slot.tracks_other_entity:
            self._tracked_load_colors.pop((state.ieee_address, led_id), None)
            if on_color is not None:
                await self.async_send_mqtt(
                    state.ieee_address,
                    {"c4_cmd": f"c4.dmx.led {led_id:02x} 03 {on_color}"},
                )
            if off_color is not None:
                await self.async_send_mqtt(
                    state.ieee_address,
                    {"c4_cmd": f"c4.dmx.led {led_id:02x} 04 {off_color}"},
                )
        # Programmed-mode display. Without a Composer programming
        # engine driving the firmware's internal "state", neither
        # mode 03 nor mode 04 lights the LED in Programmed mode.
        # Mode 05 is the explicit override that does. The chassis
        # editor's single "Color" picker for fixed mode binds to
        # led_off_color, so the user's picked color lives there.
        if (
            slot.led_mode == "fixed"
            and not slot.tracks_other_entity
            and off_color is not None
        ):
            await self.async_send_mqtt(
                state.ieee_address,
                {"c4_cmd": f"c4.dmx.led {led_id:02x} 05 {off_color}"},
            )
        # Store behavior and LED mode in Z2M state for frontend. The LED mode
        # goes under the LED's own number, where the converter's read-back
        # publishes it too.
        firmware_led_mode = "programmed" if slot.led_mode == "fixed" else slot.led_mode
        await self.async_send_mqtt(
            state.ieee_address,
            {
                f"button_{slot.slot_id}_behavior": slot.behavior,
                f"button_{led_id + 1}_led_mode": firmware_led_mode,
            },
        )

    @staticmethod
    def _find_slot(config: DeviceConfig, slot_id: int) -> SlotConfig | None:
        """Find a slot config by slot ID."""
        for slot in config.slots:
            if slot.slot_id == slot_id:
                return slot
        return None

    def _find_light_entity(self, ieee: str) -> str | None:
        """
        Find the Zigbee2MQTT light entity that drives a device's own load.

        Resolved through the registries: the light of the MQTT device that
        Zigbee2MQTT registers for this IEEE. If that device is not found
        (an older Zigbee2MQTT, discovery disabled) it falls back to a
        friendly-name match, but only among MQTT lights, so a device
        renamed after another integration's light can never point its load
        at that light.
        """
        device = self._devices.get(ieee)
        if device is None:
            return None
        ent_reg = er.async_get(self._hass)
        for z2m_device in self._z2m_mqtt_devices(ieee):
            for entry in er.async_entries_for_device(ent_reg, z2m_device.id):
                if entry.domain == "light" and entry.platform == "mqtt":
                    return entry.entity_id
        for state in self._hass.states.async_all("light"):
            if state.attributes.get("friendly_name", "") != device.friendly_name:
                continue
            entry = ent_reg.async_get(state.entity_id)
            if entry is not None and entry.platform == "mqtt":
                return state.entity_id
        return None

    def _z2m_mqtt_devices(self, ieee: str) -> list[dr.DeviceEntry]:
        """
        Return the MQTT integration's device(s) for a Zigbee2MQTT IEEE.

        An identifier is only unique within a config entry, so the lookup
        can match devices of several entries. Only the ones owned by an
        mqtt config entry count. There is normally exactly one; if there
        are several (more than one mqtt entry), they are ordered by device
        id so the choice is the same on every call and every restart.
        """
        matches = dr.async_get(self._hass).async_get_devices(
            identifiers={("mqtt", f"zigbee2mqtt_{ieee}")}
        )
        owned_by_mqtt = []
        for device in matches:
            entry = self._hass.config_entries.async_get_entry(device.config_entry_id)
            if entry is not None and entry.domain == "mqtt":
                owned_by_mqtt.append(device)
        return sorted(owned_by_mqtt, key=lambda device: device.id)

    def load_entity_id(self, ieee: str) -> str | None:
        """
        Return the entity that drives a device's own load, if there is one.

        A relay-only switch owns its load entity (this integration's
        switch); everything else uses Zigbee2MQTT's light.
        """
        device = self._devices.get(ieee)
        if device is None:
            return None
        if self._effective_type(device) == DEVICE_TYPE_SWITCH:
            switch_id = er.async_get(self._hass).async_get_entity_id(
                "switch", DOMAIN, f"{ieee}_switch"
            )
            if switch_id:
                return switch_id
        return self._find_light_entity(ieee)

    def _resolve_entity_id(self, ieee: str, entity_id: str) -> str | None:
        """Resolve __self_load__ to the actual light entity, or return as-is."""
        if entity_id == "__self_load__":
            return self._find_light_entity(ieee)
        return entity_id

    def _tracked_led_color(self, slot: SlotConfig) -> str | None:
        """
        Return the color an LED tracking another entity should show now.

        None when the slot does not track an entity other than its own
        load, or while that entity's state is not known. An entity that is
        missing or not "on" shows the off color.
        """
        if not slot.tracks_other_entity or slot.led_track_entity_id is None:
            return None
        target = self._hass.states.get(slot.led_track_entity_id)
        if target is not None and target.state in NO_STATE:
            return None
        is_on = target is not None and target.state == "on"
        return valid_hex(slot.led_on_color if is_on else slot.led_off_color)

    async def _send_tracked_led_color(
        self,
        ieee: str,
        wire_id: int,
        color: str,
        modes: tuple[int, ...] = (5, 3, 4),
        *,
        strict: bool = False,
    ) -> None:
        """
        Show a tracked color on an LED, so its own load cannot repaint it.

        The firmware redraws an LED from its load-on (mode 03) and load-off
        (mode 04) colors whenever the device's own load changes, which
        replaces the mode-05 override. Writing the tracked color to all
        three keeps the LED on the tracked entity's color either way. The
        visible override goes first so the change shows without waiting.

        A failed publish raises when strict (a config push, where the
        caller sees the error) and is logged otherwise (LED tracking, which
        nothing awaits). The load colors are only remembered as written
        when every write went out, so a later update retries them.
        """
        sent_all = True
        for mode in modes:
            payload = {"c4_cmd": f"c4.dmx.led {wire_id:02x} {mode:02x} {color}"}
            if strict:
                await self.async_send_mqtt(ieee, payload)
            elif not await self.async_try_send_mqtt(
                ieee, payload, f"tracked LED color for wire {wire_id:02x}"
            ):
                sent_all = False
        if {3, 4}.issubset(modes) and sent_all:
            self._tracked_load_colors[(ieee, wire_id)] = color

    async def _update_tracked_load_colors(
        self, ieee: str, wire_id: int, color: str
    ) -> None:
        """
        Write a tracked LED's load-on/load-off colors only when they change.

        State updates arrive for attribute changes too (every brightness
        step of a transition), and most don't change the color. Skipping
        those keeps a dim ramp from sending a burst of LED writes.
        """
        if self._tracked_load_colors.get((ieee, wire_id)) == color:
            return
        await self._send_tracked_led_color(ieee, wire_id, color, modes=(3, 4))

    async def press_button(
        self,
        ieee: str,
        slot_id: int,
        event_type: str = "pressed",
        context: Context | None = None,
    ) -> None:
        """
        Handle a button press: firmware load control or software action.

        context is passed to every service call the press makes. For a
        press_button service call it is the caller's context, so Home
        Assistant applies that user's permissions to the bound action; for
        a physical press it is the integration context of that press.
        """
        config = self._store.get_device(ieee)
        slot = self._find_slot(config, slot_id) if config else None
        behavior = slot.behavior if slot else "keypad"

        if behavior in ("load_on", "load_off", "toggle_load"):
            light_entity = self._find_light_entity(ieee)
            if light_entity:
                svc = {
                    "load_on": "turn_on",
                    "load_off": "turn_off",
                    "toggle_load": "toggle",
                }[behavior]
                await self._hass.services.async_call(
                    "light", svc, {"entity_id": light_entity}, context=context
                )
            else:
                # No HA light entity matches this device's friendly
                # name. That's the normal case when the keypad controls
                # its own local load directly in firmware: the physical
                # button never went through HA, so no light entity got
                # auto-discovered with a matching name. Fake a press by
                # publishing the on/off command straight to the
                # device's Z2M set topic (addressed by IEEE); Z2M
                # sends the standard Zigbee
                # on/off cluster command and the keypad firmware
                # toggles the local load just as it would for a
                # physical button press.
                state_value = {
                    "load_on": "ON",
                    "load_off": "OFF",
                    "toggle_load": "TOGGLE",
                }[behavior]
                await self.async_send_mqtt(ieee, {"state": state_value})
        else:
            trigger = {
                "pressed": "tap",
                "single_tap": "tap",
                "double_tap": "double_tap",
                "triple_tap": "triple_tap",
                "hold": "hold",
            }.get(event_type, "tap")
            await self.execute_slot_action(ieee, slot_id, trigger, context=context)

    async def execute_slot_action(
        self,
        ieee: str,
        slot_id: int,
        trigger: str = "tap",
        context: Context | None = None,
    ) -> None:
        """
        Execute the HA-native action dict for a slot.

        Action format: { action: "domain.service", target: { entity_id: "..." } }
        where `action` is a standard HA service name (e.g. "light.toggle").
        """
        config = self._store.get_device(ieee)
        if not config:
            return
        slot = self._find_slot(config, slot_id)
        if not slot:
            return

        action_map = {
            "tap": slot.tap_action,
            "double_tap": slot.double_tap_action,
            "hold": slot.hold_action,
        }
        action = action_map.get(trigger)
        if not action:
            return
        if not isinstance(action, dict):
            LOGGER.error("Invalid %s action for slot %s: %r", trigger, slot_id, action)
            return

        service = action.get("action", "")
        if not isinstance(service, str) or "." not in service:
            LOGGER.error("Invalid action service: %r", service)
            return
        target = action.get("target") or {}
        data = action.get("data") or {}
        if not isinstance(target, dict) or not isinstance(data, dict):
            LOGGER.error(
                "Invalid target or data in %s action for slot %s", trigger, slot_id
            )
            return

        domain, svc_name = service.split(".", 1)
        entity_id = self._resolve_entity_id(ieee, target.get("entity_id", ""))

        load_color_writes: list[tuple[int, str]] = []
        if slot.led_track_entity_id:
            load_color_writes = await self.async_optimistic_led(
                ieee, slot_id, service, entity_id or None
            )

        service_data = dict(data)
        if entity_id:
            service_data["entity_id"] = entity_id
        await self._hass.services.async_call(
            domain, svc_name, service_data, context=context
        )

        # The visible overrides went out before the action; the load-color
        # writes that keep them in place can wait until after it.
        for wire_id, color in load_color_writes:
            await self._update_tracked_load_colors(ieee, wire_id, color)

    async def async_optimistic_led(
        self,
        ieee: str,
        slot_id: int,
        service: str | None = None,
        target: str | None = None,
    ) -> list[tuple[int, str]]:
        """
        Show the tracked entity's expected new state on the LEDs right away.

        The expected state comes from the action: turn_on means on,
        turn_off means off, anything else (a toggle) means the opposite of
        now. That guess is only made when the action targets the tracked
        entity itself (target, already resolved); any other action, such
        as a scene or script, may not change it, so the LEDs show its
        current state instead. Every LED on the device that tracks the
        same entity is updated, not only the pressed button's, so a
        Top/Bottom pair switches together instead of one waiting for the
        entity's state report.
        Only the visible override (mode 05) is sent here, with a cooldown so
        the tracking callback does not repeat it while the action is in
        flight. Returns the (wire_id, color) pairs whose load-on/load-off
        colors still need writing, for LEDs tracking another entity.
        """
        config = self._store.get_device(ieee)
        if not config:
            return []
        pressed = self._find_slot(config, slot_id)
        if pressed is None or not pressed.led_track_entity_id:
            return []
        track_entity = self._resolve_entity_id(ieee, pressed.led_track_entity_id)
        if not track_entity:
            return []
        target_state = self._hass.states.get(track_entity)
        currently_on = target_state is not None and target_state.state == "on"
        if target != track_entity:
            will_be_on = currently_on
        elif service and service.endswith(".turn_on"):
            will_be_on = True
        elif service and service.endswith(".turn_off"):
            will_be_on = False
        else:
            will_be_on = not currently_on

        load_color_writes: list[tuple[int, str]] = []
        cooldown_until = time.monotonic() + 2.0
        for slot in config.slots:
            if not slot.led_track_entity_id or (
                self._resolve_entity_id(ieee, slot.led_track_entity_id) != track_entity
            ):
                continue
            color = valid_hex(slot.led_on_color if will_be_on else slot.led_off_color)
            if color is None:
                continue
            wire_id = self.led_wire(ieee, slot.slot_id)
            await self.async_try_send_mqtt(
                ieee,
                {"c4_cmd": f"c4.dmx.led {wire_id:02x} 05 {color}"},
                f"optimistic LED for slot {slot.slot_id}",
            )
            self._led_cooldowns[(ieee, slot.slot_id)] = cooldown_until
            if slot.tracks_other_entity:
                load_color_writes.append((wire_id, color))
        return load_color_writes

    def setup_light_tracking(self) -> None:
        """
        Set up state listeners for all control_light buttons.

        Call after config changes or on startup. Tears down existing
        listeners and rebuilds from current stored config.
        """
        # Tear down existing listeners
        for unsub in self._light_track_unsubs:
            unsub()
        self._light_track_unsubs.clear()

        # Build a map: resolved_entity_id -> [(ieee, slot, on_color, off_color)]
        tracking: dict[str, list[tuple[str, SlotConfig, str, str]]] = {}
        for ieee in self._devices:
            config = self._store.get_device(ieee)
            if not config:
                continue
            for slot in config.slots:
                if slot.led_track_entity_id:
                    resolved = self._resolve_entity_id(ieee, slot.led_track_entity_id)
                    on_color = valid_hex(slot.led_on_color)
                    off_color = valid_hex(slot.led_off_color)
                    if resolved and on_color and off_color:
                        tracking.setdefault(resolved, []).append(
                            (ieee, slot, on_color, off_color)
                        )

        self._led_tracking = tracking
        if not tracking:
            LOGGER.debug("Light tracking: no tracked entities found")
            return

        async def _on_state_changed(event: Any) -> None:
            entity_id = event.data.get("entity_id")
            if entity_id not in tracking:
                return
            LOGGER.debug("LED tracking: state change detected for %s", entity_id)
            new_state = event.data.get("new_state")
            if new_state is None or new_state.state in NO_STATE:
                return
            is_on = new_state.state == "on"
            now = time.monotonic()
            load_color_writes: list[tuple[str, int, str]] = []
            for ieee, slot, on_color, off_color in tracking[entity_id]:
                # Skip if an optimistic LED update was sent recently
                cooldown = self._led_cooldowns.get((ieee, slot.slot_id), 0)
                if now < cooldown:
                    continue
                color = on_color if is_on else off_color
                # HA runs this listener as a task nobody awaits, so a
                # publish error here would only surface as "Task exception
                # was never retrieved" (issue #246). _send_tracked_led logs
                # it instead; the reconnect resync repairs the LED later.
                await self._send_tracked_led(ieee, slot.slot_id, color)
                if slot.tracks_other_entity:
                    load_color_writes.append(
                        (ieee, self.led_wire(ieee, slot.slot_id), color)
                    )
            # Every visible override first, then the load-on/load-off colors
            # that keep them in place, so no LED waits behind another's.
            for ieee, wire_id, color in load_color_writes:
                await self._update_tracked_load_colors(ieee, wire_id, color)

        unsub = self._hass.bus.async_listen(EVENT_STATE_CHANGED, _on_state_changed)
        self._light_track_unsubs.append(unsub)
        LOGGER.debug(
            "Light tracking: set up for %d target entities: %s",
            len(tracking),
            list(tracking.keys()),
        )

    async def _send_tracked_led(self, ieee: str, slot_id: int, color: str) -> bool:
        """
        Force a tracked slot's LED to a color; log instead of raise on failure.

        Mode 05 = immediate override: the LED shows this color now,
        bypassing the firmware's on/off state logic.
        """
        wire_id = self.led_wire(ieee, slot_id)
        clean = valid_hex(color)
        if clean is None:
            LOGGER.error("Not sending invalid LED color %r for slot %s", color, slot_id)
            return False
        return await self.async_try_send_mqtt(
            ieee,
            {"c4_cmd": f"c4.dmx.led {wire_id:02x} 05 {clean}"},
            f"LED tracking update for slot {slot_id}",
        )

    @ha_callback
    def _on_mqtt_connection_change(self, connected: bool) -> None:  # noqa: FBT001
        """
        React to HA's MQTT connection status (issue #246).

        Sends attempted while the client was away have failed and been
        logged. Once the connection is back, re-send every tracked LED
        so a lost update does not leave a keypad showing a stale color.
        """
        was_connected = self._mqtt_connected
        self._mqtt_connected = connected
        if not connected:
            LOGGER.warning(
                "MQTT disconnected; LED tracking updates will be dropped until "
                "it reconnects"
            )
            return
        if was_connected is True:
            return
        LOGGER.info("MQTT connected; re-syncing tracked LEDs")
        if self._led_resync_task is not None and not self._led_resync_task.done():
            return
        self._led_resync_task = self._hass.async_create_task(
            self.async_resync_tracked_leds(), "c4_led_resync"
        )

    async def async_resync_tracked_leds(self) -> int:
        """
        Re-send the LED color of every slot that tracks another entity.

        Uses the tracked entities' current HA state, so the result is the
        same as if every state change had been delivered. Returns the
        number of LED commands sent.
        """
        sent = 0
        for entity_id, slots in self._led_tracking.items():
            target = self._hass.states.get(entity_id)
            if target is None or target.state in NO_STATE:
                continue
            is_on = target.state == "on"
            for ieee, slot, on_color, off_color in slots:
                if ieee not in self._devices:
                    continue
                color = on_color if is_on else off_color
                if await self._send_tracked_led(ieee, slot.slot_id, color):
                    sent += 1
                if slot.tracks_other_entity:
                    await self._update_tracked_load_colors(
                        ieee, self.led_wire(ieee, slot.slot_id), color
                    )
        LOGGER.debug("LED tracking resync: %d LED update(s) sent", sent)
        return sent

    def _update_device_registry_name(self, ieee: str, new_name: str) -> None:
        """Update the HA device registry when a device is renamed in Z2M."""
        registry = dr.async_get(self._hass)
        device_entry = registry.async_get_device_by_identifier(
            (DOMAIN, ieee), self._entry.entry_id
        )
        if device_entry and device_entry.name != new_name:
            registry.async_update_device(device_entry.id, name=new_name)

    def _maybe_auto_detect(self, device: DeviceState) -> None:
        """Send c4_detect if this device hasn't been detected yet."""
        if device.device_type is None and device.ieee_address not in self._detect_sent:
            self._detect_sent.add(device.ieee_address)
            self._hass.async_create_task(
                self._async_delayed_detect(device.ieee_address),
                f"c4_detect_{device.ieee_address}",
            )

    async def _async_delayed_detect(self, ieee_address: str) -> None:
        """Send c4_detect after a short delay to let Z2M finish device setup."""
        await asyncio.sleep(3)
        LOGGER.info("Auto-detecting device type for %s", ieee_address)
        if not await self.async_try_send_mqtt(
            ieee_address, {"c4_detect": True}, "device type detection"
        ):
            # Let the next state payload from this device try again.
            self._detect_sent.discard(ieee_address)

    def is_relay(self, ieee_address: str) -> bool:
        """Return whether a device can only switch its load, not dim it."""
        device = self._devices.get(ieee_address)
        if device is None:
            return False
        if device.raw.get("c4_model") in RELAY_MODELS:
            return True
        return self._effective_type(device) == DEVICE_TYPE_SWITCH

    def has_load(self, ieee_address: str) -> bool:
        """Return whether a device's type drives a load (so it can meter one)."""
        device = self._devices.get(ieee_address)
        if device is None:
            return False
        return self._effective_type(device) in (
            *LOAD_BEARING_TYPES,
            DEVICE_TYPE_OUTLET,
        )

    def confirmed_type(self, ieee_address: str) -> str | None:
        """
        Return a device's type when it does not rest on live MQTT alone.

        That is the stored type (detected and saved, or an override the
        user set), or a type fixed by the device model (the outlet, or a
        relay-only switch).
        Returns None for a device whose only type is a live MQTT report.
        """
        config = self._store.get_device(ieee_address)
        if config and config.effective_type:
            return config.effective_type
        device = self._devices.get(ieee_address)
        if device is None:
            return None
        if device.device_type == DEVICE_TYPE_OUTLET:
            return DEVICE_TYPE_OUTLET
        if device.device_type == DEVICE_TYPE_SWITCH and device.model_id in RELAY_MODELS:
            return DEVICE_TYPE_SWITCH
        return None

    def has_dimming_table(self, ieee_address: str) -> bool:
        """
        Return whether a device drives a dimmable load with a dimming table.

        Keypads and the outlet have no dimmable load, and a relay only
        switches its load, so the table means nothing on any of them.
        """
        device = self._devices.get(ieee_address)
        if device is None:
            return False
        load_bearing = self._effective_type(device) in LOAD_BEARING_TYPES
        return load_bearing and not self.is_relay(ieee_address)

    def effective_type(self, ieee_address: str) -> str | None:
        """Return a device's stored type override, else its detected type."""
        device = self._devices.get(ieee_address)
        return self._effective_type(device) if device else None

    def _effective_type(self, device: DeviceState) -> str | None:
        """Return a device's stored type override, else its detected type."""
        config = self._store.get_device(device.ieee_address)
        return (config.effective_type if config else None) or device.device_type

    def _maybe_read_dimming(self, device: DeviceState) -> None:
        """
        Queue one dimming table read for a load device with no known values.

        Z2M keeps the values in its state cache and republishes them, so this
        only sends Zigbee traffic the first time a device is seen.
        """
        ieee = device.ieee_address
        if (
            not self.has_dimming_table(ieee)
            or ieee in self._dimming_requested
            or any(key.startswith("c4_tv_") for key in device.raw)
        ):
            return
        self._dimming_requested.add(ieee)
        self._dimming_queue.append(ieee)
        if self._dimming_task is None or self._dimming_task.done():
            self._dimming_task = self._hass.async_create_background_task(
                self._async_read_dimming_queue(), "c4_read_dimming"
            )

    async def _async_read_dimming_queue(self) -> None:
        """Read queued dimming tables one device at a time, to spare the mesh."""
        while self._dimming_queue:
            ieee = self._dimming_queue.popleft()
            if not await self.async_try_send_mqtt(
                ieee, {"c4_read_dimming": True}, "dimming table read"
            ):
                # Let the next state payload from this device queue it again.
                self._dimming_requested.discard(ieee)
            await asyncio.sleep(DIMMING_READ_INTERVAL)

    def has_ambient_sensor(self, ieee_address: str) -> bool:
        """
        Return whether a device has an ambient light sensor.

        Every dimmer, keypad and relay checked has one; the outlet does not
        (it answers c4.dmx.amb with n01).
        """
        device = self._devices.get(ieee_address)
        if device is None:
            return False
        return self._effective_type(device) != DEVICE_TYPE_OUTLET

    def ambient_push_enabled(self, ieee_address: str) -> bool:
        """Return whether ambient light push is turned on for a device."""
        config = self._store.get_device(ieee_address)
        return bool(config and config.ambient_push)

    def ambient_push_cooldown(self, ieee_address: str) -> int:
        """Return a device's ambient push cooldown in seconds."""
        config = self._store.get_device(ieee_address)
        if config and config.ambient_push_cooldown is not None:
            return config.ambient_push_cooldown
        return AMBIENT_PUSH_COOLDOWN_DEFAULT

    def _ambient_config(self, state: DeviceState) -> DeviceConfig:
        """
        Return the device's stored config, or a new one for an ambient setting.

        A new config holds just the ambient settings and the live type, the
        way async_configure_device seeds it.
        """
        return self._store.get_device(state.ieee_address) or DeviceConfig(
            ieee_address=state.ieee_address,
            friendly_name=state.friendly_name,
            device_type=state.device_type or "",
        )

    async def _send_ambient_cooldown(self, ieee_address: str, seconds: int) -> None:
        """Write the push cooldown (param 04, milliseconds)."""
        await self.async_send_mqtt(
            ieee_address, {"c4_cmd": f"c4.dmx.amb 04 {seconds * 1000:08x}"}
        )

    def _maybe_read_ambient(self, device: DeviceState) -> None:
        """
        Queue one ambient light read for a device, once per start.

        A value republished from Zigbee2MQTT's cache can be hours old, even
        with push on: a device that was factory reset no longer pushes.
        """
        ieee = device.ieee_address
        if not self.has_ambient_sensor(ieee) or ieee in self._ambient_requested:
            return
        self._ambient_requested.add(ieee)
        self._ambient_queue.append(ieee)
        if self._ambient_task is None or self._ambient_task.done():
            self._ambient_task = self._hass.async_create_background_task(
                self._async_read_ambient_queue(), "c4_read_ambient"
            )

    async def _async_read_ambient_queue(self) -> None:
        """Read queued ambient light levels one device at a time."""
        while self._ambient_queue:
            ieee = self._ambient_queue.popleft()
            if not await self.async_try_send_mqtt(
                ieee, {"c4_query": "c4.dmx.amb 00"}, "ambient light read"
            ):
                # Let the next state payload from this device queue it again.
                self._ambient_requested.discard(ieee)
            await asyncio.sleep(AMBIENT_READ_INTERVAL)

    async def async_set_ambient_push(self, ieee_address: str, *, enabled: bool) -> None:
        """
        Turn a device's ambient light push on or off, and remember the choice.

        On writes the push cooldown (param 04) first, so the first pushes
        already use it, then mode 02 (param 01), which pushes on change.
        Off writes mode 00 back, saves, then reads the level once, since
        nothing updates it after that until the next read. The read is
        best-effort: the setting is already on the device.
        """
        state = self._devices.get(ieee_address)
        if state is None:
            msg = f"Unknown or undiscovered Control4 device: {ieee_address!r}"
            raise HomeAssistantError(msg)
        if enabled:
            await self._send_ambient_cooldown(
                ieee_address, self.ambient_push_cooldown(ieee_address)
            )
            await self.async_send_mqtt(ieee_address, {"c4_cmd": "c4.dmx.amb 01 02"})
        else:
            await self.async_send_mqtt(ieee_address, {"c4_cmd": "c4.dmx.amb 01 00"})

        config = self._ambient_config(state)
        config.ambient_push = enabled
        await self._store.async_save_device(config)
        self.notify_listeners()
        if not enabled:
            await self.async_try_send_mqtt(
                ieee_address, {"c4_query": "c4.dmx.amb 00"}, "ambient light read"
            )

    async def async_set_ambient_push_cooldown(
        self, ieee_address: str, seconds: int
    ) -> None:
        """
        Set a device's ambient push cooldown, and remember it.

        With push on, the new value is written right away; with push off it
        is only saved, and written the next time push is turned on.
        """
        state = self._devices.get(ieee_address)
        if state is None:
            msg = f"Unknown or undiscovered Control4 device: {ieee_address!r}"
            raise HomeAssistantError(msg)
        if valid_cooldown(seconds) is None:
            msg = f"Ambient push cooldown out of range: {seconds!r}"
            raise HomeAssistantError(msg)
        if self.ambient_push_enabled(ieee_address):
            await self._send_ambient_cooldown(ieee_address, seconds)
        config = self._ambient_config(state)
        config.ambient_push_cooldown = seconds
        await self._store.async_save_device(config)
        self.notify_listeners()

    async def async_set_dimming(
        self, ieee_address: str, param: str, value: int
    ) -> None:
        """
        Write one dimming table parameter; the converter publishes the read-back.

        Raises ServiceValidationError for a device without a dimming table,
        such as one typed as a dimmer before it identified as a relay.
        """
        if not self.has_dimming_table(ieee_address):
            state = self._devices.get(ieee_address)
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="no_dimming_table",
                translation_placeholders={
                    "device": state.friendly_name if state else ieee_address
                },
            )
        await self.async_send_mqtt(
            ieee_address, {"c4_cmd": f"c4.dm.tv 00 {param} {value:08x}"}
        )

    async def _press_button_task(
        self,
        ieee: str,
        slot_id: int,
        event_type: str,
        context: Context | None = None,
    ) -> None:
        """Run press_button from a fire-and-forget task; log any failure."""
        try:
            await self.press_button(ieee, slot_id, event_type, context=context)
        except HomeAssistantError as err:
            state = self._devices.get(ieee)
            LOGGER.warning(
                "Button action for %s slot %s (%s) failed: %s",
                state.friendly_name if state else ieee,
                slot_id,
                event_type,
                err,
            )
        except Exception:  # noqa: BLE001
            # Nothing awaits this task, so an unexpected error (a bad stored
            # action, a service that raises something other than a
            # HomeAssistantError) would otherwise surface only as "Task
            # exception was never retrieved".
            state = self._devices.get(ieee)
            LOGGER.exception(
                "Button action for %s slot %s (%s) errored",
                state.friendly_name if state else ieee,
                slot_id,
                event_type,
            )

    async def async_try_send_mqtt(
        self, ieee_address: str, payload: dict[str, Any], what: str
    ) -> bool:
        """
        Send like async_send_mqtt, but log a failed publish instead of raising.

        For fire-and-forget paths (LED tracking, detection, background
        reads) where nothing awaits the result, so an exception would only
        show up as an unretrieved task exception (issue #246). Returns
        whether the publish succeeded.
        """
        try:
            await self.async_send_mqtt(ieee_address, payload)
        except HomeAssistantError as err:
            state = self._devices.get(ieee_address)
            LOGGER.warning(
                "%s for %s not sent, MQTT publish failed: %s",
                what[:1].upper() + what[1:],
                state.friendly_name if state else ieee_address,
                err,
            )
            return False
        return True

    async def async_send_mqtt(self, ieee_address: str, payload: dict[str, Any]) -> None:
        """
        Send an MQTT set command to a device, paced and serialized per device.

        Sends to the same device are serialized and spaced at least
        MIN_SEND_INTERVAL apart, so a burst of config commands does not
        overrun the Zigbee mesh and get silently dropped (issue #144).
        Ordering is FIFO per device, which keeps c4_cmd commands and the
        button_N_* state writes that describe them in the order they were
        issued. Sends to different devices use different locks but share
        one mesh-wide pacing: any two sends start at least
        MESH_SEND_INTERVAL apart, so bursts to several devices at once do
        not flood the mesh either (issue #292). A publish that raises
        propagates to the caller unchanged.

        The topic addresses the device by IEEE (<base>/<ieee>/set), which
        Zigbee2MQTT accepts alongside the friendly name. Friendly names
        come from the device list on the broker, so a forged list that
        swaps two names would otherwise redirect commands to the wrong
        device. The IEEE is the key this integration tracks the device by.
        """
        state = self._devices.get(ieee_address)
        if state is None:
            msg = f"Unknown or undiscovered Control4 device: {ieee_address!r}"
            raise HomeAssistantError(msg)
        topic = f"{self.mqtt_topic}/{ieee_address}/set"
        async with self._device_lock(self._send_locks, ieee_address):
            # Reserve the next free time on the mesh, no earlier than this
            # device's own deadline, then sleep until it. Reserving before
            # sleeping is what spaces concurrent senders apart.
            now = time.monotonic()
            send_at = max(
                now, self._next_send_at.get(ieee_address, 0.0), self._next_mesh_send_at
            )
            self._next_mesh_send_at = send_at + MESH_SEND_INTERVAL
            if send_at > now:
                await asyncio.sleep(send_at - now)
            if "c4_cmd" in payload:
                LOGGER.info("MQTT -> %r: %r", state.friendly_name, payload["c4_cmd"])
            try:
                await mqtt.async_publish(self._hass, topic, json.dumps(payload), qos=1)
            finally:
                # Schedule the next allowed send even if this one raised, so
                # a transient publish error does not let a later retry burst.
                self._next_send_at[ieee_address] = time.monotonic() + MIN_SEND_INTERVAL

    def get_default_slots(self, device_type: str) -> list[SlotConfig]:
        """Generate default slot configuration for a device type."""
        if device_type in (DEVICE_TYPE_DIMMER, DEVICE_TYPE_SWITCH):
            # Two-button rocker: top turns the load on, bottom turns it
            # off. The relay-only switch shares the layout but reports its
            # bottom half on a different wire (DEVICE_TYPE_SLOTS).
            top, bottom = DEVICE_TYPE_SLOTS[device_type]
            return [
                SlotConfig(
                    slot_id=top,
                    size=1,
                    name="Top",
                    behavior="load_on",
                    led_mode="follow_load",
                    led_on_color="ffffff",
                    led_off_color="000000",
                ),
                SlotConfig(
                    slot_id=bottom,
                    size=1,
                    name="Bottom",
                    behavior="load_off",
                    led_mode="follow_load",
                    led_on_color="000000",
                    led_off_color="0000ff",
                ),
            ]
        return [
            SlotConfig(
                slot_id=i,
                size=1,
                name=f"Button {i}",
                behavior="toggle_load"
                if device_type == DEVICE_TYPE_KEYPADDIM and i == 1
                else "keypad",
                led_mode="follow_load"
                if device_type == DEVICE_TYPE_KEYPADDIM and i == 1
                else "fixed",
            )
            for i in range(1, SLOT_COUNT + 1)
        ]


_CLICK_COUNT_MAP: dict[int, str] = {
    1: "single_tap",
    2: "double_tap",
    3: "triple_tap",
}


def _parse_ramp_action(action: Any) -> tuple[str, str, float] | None:
    """
    Return (service, target light, % per second) if a hold action is a ramp.

    A ramp is light.turn_on, light.turn_off or light.toggle aimed at one
    light, with no data other than brightness_step_pct (the speed, default
    HOLD_RAMP_PCT_PER_SECOND; its sign sets turn_on's direction) and
    transition. Anything else is an ordinary action.
    """
    if not isinstance(action, dict):
        return None
    service = action.get("action")
    target = action.get("target") or {}
    data = action.get("data") or {}
    if not isinstance(target, dict) or not isinstance(data, dict):
        return None
    entity_id = target.get("entity_id")
    if isinstance(entity_id, list) and len(entity_id) == 1:
        entity_id = entity_id[0]
    step = data.get("brightness_step_pct", HOLD_RAMP_PCT_PER_SECOND)
    if (
        service not in ("light.turn_on", "light.turn_off", "light.toggle")
        or not isinstance(entity_id, str)
        or not (entity_id.startswith("light.") or entity_id == "__self_load__")
        or set(data) - {"brightness_step_pct", "transition"}
        or not isinstance(step, (int, float))
        or isinstance(step, bool)
        or not step
    ):
        return None
    return service, entity_id, step


def _click_count_to_event_type(count: int) -> str:
    """
    Map a c4.dmx.cc click count to a declared event type.

    The converter passes the firmware's click counter through unclamped, so
    four or more rapid taps arrive as click_4, click_5, and so on. HA's
    event entity raises on any type outside BUTTON_EVENT_TYPES, aborting
    the whole MQTT message handler (issue #178), so clamp to the declared
    range instead.
    """
    return _CLICK_COUNT_MAP[min(max(count, 1), max(_CLICK_COUNT_MAP))]


_ACTION_FIELDS = ("tap_action", "double_tap_action", "hold_action")


def _cmd_color(value: Any, state: DeviceState, what: str) -> str | None:
    """Return a color fit for a c4_cmd string, or None (logged) if invalid."""
    color = valid_hex(value)
    if color is None:
        LOGGER.error(
            "Not sending invalid %s color %r to %r", what, value, state.friendly_name
        )
    return color


def _strip_action_data(config_dict: dict[str, Any]) -> dict[str, Any]:
    """Return a device config dict with every slot action's data removed."""
    slots = []
    for slot in config_dict.get("slots", []):
        slot_copy = dict(slot)
        for field in _ACTION_FIELDS:
            action = slot_copy.get(field)
            if isinstance(action, dict) and "data" in action:
                slot_copy[field] = {k: v for k, v in action.items() if k != "data"}
        slots.append(slot_copy)
    return {**config_dict, "slots": slots}


def _color_eq(a: str, b: str) -> bool:
    """Compare two hex colors case-insensitively, ignoring a leading #."""
    return a.lstrip("#").lower() == b.lstrip("#").lower()


def _extract_slot_fields(
    payload: dict[str, Any], slot_id: int
) -> tuple[dict[str, str], dict[str, str]]:
    """Pull one slot's LED and button fields out of a Z2M state payload."""
    led: dict[str, str] = {}
    btn: dict[str, str] = {}
    if f"c4_led_{slot_id}_on" in payload:
        led["on"] = _extract_color(payload[f"c4_led_{slot_id}_on"])
    if f"c4_led_{slot_id}_off" in payload:
        led["off"] = _extract_color(payload[f"c4_led_{slot_id}_off"])
    if f"button_{slot_id}_behavior" in payload:
        btn["behavior"] = payload[f"button_{slot_id}_behavior"]
    if f"button_{slot_id}_led_mode" in payload:
        btn["led_mode"] = payload[f"button_{slot_id}_led_mode"]
    return led, btn


def _str_field(data: Any, key: str) -> str:
    """Return data[key] if data is a dict and the value a string, else ""."""
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, str) else ""


def _valid_friendly_name(name: Any) -> bool:
    """
    Return whether a Zigbee2MQTT friendly name is safe to use.

    It becomes part of an MQTT topic and of log lines, so MQTT wildcards
    and control characters are refused.
    """
    if not isinstance(name, str) or not 0 < len(name) <= _FRIENDLY_NAME_MAX:
        return False
    if "+" in name or "#" in name:
        return False
    return all(ord(ch) >= 0x20 and ord(ch) != 0x7F for ch in name)  # noqa: PLR2004


def _is_outlet(device_info: dict) -> bool:
    """Check if a Z2M device info dict is a Control4 outlet relay (ROS)."""
    model = _str_field(device_info.get("definition"), "model")
    # Z2M's model_id is the raw Zigbee modelID, e.g.
    # "c4:control4_light:C4-V-ROSW120".
    model_id = _str_field(device_info, "model_id").rsplit(":", 1)[-1]
    return model in OUTLET_MODELS or model_id in OUTLET_MODELS


def _is_control4_device(device_info: dict) -> bool:
    """Check if a Z2M device info dict is a Control4 wall device."""
    # Every wall switch, keypad and outlet is a mains-powered router. A
    # battery end device is something else, such as the SR260 remote, which
    # upstream Zigbee2MQTT supports with its own definition.
    if (
        device_info.get("type") == "EndDevice"
        or device_info.get("power_source") == "Battery"
    ):
        return False
    definition = device_info.get("definition")
    c4 = C4_MANUFACTURER_NAME.lower()
    # Z2M uses "vendor" in definition, but check both for safety
    for key in ("vendor", "manufacturer"):
        if c4 in _str_field(definition, key).lower():
            return True
    # Top-level "manufacturer" field
    if c4 in _str_field(device_info, "manufacturer").lower():
        return True
    if _str_field(definition, "model") in C4_MODEL_IDS:
        return True
    return _str_field(device_info, "model_id") in C4_MODEL_IDS
