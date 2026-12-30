"""Custom integration for Control4 Dimmers with Home Assistant."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, Platform
from homeassistant.core import CoreState, Event, ServiceCall, SupportsResponse
from homeassistant.exceptions import (
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service

from .const import (
    AUDIT_MODES,
    DEVICE_TYPE_SLOTS,
    DEVICE_TYPES,
    DOMAIN,
    INTEGRATION_VERSION,
    LOGGER,
)
from .frontend import JSModuleRegistration
from .manager import Control4Manager
from .models import DeviceConfig
from .store import Control4Store, sanitize_device_config

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

# No Platform.LIGHT on purpose: dimmable loads reuse Z2M's native light
# entity over MQTT. Relay-only switches (issue #189) get their own switch
# entity here because Z2M's light would show a dead brightness slider.
PLATFORMS: list[Platform] = [
    Platform.EVENT,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]

# The "control this device's own load" sentinel an action target can
# carry. Stored verbatim; the manager resolves it at execution time.
SELF_LOAD_SENTINEL = "__self_load__"

# Firmware-supported button behaviors (manager._BEHAVIOR_TO_FIRMWARE).
_BEHAVIORS = ["keypad", "load_on", "load_off", "toggle_load"]

# LED behavior modes (manager._LED_MODE_TO_FIRMWARE).
_LED_MODES = ["fixed", "follow_load", "push_release"]

_HEX_RE = re.compile(r"[0-9a-fA-F]{6}")

# Every entity this integration creates has a unique_id that starts with the
# device's IEEE address; button event entities end in event_<slot>.
_UNIQUE_ID_RE = re.compile(r"(0x[0-9a-f]{16})_(.+)")
_EVENT_SLOT_RE = re.compile(r"event_([1-6])")


def _hex_color(value: Any) -> str:
    """Validate a 6-digit hex color, accepting and stripping a leading #."""
    if not isinstance(value, str):
        msg = "color must be a string"
        raise vol.Invalid(msg)
    stripped = value.lstrip("#")
    if not _HEX_RE.fullmatch(stripped):
        msg = f"color must be 6-digit hex (e.g. ff0000), got {value!r}"
        raise vol.Invalid(msg)
    return stripped.lower()


# One stored slot action, in the shape execute_slot_action runs: a
# domain.service name plus an optional target and data mapping. Other keys
# (the "metadata" Home Assistant's action selector adds) are kept but
# ignored at execution time.
_ACTION_SCHEMA = vol.Schema(
    {
        vol.Required("action"): cv.service,
        vol.Optional("target"): vol.Any(None, dict),
        vol.Optional("data"): vol.Any(None, dict),
    },
    extra=vol.ALLOW_EXTRA,
)


def _action_field(value: Any) -> Any:
    """Validate an action field: the self-load sentinel or an action dict."""
    if value == SELF_LOAD_SENTINEL:
        return value
    if not isinstance(value, dict):
        msg = "action must be a mapping or the '__self_load__' sentinel"
        raise vol.Invalid(msg)
    if "service" in value:
        # Older Home Assistant scripts spell the key "service". Execution
        # only reads "action", so translate it rather than store an action
        # that would silently never run.
        if "action" in value:
            msg = "action mapping must not include both 'action' and 'service'"
            raise vol.Invalid(msg)
        value = {("action" if k == "service" else k): v for k, v in value.items()}
    return _ACTION_SCHEMA(value)


# Strict per-slot validation, shared by set_device_config and set_slot.
# slot_id range is checked separately against the device's effective type.
_SLOT_SCHEMA = vol.Schema(
    {
        vol.Required("slot_id"): vol.All(vol.Coerce(int), vol.Range(min=1)),
        vol.Optional("size"): vol.All(vol.Coerce(int), vol.Range(min=1, max=6)),
        vol.Optional("name"): cv.string,
        vol.Optional("behavior"): vol.In(_BEHAVIORS),
        vol.Optional("led_mode"): vol.In(_LED_MODES),
        vol.Optional("led_on_color"): _hex_color,
        vol.Optional("led_off_color"): _hex_color,
        vol.Optional("tap_action"): vol.Any(None, _action_field),
        vol.Optional("double_tap_action"): vol.Any(None, _action_field),
        vol.Optional("hold_action"): vol.Any(None, _action_field),
        vol.Optional("led_track_entity_id"): vol.Any(None, cv.string),
    }
)


# Per-slot schema for the Lovelace card's websocket path: the service
# schema plus the two LED modes only the card offers and the legacy
# target_entity_id the card sends back. Keys the backend does not store
# are dropped rather than rejected, so an older card still saves.
_WS_SLOT_SCHEMA = _SLOT_SCHEMA.extend(
    {
        vol.Optional("led_mode"): vol.In(
            [*_LED_MODES, "programmed", "follow_connection"]
        ),
        vol.Optional("target_entity_id"): vol.Any(None, cv.string),
    },
    extra=vol.REMOVE_EXTRA,
)


def _validate_slot(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate one slot dict, raising ServiceValidationError on bad input."""
    try:
        return _SLOT_SCHEMA(raw)
    except vol.Invalid as err:
        raise ServiceValidationError(str(err)) from err


def _entity_device(
    hass: HomeAssistant, entity_id: Any
) -> tuple[str, int | None] | None:
    """
    Resolve one of this integration's entities to (ieee, slot_id or None).

    Goes through the entity registry, so only entities this integration
    created count. Another integration's entity that carries an
    ieee_address attribute (an MQTT discovery sensor, say) never resolves.
    slot_id is set for a button event entity and None otherwise.
    """
    if not isinstance(entity_id, str):
        return None
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None or entry.platform != DOMAIN:
        return None
    match = _UNIQUE_ID_RE.fullmatch(entry.unique_id or "")
    if match is None:
        return None
    ieee, rest = match.groups()
    slot = _EVENT_SLOT_RE.fullmatch(rest)
    return ieee, int(slot.group(1)) if slot else None


def _resolve_ieee(
    hass: HomeAssistant,
    manager: Control4Manager,
    data: dict[str, Any],
) -> str:
    """
    Resolve the IEEE address from a service call's device identifiers.

    Accepts exactly one of entity_id (any entity belonging to the
    device) or ieee_address. Raises ServiceValidationError if neither
    or both are given, or if the device cannot be resolved to a known
    discovered device.
    """
    entity_id = data.get("entity_id")
    ieee = data.get("ieee_address")
    if (entity_id is None) == (ieee is None):
        msg = "Provide exactly one of entity_id or ieee_address"
        raise ServiceValidationError(msg)

    if entity_id is not None:
        resolved = _entity_device(hass, entity_id)
        if resolved is None:
            msg = f"{entity_id} is not a Control4 Zigbee device entity"
            raise ServiceValidationError(msg)
        ieee = resolved[0]

    if manager.devices.get(ieee) is None:
        msg = f"Unknown or undiscovered device: {ieee}"
        raise ServiceValidationError(msg)
    return ieee


def _effective_type(
    manager: Control4Manager,
    ieee: str,
    override: str | None = None,
) -> str | None:
    """Return the device's effective type, honoring an incoming override."""
    if override:
        return override
    config = manager.store.get_device(ieee)
    if config and config.effective_type:
        return config.effective_type
    state = manager.devices.get(ieee)
    return state.device_type if state else None


def _validate_slot_id(slot_id: int, effective_type: str | None, size: int = 1) -> None:
    """Validate slot_id (and the slots it spans) for the device's type."""
    allowed = DEVICE_TYPE_SLOTS.get(effective_type or "")
    if allowed is None:
        msg = (
            f"Cannot validate slot {slot_id}: device type "
            f"{effective_type!r} is unknown. Pass device_type_override."
        )
        raise ServiceValidationError(msg)
    if slot_id not in allowed:
        msg = (
            f"Slot {slot_id} is not valid for a {effective_type} device "
            f"(allowed slots: {allowed})"
        )
        raise ServiceValidationError(msg)
    if slot_id + size - 1 > max(allowed):
        msg = (
            f"Slot {slot_id} with size {size} runs past the last slot of a "
            f"{effective_type} device ({max(allowed)})"
        )
        raise ServiceValidationError(msg)


def _validate_slots(
    raw_slots: list[Any], effective_type: str | None, schema: vol.Schema
) -> list[dict[str, Any]]:
    """Validate a full slot list, raising ServiceValidationError on bad input."""
    slots: list[dict[str, Any]] = []
    for raw in raw_slots:
        if not isinstance(raw, dict):
            msg = "each slot must be a mapping"
            raise ServiceValidationError(msg)
        try:
            validated = schema(raw)
        except vol.Invalid as err:
            raise ServiceValidationError(str(err)) from err
        _validate_slot_id(
            validated["slot_id"], effective_type, validated.get("size", 1)
        )
        slots.append(validated)
    return slots


async def _register_websocket_handlers(hass: HomeAssistant) -> None:
    """Register websocket commands used by the Lovelace card."""
    for handler in (
        _ws_get_version,
        _ws_get_devices,
        _ws_configure_device,
        _ws_send_mqtt,
        _ws_device_by_entity,
        _ws_event_entities,
    ):
        websocket_api.async_register_command(hass, handler)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/version"})
@websocket_api.async_response
async def _ws_get_version(
    _hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    """Return the integration version."""
    connection.send_result(msg["id"], {"version": INTEGRATION_VERSION})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/devices"})
@websocket_api.async_response
async def _ws_get_devices(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    """Return all discovered Control4 devices with state and config."""
    runtime = _get_runtime(hass)
    if runtime is None:
        connection.send_result(msg["id"], [])
        return
    connection.send_result(
        msg["id"],
        runtime["manager"].get_all_devices_info(
            include_action_data=connection.user.is_admin
        ),
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/device_config",
        vol.Required("ieee_address"): cv.string,
        vol.Optional("device_type_override"): vol.Any(None, "", vol.In(DEVICE_TYPES)),
        vol.Optional("slots"): [dict],
        vol.Optional("faceplate_color"): vol.Any(None, "", _hex_color),
        vol.Optional("backlight_color"): vol.Any(_hex_color, None),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _ws_configure_device(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    """Save device configuration from the Lovelace card."""
    runtime = _get_runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_loaded", "Integration not loaded")
        return
    manager: Control4Manager = runtime["manager"]
    ieee = msg["ieee_address"]
    override = msg.get("device_type_override")
    slots = msg.get("slots")
    if slots is not None:
        # Validate the whole list before anything is saved: a slot the
        # store accepted but the push could not handle would otherwise be
        # persisted and break every later push.
        try:
            slots = _validate_slots(
                slots, _effective_type(manager, ieee, override), _WS_SLOT_SCHEMA
            )
        except ServiceValidationError as err:
            connection.send_error(msg["id"], "invalid_format", str(err))
            return
    await manager.async_configure_device(
        ieee_address=ieee,
        device_type_override=override,
        slots=slots,
        faceplate_color=msg.get("faceplate_color"),
        backlight_color=msg.get("backlight_color"),
    )
    info = manager.get_device_info(ieee)
    connection.send_result(msg["id"], info)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/send_mqtt",
        vol.Required("ieee_address"): cv.string,
        vol.Required("payload"): dict,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _ws_send_mqtt(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    """Send an MQTT command to a device from the card."""
    runtime = _get_runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_loaded", "Integration not loaded")
        return
    manager: Control4Manager = runtime["manager"]
    await manager.async_send_mqtt(msg["ieee_address"], msg["payload"])
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/device_by_entity",
        vol.Required("entity_id"): cv.string,
    }
)
@websocket_api.async_response
async def _ws_device_by_entity(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    """Resolve a device from one of our entity IDs."""
    resolved = _entity_device(hass, msg["entity_id"])
    if resolved is None:
        connection.send_error(
            msg["id"], "not_found", "Not a Control4 Zigbee device entity"
        )
        return
    ieee = resolved[0]
    runtime = _get_runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_loaded", "Integration not loaded")
        return
    manager: Control4Manager = runtime["manager"]
    info = manager.get_device_info(ieee, include_action_data=connection.user.is_admin)
    if info is None:
        connection.send_error(msg["id"], "not_found", "Device not discovered")
        return
    connection.send_result(msg["id"], info)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/event_entities",
        vol.Required("ieee_address"): cv.string,
    }
)
@websocket_api.async_response
async def _ws_event_entities(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict,
) -> None:
    """
    Return the event entity IDs per slot for a device.

    The frontend uses these entity IDs with HA's search/related API
    to find linked automations.
    """
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

    ieee = msg["ieee_address"]
    ent_reg = er.async_get(hass)
    prefix = f"{ieee}_event_"

    result: dict[str, str] = {}  # "slot_N" -> entity_id
    domain_data = hass.data.get(DOMAIN, {})
    entry_ids = [
        eid
        for eid, data in domain_data.items()
        if isinstance(data, dict) and "manager" in data
    ]
    for entry_id in entry_ids:
        for entry in er.async_entries_for_config_entry(ent_reg, entry_id):
            if entry.domain == "event" and entry.unique_id.startswith(prefix):
                suffix = entry.unique_id[len(prefix) :]
                if suffix.isdigit():
                    result[f"slot_{suffix}"] = entry.entity_id

    connection.send_result(msg["id"], result)


async def _svc_set_led(hass: HomeAssistant, call: ServiceCall) -> None:
    """Handle control4_dimmers.set_led service call."""
    runtime = _require_runtime(hass)
    entity_id = call.data["entity_id"]
    mode = call.data["mode"]
    # Schema-validated six-digit hex; this is spliced into a c4_cmd below.
    color = _hex_color(call.data["color"])

    resolved = _entity_device(hass, entity_id)
    if resolved is None or resolved[1] is None:
        LOGGER.error("set_led: %s is not a Control4 button entity", entity_id)
        return
    ieee, slot_id = resolved

    manager: Control4Manager = runtime["manager"]

    device = manager.devices.get(ieee)
    if device is None:
        return

    wire_id = manager.led_wire(ieee, slot_id)

    # Update stored config
    config = manager.store.get_device(ieee)
    if config:
        for s in config.slots:
            if s.slot_id == slot_id:
                if mode == "on":
                    s.led_on_color = color
                else:
                    s.led_off_color = color
                break
        await manager.store.async_save()

    # Mode 05 override is the only way to visibly change the LED.
    # Modes 03/04 are silently stored in firmware but hidden by any
    # active mode 05 override (which _push_slot_config always sets).
    await manager.async_send_mqtt(
        ieee, {"c4_cmd": f"c4.dmx.led {wire_id:02x} 05 {color}"}
    )

    manager.notify_listeners()


async def _svc_press_button(hass: HomeAssistant, call: ServiceCall) -> None:
    """
    Handle control4_dimmers.press_button service call.

    For load-control buttons (load_on, load_off, toggle_load), controls
    the dimmer load via the Z2M light entity.  For programmable buttons,
    executes the tap_action.

    The press runs with the caller's context, so Home Assistant checks the
    caller's permissions on whatever the bound action targets. A caller
    with a user must also be allowed to control the button's own entity.
    """
    entity_id = call.data["entity_id"]
    if call.context.user_id:
        user = await hass.auth.async_get_user(call.context.user_id)
        if user is None:
            raise UnknownUser(
                context=call.context,
                entity_id=entity_id,
                permission=POLICY_CONTROL,
            )
        if not user.permissions.check_entity(entity_id, POLICY_CONTROL):
            raise Unauthorized(
                context=call.context,
                entity_id=entity_id,
                permission=POLICY_CONTROL,
            )
    runtime = _require_runtime(hass)
    resolved = _entity_device(hass, entity_id)
    if resolved is None or resolved[1] is None:
        LOGGER.error("press_button: %s is not a Control4 button entity", entity_id)
        return
    ieee, slot_id = resolved
    LOGGER.debug(
        "press_button: entity=%s ieee=%s slot=%s",
        entity_id,
        ieee,
        slot_id,
    )

    event_type = call.data.get("event_type", "pressed")
    manager: Control4Manager = runtime["manager"]
    manager.fire_button_event(ieee, slot_id, event_type, call.context)
    await manager.press_button(ieee, slot_id, event_type, context=call.context)


async def _svc_send_raw_command(hass: HomeAssistant, call: ServiceCall) -> None:
    """
    Handle control4_dimmers.send_raw_command service call.

    Forwards a raw c4_cmd string to the device's MQTT topic so it lands
    on the proprietary text protocol verbatim.  Intended for protocol
    experimentation, not normal use.
    """
    runtime = _require_runtime(hass)
    entity_id = call.data["entity_id"]
    command = call.data["command"]
    resolved = _entity_device(hass, entity_id)
    if resolved is None:
        LOGGER.error("send_raw_command: %s is not a Control4 entity", entity_id)
        return
    ieee = resolved[0]

    manager: Control4Manager = runtime["manager"]
    await manager.async_send_mqtt(ieee, {"c4_cmd": command})


async def _svc_set_slot_led(hass: HomeAssistant, call: ServiceCall) -> None:
    """
    Handle control4_dimmers.set_slot_led service call.

    Updates the LED mode and/or colors for a single slot, then re-
    publishes only that slot's config so the changes land on the device
    without re-flooding the mesh with every other slot's commands
    (issue #144). Fields not provided keep their stored values.
    """
    runtime = _require_runtime(hass)
    entity_id = call.data["entity_id"]
    resolved = _entity_device(hass, entity_id)
    if resolved is None or resolved[1] is None:
        LOGGER.error("set_slot_led: %s is not a Control4 button entity", entity_id)
        return
    ieee, slot_id = resolved

    manager: Control4Manager = runtime["manager"]

    config = manager.store.get_device(ieee)
    if config is None:
        LOGGER.error("set_slot_led: no stored config for device %s", ieee)
        return
    slot = next((s for s in config.slots if s.slot_id == slot_id), None)
    if slot is None:
        LOGGER.error("set_slot_led: no slot %s on device %s", slot_id, ieee)
        return

    if "led_mode" in call.data:
        slot.led_mode = call.data["led_mode"]
    # Schema-validated six-digit hex; re-run the validator so direct
    # callers of this handler get the same guarantee as service calls.
    if "on_color" in call.data:
        slot.led_on_color = _hex_color(call.data["on_color"])
    if "off_color" in call.data:
        slot.led_off_color = _hex_color(call.data["off_color"])

    await manager.store.async_save_device(config)

    device_state = manager.devices.get(ieee)
    if device_state is not None:
        await manager._push_single_slot(device_state, config, slot_id)  # noqa: SLF001
        # Read the slot back and reconcile desired vs observed (issue #145).
        # Non-blocking: this schedules a task and returns immediately.
        manager.schedule_slot_verify(device_state, config, slot_id)
    manager.setup_light_tracking()
    manager.notify_listeners()


async def _svc_set_device_type(hass: HomeAssistant, call: ServiceCall) -> None:
    """Handle control4_dimmers.set_device_type service call."""
    runtime = _require_runtime(hass)
    entity_id = call.data["entity_id"]
    device_type = call.data["device_type"]
    resolved = _entity_device(hass, entity_id)
    if resolved is None:
        LOGGER.error("set_device_type: %s is not a Control4 entity", entity_id)
        return
    ieee = resolved[0]

    manager: Control4Manager = runtime["manager"]
    await manager.async_configure_device(
        ieee_address=ieee,
        device_type_override=device_type,
    )


async def _svc_set_device_config(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, Any] | None:
    """
    Handle control4_dimmers.set_device_config service call.

    Applies a full device configuration in one call: optional
    device_type_override, optional faceplate_color, optional
    backlight_color, and an optional slots list that replaces the
    device's entire slot configuration. Omitted fields are left
    unchanged. Routes through async_configure_device so persistence,
    the firmware push, and entity refresh stay identical to the
    Lovelace card's websocket path.
    Returns the device's resulting stored config.
    """
    runtime = _get_runtime(hass)
    if runtime is None:
        msg = "Integration not loaded"
        raise ServiceValidationError(msg)
    manager: Control4Manager = runtime["manager"]

    ieee = _resolve_ieee(hass, manager, call.data)
    device_type_override = call.data.get("device_type_override")
    raw_slots = call.data.get("slots")

    slots: list[dict[str, Any]] | None = None
    if raw_slots is not None:
        effective = _effective_type(manager, ieee, device_type_override)
        slots = _validate_slots(raw_slots, effective, _SLOT_SCHEMA)

    await manager.async_configure_device(
        ieee_address=ieee,
        device_type_override=device_type_override,
        slots=slots,
        faceplate_color=call.data.get("faceplate_color"),
        backlight_color=call.data.get("backlight_color"),
    )

    config = manager.store.get_device(ieee)
    return config.to_dict() if config else None


async def _svc_set_slot(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, Any] | None:
    """
    Handle control4_dimmers.set_slot service call.

    Sets or replaces a single slot's config without resending every
    slot. Omitted slot fields default from the existing slot if one is
    present, otherwise from SlotConfig's dataclass defaults. The
    resulting full slot list is routed through async_configure_device so
    save, push, and refresh happen exactly as for set_device_config.
    Returns the device's resulting stored config.
    """
    runtime = _get_runtime(hass)
    if runtime is None:
        msg = "Integration not loaded"
        raise ServiceValidationError(msg)
    manager: Control4Manager = runtime["manager"]

    ieee = _resolve_ieee(hass, manager, call.data)

    raw_slot = {
        k: v for k, v in call.data.items() if k not in ("entity_id", "ieee_address")
    }
    validated = _validate_slot(raw_slot)
    slot_id = validated["slot_id"]

    config = manager.store.get_device(ieee)
    existing_slots = config.slots if config else []
    existing = next((s for s in existing_slots if s.slot_id == slot_id), None)
    merged = {**(existing.to_dict() if existing else {}), **validated}
    merged["slot_id"] = slot_id

    _validate_slot_id(slot_id, _effective_type(manager, ieee), merged.get("size", 1))

    new_slots: list[dict[str, Any]] = []
    replaced = False
    for slot in existing_slots:
        if slot.slot_id == slot_id:
            new_slots.append(merged)
            replaced = True
        else:
            new_slots.append(slot.to_dict())
    if not replaced:
        new_slots.append(merged)

    # Full whole-device push is intentional here (unlike set_slot_led's
    # single-slot push). set_slot can change behavior, led_mode, and
    # led_track_entity_id, which interact across slots (load-ID references
    # for follow_load, press-wire wiring for push_release), so every slot
    # may need re-sending; this is not a missed single-slot optimization.
    await manager.async_configure_device(ieee_address=ieee, slots=new_slots)

    config = manager.store.get_device(ieee)
    return config.to_dict() if config else None


async def _svc_push_config(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """
    Handle control4_dimmers.push_config service call.

    Explicitly re-pushes the device's stored config to firmware and
    re-runs light tracking, so pushing is no longer only an implicit
    side effect of other services. Does not mutate the stored config.
    """
    runtime = _get_runtime(hass)
    if runtime is None:
        msg = "Integration not loaded"
        raise ServiceValidationError(msg)
    manager: Control4Manager = runtime["manager"]

    ieee = _resolve_ieee(hass, manager, call.data)
    pushed = await manager.async_push_config(ieee)
    return {"pushed": pushed, "ieee_address": ieee}


async def _svc_audit_config(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """
    Handle control4_dimmers.audit_config service call.

    Runs the periodic sweep's audit pass on one device right now: every
    stored slot is read back and compared three ways (store vs Z2M cache
    vs firmware), with the evidence logged before any heal. An optional
    mode overrides the configured audit mode for this call, so "report"
    reads without re-pushing and preserves the evidence of a drift.
    Returns the pass summary.
    """
    runtime = _get_runtime(hass)
    if runtime is None:
        msg = "Integration not loaded"
        raise ServiceValidationError(msg)
    manager: Control4Manager = runtime["manager"]

    ieee = _resolve_ieee(hass, manager, call.data)
    summary = await manager.async_audit_device(ieee, mode=call.data.get("mode"))
    if summary is None:
        msg = f"No stored config to audit for device {ieee}"
        raise ServiceValidationError(msg)
    return summary


async def _svc_snapshot(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """
    Handle control4_dimmers.snapshot service call.

    Saves the device's current stored config under a name so it can be
    restored later. Raises if the device has no stored config yet.
    Returns the ieee, the name, and the captured config dict.
    """
    runtime = _get_runtime(hass)
    if runtime is None:
        msg = "Integration not loaded"
        raise ServiceValidationError(msg)
    manager: Control4Manager = runtime["manager"]

    ieee = _resolve_ieee(hass, manager, call.data)
    name = call.data["name"]

    config = manager.store.get_device(ieee)
    if config is None:
        msg = f"No stored config to snapshot for device {ieee}"
        raise ServiceValidationError(msg)

    config_dict = config.to_dict()
    await manager.store.async_save_snapshot(ieee, name, config_dict)
    return {"ieee_address": ieee, "name": name, "snapshot": config_dict}


async def _svc_restore(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """
    Handle control4_dimmers.restore service call.

    Re-applies a named snapshot, persisting and pushing to firmware the
    same way push_config does. With delete=True the snapshot is removed
    after a successful restore. Returns the resulting stored config.
    """
    runtime = _get_runtime(hass)
    if runtime is None:
        msg = "Integration not loaded"
        raise ServiceValidationError(msg)
    manager: Control4Manager = runtime["manager"]

    ieee = _resolve_ieee(hass, manager, call.data)
    name = call.data["name"]

    snapshot = manager.store.get_snapshot(ieee, name)
    if snapshot is None:
        msg = f"No snapshot named {name!r} for device {ieee}"
        raise ServiceValidationError(msg)

    # Snapshots are replayed into firmware commands, so they get the same
    # checks as the store does on load: an old or hand-edited snapshot
    # cannot reintroduce a bad color, slot id or size.
    try:
        restored = DeviceConfig.from_dict(
            {**snapshot, "ieee_address": ieee, "friendly_name": ""}
        )
    except (KeyError, TypeError, ValueError, AttributeError) as err:
        msg = f"Snapshot {name!r} for device {ieee} is malformed"
        raise ServiceValidationError(msg) from err
    fixes = sanitize_device_config(restored, _effective_type(manager, ieee))
    if fixes:
        LOGGER.warning(
            "Repaired invalid values in snapshot %r for %s: %s",
            name,
            ieee,
            ", ".join(fixes),
        )

    await manager.async_configure_device(
        ieee_address=ieee,
        device_type_override=restored.device_type_override,
        slots=[slot.to_dict() for slot in restored.slots],
        faceplate_color=restored.faceplate_color,
        backlight_color=restored.backlight_color,
    )

    # Read every slot back: confirms the restore landed and refreshes
    # Zigbee2MQTT's cached values, which the raw push does not touch
    # (issue #219). Non-blocking.
    manager.schedule_config_verify(ieee)

    if call.data.get("delete", False):
        await manager.store.async_delete_snapshot(ieee, name)

    config = manager.store.get_device(ieee)
    return {
        "ieee_address": ieee,
        "name": name,
        "restored": config.to_dict() if config else None,
    }


async def _svc_list_snapshots(hass: HomeAssistant, call: ServiceCall) -> dict[str, Any]:
    """
    Handle control4_dimmers.list_snapshots service call.

    Returns the sorted snapshot names stored for the device.
    """
    runtime = _get_runtime(hass)
    if runtime is None:
        msg = "Integration not loaded"
        raise ServiceValidationError(msg)
    manager: Control4Manager = runtime["manager"]

    ieee = _resolve_ieee(hass, manager, call.data)
    return {"ieee_address": ieee, "snapshots": manager.store.list_snapshots(ieee)}


async def _svc_delete_snapshot(
    hass: HomeAssistant, call: ServiceCall
) -> dict[str, Any]:
    """
    Handle control4_dimmers.delete_snapshot service call.

    Removes a named snapshot. Returns deleted=False if it did not exist.
    """
    runtime = _get_runtime(hass)
    if runtime is None:
        msg = "Integration not loaded"
        raise ServiceValidationError(msg)
    manager: Control4Manager = runtime["manager"]

    ieee = _resolve_ieee(hass, manager, call.data)
    name = call.data["name"]
    deleted = await manager.store.async_delete_snapshot(ieee, name)
    return {"ieee_address": ieee, "name": name, "deleted": deleted}


async def _register_services(hass: HomeAssistant) -> None:
    """Register custom service calls."""

    async def _wrap_set_led(call: ServiceCall) -> None:
        await _svc_set_led(hass, call)

    async def _wrap_press_button(call: ServiceCall) -> None:
        await _svc_press_button(hass, call)

    async def _wrap_send_raw_command(call: ServiceCall) -> None:
        await _svc_send_raw_command(hass, call)

    async def _wrap_set_slot_led(call: ServiceCall) -> None:
        await _svc_set_slot_led(hass, call)

    async def _wrap_set_device_type(call: ServiceCall) -> None:
        await _svc_set_device_type(hass, call)

    async def _wrap_set_device_config(call: ServiceCall) -> dict[str, Any] | None:
        return await _svc_set_device_config(hass, call)

    async def _wrap_set_slot(call: ServiceCall) -> dict[str, Any] | None:
        return await _svc_set_slot(hass, call)

    async def _wrap_push_config(call: ServiceCall) -> dict[str, Any]:
        return await _svc_push_config(hass, call)

    async def _wrap_audit_config(call: ServiceCall) -> dict[str, Any]:
        return await _svc_audit_config(hass, call)

    async def _wrap_snapshot(call: ServiceCall) -> dict[str, Any]:
        return await _svc_snapshot(hass, call)

    async def _wrap_restore(call: ServiceCall) -> dict[str, Any]:
        return await _svc_restore(hass, call)

    async def _wrap_list_snapshots(call: ServiceCall) -> dict[str, Any]:
        return await _svc_list_snapshots(hass, call)

    async def _wrap_delete_snapshot(call: ServiceCall) -> dict[str, Any]:
        return await _svc_delete_snapshot(hass, call)

    # set_led and set_slot_led persist configuration and write firmware;
    # push_config and audit_config can overwrite firmware and queue many
    # mesh writes. All four are limited to administrators. press_button
    # stays open but runs with the caller's permissions.
    async_register_admin_service(
        hass,
        DOMAIN,
        "set_led",
        _wrap_set_led,
        schema=vol.Schema(
            {
                vol.Required("entity_id"): cv.string,
                vol.Required("mode"): vol.In(["on", "off"]),
                vol.Required("color"): _hex_color,
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        "press_button",
        _wrap_press_button,
        schema=vol.Schema(
            {
                vol.Required("entity_id"): cv.string,
                vol.Optional("event_type", default="pressed"): vol.In(
                    ["pressed", "single_tap", "double_tap", "triple_tap", "hold"]
                ),
            }
        ),
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        "send_raw_command",
        _wrap_send_raw_command,
        schema=vol.Schema(
            {
                vol.Required("entity_id"): cv.string,
                vol.Required("command"): cv.string,
            }
        ),
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        "set_slot_led",
        _wrap_set_slot_led,
        schema=vol.Schema(
            {
                vol.Required("entity_id"): cv.string,
                vol.Optional("led_mode"): vol.In(
                    ["fixed", "follow_load", "push_release"]
                ),
                vol.Optional("on_color"): _hex_color,
                vol.Optional("off_color"): _hex_color,
            }
        ),
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        "set_device_type",
        _wrap_set_device_type,
        schema=vol.Schema(
            {
                vol.Required("entity_id"): cv.string,
                vol.Required("device_type"): vol.In(DEVICE_TYPES),
            }
        ),
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        "set_device_config",
        _wrap_set_device_config,
        schema=vol.Schema(
            {
                vol.Optional("entity_id"): cv.string,
                vol.Optional("ieee_address"): cv.string,
                vol.Optional("device_type_override"): vol.Any(
                    None, vol.In(DEVICE_TYPES)
                ),
                vol.Optional("faceplate_color"): vol.Any(None, "", _hex_color),
                vol.Optional("backlight_color"): vol.Any(None, _hex_color),
                vol.Optional("slots"): [dict],
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        "set_slot",
        _wrap_set_slot,
        schema=vol.Schema(
            {
                vol.Optional("entity_id"): cv.string,
                vol.Optional("ieee_address"): cv.string,
                vol.Required("slot_id"): vol.Coerce(int),
                vol.Optional("size"): vol.Coerce(int),
                vol.Optional("name"): cv.string,
                vol.Optional("behavior"): cv.string,
                vol.Optional("led_mode"): cv.string,
                vol.Optional("led_on_color"): _hex_color,
                vol.Optional("led_off_color"): _hex_color,
                vol.Optional("tap_action"): vol.Any(None, dict, cv.string),
                vol.Optional("double_tap_action"): vol.Any(None, dict, cv.string),
                vol.Optional("hold_action"): vol.Any(None, dict, cv.string),
                vol.Optional("led_track_entity_id"): vol.Any(None, cv.string),
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        "push_config",
        _wrap_push_config,
        schema=vol.Schema(
            {
                vol.Optional("entity_id"): cv.string,
                vol.Optional("ieee_address"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        "audit_config",
        _wrap_audit_config,
        schema=vol.Schema(
            {
                vol.Optional("entity_id"): cv.string,
                vol.Optional("ieee_address"): cv.string,
                vol.Optional("mode"): vol.In(AUDIT_MODES),
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        "snapshot",
        _wrap_snapshot,
        schema=vol.Schema(
            {
                vol.Optional("entity_id"): cv.string,
                vol.Optional("ieee_address"): cv.string,
                vol.Required("name"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        "restore",
        _wrap_restore,
        schema=vol.Schema(
            {
                vol.Optional("entity_id"): cv.string,
                vol.Optional("ieee_address"): cv.string,
                vol.Required("name"): cv.string,
                vol.Optional("delete", default=False): cv.boolean,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )

    hass.services.async_register(
        DOMAIN,
        "list_snapshots",
        _wrap_list_snapshots,
        schema=vol.Schema(
            {
                vol.Optional("entity_id"): cv.string,
                vol.Optional("ieee_address"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        "delete_snapshot",
        _wrap_delete_snapshot,
        schema=vol.Schema(
            {
                vol.Optional("entity_id"): cv.string,
                vol.Optional("ieee_address"): cv.string,
                vol.Required("name"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )


async def _register_frontend(hass: HomeAssistant) -> None:
    """Register frontend resources when HA is ready."""
    if hass.data.get(f"{DOMAIN}_skip_frontend", False):
        return

    async def _register(_: Event | None = None) -> None:
        registration = JSModuleRegistration(hass)
        await registration.async_register()

    if hass.state is CoreState.running:
        await _register()
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _register)


def _get_runtime(hass: HomeAssistant) -> dict[str, Any] | None:
    """Get the runtime data for the first config entry."""
    domain_data = hass.data.get(DOMAIN, {})
    for data in domain_data.values():
        if isinstance(data, dict) and "manager" in data:
            return data
    return None


def _require_runtime(hass: HomeAssistant) -> dict[str, Any]:
    """Return the runtime data, or raise when no config entry is loaded."""
    runtime = _get_runtime(hass)
    if runtime is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="not_loaded",
        )
    return runtime


async def async_setup(hass: HomeAssistant, _config: dict) -> bool:
    """Set up the Control4 Dimmers integration (once, before entries)."""
    hass.data.setdefault(DOMAIN, {})
    await _register_websocket_handlers(hass)
    await _register_services(hass)
    await _register_frontend(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:
    """Set up a Control4 Dimmers config entry."""
    store = Control4Store(hass, entry.entry_id)
    await store.async_load()

    manager = Control4Manager(hass, entry, store)

    hass.data[DOMAIN][entry.entry_id] = {
        "manager": manager,
        "store": store,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if not hass.data.get(f"{DOMAIN}_skip_mqtt", False):
        await manager.async_start()

    LOGGER.info("Control4 Dimmers entry set up: %s", entry.title)
    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        runtime = hass.data[DOMAIN].pop(entry.entry_id, None)
        if runtime:
            await runtime["manager"].async_stop()
    return unload_ok


async def async_reload_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> None:
    """Reload config entry."""
    await hass.config_entries.async_reload(entry.entry_id)
