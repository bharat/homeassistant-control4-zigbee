# Control4 Zigbee for Home Assistant

[![Tests](https://github.com/bharat/homeassistant-control4-zigbee/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/bharat/homeassistant-control4-zigbee/actions/workflows/test.yml?query=branch%3Amain)
[![Validate](https://github.com/bharat/homeassistant-control4-zigbee/actions/workflows/validate.yml/badge.svg?branch=main)](https://github.com/bharat/homeassistant-control4-zigbee/actions/workflows/validate.yml?query=branch%3Amain)
[![Lint](https://github.com/bharat/homeassistant-control4-zigbee/actions/workflows/lint.yml/badge.svg?branch=main)](https://github.com/bharat/homeassistant-control4-zigbee/actions/workflows/lint.yml?query=branch%3Amain)
[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://github.com/hacs/integration)

> **Background:** Control4 ships solid Zigbee dimmers and keypads. This
> project bridges them into Home Assistant alongside other Zigbee devices,
> so the hardware you already have keeps doing what it does. For the full
> story of how the integration was reverse-engineered from publicly
> available information, see **[RESEARCH.md](RESEARCH.md)**.

A Home Assistant integration for Control4 Zigbee dimmers and keypads:
on/off, dimming, per-button LED color control, and keypad button events.
Pairs with a Zigbee2MQTT stack that speaks the Control4 protocol natively
(see [Prerequisites](#prerequisites)).

## What you can do

- Control C4 dimmers and keypads through Home Assistant using standard Zigbee.
- Configure buttons with a visual chassis editor in a custom Lovelace card.
- Set per-button LED colors with a native HA color picker (on-state and off-state independently).
- Trigger automations from physical button events (`pressed`, `released`, `single_tap`, `double_tap`, `triple_tap`, `hold`) exposed as HA event entities.
- Auto-detect device type (dimmer, keypad dimmer, or pure keypad) at pairing time.
- Read stored LED colors from device firmware so dimmers retain their existing C4 colors.
- See each load's power, voltage, current, apparent power and power factor, measured by the device itself.
- Adjust dimming settings (ramp times, default/minimum/maximum level, cold start) from HA.
- See each device's ambient light reading, optionally pushed by the device when it changes.
- Send raw C4 text protocol commands for experimentation and debugging.

## Screenshots

**The card** shows each keypad and dimmer the way it looks on the wall, with its button names and LED colors. Tap a button to use it.

<img src="https://raw.githubusercontent.com/bharat/homeassistant-control4-zigbee/main/assets/card-keypads.png" alt="The card showing two keypads, a dimmer and a custom keypad" width="600" />

**The card editor** sets the device type, faceplate color and backlight, and configures each button. A button can control the load directly:

<img src="https://raw.githubusercontent.com/bharat/homeassistant-control4-zigbee/main/assets/editor-load-control.png" alt="Editor with a button set to Load Control, Toggle" width="600" />

or run your own actions on tap, double tap and hold, with its own LED colors:

<img src="https://raw.githubusercontent.com/bharat/homeassistant-control4-zigbee/main/assets/editor-slot-actions.png" alt="Editor with a scene button running a script on double tap" width="600" />

**The device page** in Home Assistant shows the device's power and ambient light readings and every button as an event entity you can use in automations.

<img src="https://raw.githubusercontent.com/bharat/homeassistant-control4-zigbee/main/assets/device-page.webp" alt="Device page with sensors, button events and activity" width="600" />

## Devices

Every Control4 Zigbee device we know of, grouped by what it does. Model numbers come from Control4's data sheets; where Control4 publishes one, the model number links to it (or to the setup guide when there is no data sheet).

- **Status**: **Confirmed** (maintainer-tested), **Community confirmed**, **Likely** (a restyled version of a confirmed model with the same specs, not tested yet), **Unknown** (nobody has reported trying it with Zigbee2MQTT yet) or **Not supported**.
- **Voltage variants**: models that differ only in the number at the end (120, 240, 277 or 120277) are the same device built for a different mains voltage, so they share one row. The status applies to the voltage that was tested, named in the row; the other voltages are expected to work the same way but are untested.
- **Zigbee role**: whether the device routes for other devices (Router) or not (End device). "(expected)" means it's inferred from how the device is powered and hasn't been seen on a real network yet.

If you have a device marked **Unknown**, it is recommended you report your experience with it and help expand the capabilities of this integration.

To move a device to a new Zigbee mesh, disconnect it from Control4 first, then press top 4x to start the search. Without Composer, **13-4-13** (top 13x, bottom 4x, top 13x) makes a wall switch leave its network. See [Migrating a Device from Control4](#migrating-a-device-from-control4).

### Lighting

#### Wall dimmers, switches and keypads

| Model | Status | Type | Dimming | LED Control | Buttons | Zigbee role |
|-------|--------|------|:---:|:---:|:---:|------|
| [C4-APD120/240/277](https://docs.control4.com/docs/product/wireless-adaptive-phase-dimmer/data-sheet/english/latest) | **Confirmed** (C4-APD120; 240V and 277V expected to work, untested) | Adaptive Phase Dimmer | Yes | Yes | 2 (rocker) | Router |
| [C4-KD120/240/277](https://docs.control4.com/docs/product/wireless-keypad-dimmer/data-sheet/english/latest) | **Confirmed** (C4-KD120; 240V and 277V expected to work, untested) | Keypad Dimmer | Yes | Yes | 6 (rocker + keypad) | Router |
| [C4-KC120277/240](https://docs.control4.com/docs/product/wireless-configurable-keypad/data-sheet/english/latest) | **Confirmed** (C4-KC120277; 240V expected to work, untested) | Configurable Keypad | N/A | Yes | 6 (configurable slots) | Router |
| [C4-SW120277/240](https://docs.control4.com/docs/product/wireless-switch-120v-277v/data-sheet/english/latest) | **Confirmed** (C4-SW120277, tested by @vemboy200; 240V expected to work, untested) | Switch (on/off) | No | Yes | 2 (rocker) | Router |

The switch works on/off through a `switch` entity (no brightness slider). It is recognised by its reported model.

All newer Control4 Zigbee devices with manufacturer ID `43981` (`0xABCD`) are expected to work.

#### Contemporary versions

The Contemporary (`-C`) versions of the models above. Their data sheets describe the same features and load ratings as the originals with a new design and faceplates:

<details><summary>Show table</summary>

| Model | Status | Type | Zigbee role |
| ------- | ------- | ------ | -------- |
| [C4-APD120/240/277-C](https://docs.control4.com/docs/product/wireless-adaptive-phase-dimmer-contemporary/data-sheet/english/latest) | **Likely** | Adaptive Phase Dimmer, Contemporary | Router (expected) |
| [C4-KD120/240/277-C](https://docs.control4.com/docs/product/wireless-keypad-dimmer-contemporary/data-sheet/english/latest) | **Likely** | Keypad Dimmer, Contemporary | Router (expected) |
| [C4-KC120277/240-C](https://docs.control4.com/docs/product/wireless-configurable-keypad-contemporary/data-sheet/english/latest) | **Likely** | Configurable Keypad, Contemporary | Router (expected) |
| [C4-SW120277/240-C](https://docs.control4.com/docs/product/wireless-switch-contemporary/data-sheet/english/latest) | **Likely** | Switch, Contemporary | Router (expected) |
| C4-FPD120-C | **Likely** | Forward Phase Dimmer, Contemporary (listed as compatible on the [Contemporary auxiliary's data sheet](https://docs.control4.com/docs/product/auxiliary-keypad-contemporary/data-sheet/english/latest); no data sheet of its own found) | Router (expected) |
| C4-4SF120-C | **Unknown** | Fan Speed Controller, Contemporary (same source; written there as C4-4FS120-C) | Router (expected) |

</details>

#### Auxiliary keypads

Auxiliary keypads have no radio. They wire to a dimmer, switch or fan controller over the existing 3-way wiring and talk to it over those wires, so they work through that device: its paddle events fire when the auxiliary is pressed (see [Paddle events and 3-way auxiliary switches](#paddle-events-and-3-way-auxiliary-switches)). Control4 made one auxiliary per lineup, and each covers every voltage on its own (110-277V for the C4-KA and C4-KA-C, 120-240V for the C4-L-KA). Up to 10 can share one device. The Lux auxiliary also lists the APD, FPD, KD and SW above as compatible.

<details><summary>Show table</summary>

| Model | Status | Type | Zigbee role |
| ------- | ------- | ------ | -------- |
| [C4-KA](https://docs.control4.com/docs/product/auxiliary-keypad/data-sheet/english/latest) | **Confirmed** (tested by @vemboy200, through its main device, [#193](https://github.com/bharat/homeassistant-control4-zigbee/pull/193)) | Auxiliary Keypad | None (no radio) |
| [C4-KA-C](https://docs.control4.com/docs/product/auxiliary-keypad-contemporary/data-sheet/english/latest) | **Likely** (through its main device) | Auxiliary Keypad, Contemporary | None (no radio) |
| [C4-L-KA](https://help.snapone.com/lux-qs/Content/156_24_LuxLighting_SpecSheet_C4-L-KA.pdf) | **Likely** (through its main device) | Lux Auxiliary Keypad | None (no radio) |

</details>

#### Other dimmers and fan controllers

<details><summary>Show table</summary>

| Model | Status | Type | Zigbee role |
| ------- | ------- | ------ | -------- |
| [C4-FPD120](https://docs.control4.com/docs/product/wireless-forward-phase-dimmer/data-sheet/english/latest) | **Community confirmed** | Forward Phase Dimmer | Router (expected) |
| [C4-V-FPD120](https://docs.control4.com/docs/product/essential-forward-phase-dimmer-120v-white/data-sheet/english/latest) | **Unknown** | Essential Forward Phase Dimmer | Router (expected) |
| [C4-V-SW120277](https://docs.control4.com/docs/product/essential-switch-120v277v-white/data-sheet/english/latest) | **Unknown** | Essential Switch (on/off) | Router (expected) |
| [C4-TV120277/240](https://docs.control4.com/docs/product/wireless-0-10v-dimmer/data-sheet/english/latest) | **Unknown** | 0-10V Dimmer | Router (expected) |
| [C4-TV120277/240-C](https://docs.control4.com/docs/product/wireless-0-10v-dimmer-contemporary/data-sheet/english/latest) | **Unknown** | 0-10V Dimmer, Contemporary | Router (expected) |
| [C4-4SF120](https://docs.control4.com/docs/product/wireless-fan-speed-controller/data-sheet/english/latest) | **Unknown** | Fan Speed Controller | Router (expected) |
| [C4-DM201-Z, C4-DM201-LW-Z, C4-SM201-Z](https://docs.control4.com/docs/product/puck-dimmer/data-sheet/english/latest) | **Unknown** | Puck Dimmer and Switch (in-box module, 240V) | Router (expected) |

</details>

The C4-FPD120 behaves like the C4-APD120 (top and bottom buttons, paddle up and down, one dimmable load) and is recognised by its reported model ([bharat/zigbee-herdsman-converters#11](https://github.com/bharat/zigbee-herdsman-converters/pull/11)).

For the Essential models (`C4-V-`, including the outlets below), Control4's own drivers list the device as `c4:control4_light:` followed by the model number, such as [`c4:control4_light:C4-V-FPD120`](https://drivers.control4.com/api/v1/public/drivers/by-filename/C4-V-FPD120.c4z?osVersion=999999.0.0). The C4-V-ROSW120 outlet reports exactly that as its Zigbee model; the others are expected to do the same.

#### Legacy lighting

Control4 replaced these with the models above in 2013 ([migration sheet](https://docs.control4.com/docs/product/migrating-to-next-generation-wireless-lighting/information-sheet/english/latest)). At least the C4-DIM1-Z speaks an older dialect of the text protocol (`c4.dm.` instead of `c4.dmx.`). The Control4 Zigbee2MQTT image understands it since [bharat/zigbee-herdsman-converters#8](https://github.com/bharat/zigbee-herdsman-converters/pull/8).

<details><summary>Show table</summary>

| Model | Status | Type | Zigbee role |
| ------- | ------- | ------ | -------- |
| C4-DIM1-Z | **Community confirmed** ([bharat/zigbee-herdsman-converters#2](https://github.com/bharat/zigbee-herdsman-converters/pull/2)) | Wireless Dimmer | Router (expected) |
| C4-TDIM1-Z, C4-TDIM2-Z, LDZ-101, LDZ-102 | **Unknown** | Wireless Dimmer / ELV Dimmer | Router (expected) |
| C4-SW2-Z, LSZ-101-240 | **Unknown** | Wireless Switch | Router (expected) |
| C4-KP2-Z, C4-KP3-Z, C4-KP6-Z, LSZ-3W1-240, KPZ-3B1-240, KPZ-6B1-240 | **Unknown** | Wireless 2, 3 and 6-button Keypad | Router (expected) |

</details>

The C4-DIM1-Z ([community report](https://github.com/bharat/zigbee-herdsman-converters/pull/2)): on/off and brightness work, and paddle presses and load level are reported. It is currently typed as a keypad dimmer with six slots instead of a dimmer ([#235](https://github.com/bharat/homeassistant-control4-zigbee/issues/235)).

#### Lux

The current Lux line ([spec guide](https://cdn.prod.website-files.com/629926620ba03720384bebb3/682e3e6a69d43b24d7c77270_Control4%20Lux%20Spec%20Guide.pdf)) is listed as Zigbee 3.0 rather than the Zigbee Pro of the models above. Whether it uses the same Control4 text protocol is unknown, so it may need separate work. One hint that it might not: Control4's public drivers for the [C4-L-UDIM](https://drivers.control4.com/api/v1/public/drivers/by-filename/control4_lux_universal_dimmer.c4z?osVersion=999999.0.0) and the [Vibrant bulbs](https://drivers.control4.com/api/v1/public/drivers/by-filename/control4_smart_bulb.c4z?osVersion=999999.0.0) contain firmware with the same version and build (6.9.151.d6251590e), and the Vibrant bulbs use standard Zigbee 3.0 with a few quirks, such as a 0-100 brightness scale. The C4-L-UDIM and C4-L-KC drivers match any Zigbee model that ends in the model number. Each Lux model covers 120-240V on its own, so there are no separate voltage variants (and no 277V versions). For the fan controller (C4-L-4SF120), the spec guide says 120V but its own spec sheet says 120-240V. The Motion Dimmer and No Neutral Dimmer Switch have no spec sheet yet.

<details><summary>Show table</summary>

| Model | Status | Type | Zigbee role |
| ------- | ------- | ------ | -------- |
| [C4-L-KC](https://help.snapone.com/lux-qs/Content/156_24_LuxLighting_SpecSheet_C4-L-KC.pdf) | **Unknown** | Lux Configurable Keypad | Router (expected) |
| [C4-L-KDS](https://help.snapone.com/lux-qs/Content/156_24_LuxLighting_SpecSheet_C4-L-KDS.pdf) | **Unknown** | Lux Keypad Dimmer Switch | Unknown (works without a neutral) |
| [C4-L-CDSW](https://help.snapone.com/lux-qs/Content/156_24_LuxLighting_SpecSheet_C4-L-CDSW.pdf) | **Unknown** | Lux Dual Dimmer Switch Keypad | Router (expected) |
| [C4-L-UDIM](https://help.snapone.com/lux-qs/Content/156_24_LuxLighting_SpecSheet_C4-L-UDIM.pdf) | **Unknown** | Lux Universal Dimmer | Router (expected) |
| C4-L-MDIM | **Unknown** | Lux Motion Dimmer | Router (expected) |
| [C4-L-TV](https://help.snapone.com/lux-qs/Content/156_24_LuxLighting_SpecSheet_C4-L-TV.pdf) | **Unknown** | Lux 0-10V Dimmer | Router (expected) |
| C4-L-NNDSW | **Unknown** | Lux No Neutral Dimmer Switch | Unknown (no neutral) |
| [C4-L-SW](https://help.snapone.com/lux-qs/Content/156_24_LuxLighting_SpecSheet_C4-L-SW.pdf) | **Unknown** | Lux Switch | Router (expected) |
| [C4-L-FSW](https://help.snapone.com/lux-qs/Content/156_24_LuxLighting_SpecSheet_C4-L-FSW.pdf) | **Unknown** | Lux Fireplace Switch | Router (expected) |
| [C4-L-4SF120](https://help.snapone.com/lux-qs/Content/156_24_LuxLighting_SpecSheet_C4-L-4SF120.pdf) | **Unknown** | Lux Variable Speed Controller (fan) | Router (expected) |

</details>

### Outlets

<details><summary>Show table</summary>

| Model | Status | Type | Zigbee role |
| ------- | ------- | ------ | -------- |
| [C4-V-ROSW120](https://docs.control4.com/docs/product/receptacle-outlet-switch/data-sheet/english/latest) | **Confirmed** (tested by @vemboy200) | Receptacle Outlet Switch (on/off) | Router |
| [C4-V-ODIM120, C4-V-OSW120](https://docs.control4.com/docs/product/plug-in-outlet-dimmer/data-sheet/english/latest) | **Unknown** | Plug-in Outlet Dimmer and Switch | Router (expected) |
| [C4-V-OOSW120](https://docs.control4.com/docs/product/outdoor-plug-in-outlet-switch/data-sheet/english/latest) | **Unknown** | Outdoor Plug-in Outlet Switch | Router (expected) |
| [LOZ-5D1, LOZ-5S1](https://docs.control4.com/docs/product/wireless-outlet-dimmer/data-sheet/english/latest) | **Unknown** | Wireless Outlet Dimmer and Switch (older plug-in models) | Router (expected) |

</details>

The C4-V-ROSW120 needs the Control4 Zigbee2MQTT image: on/off works through Z2M's own switch entity, and the outlet's button shows up as a `Button 1` event entity (pressed, single tap, ...). It has no ambient light sensor and no LED settings. Older images report it as unsupported.

### Shades

Control4 doesn't make its own Zigbee shades. This interface is the only shade hardware we know of that joins the Control4 Zigbee Pro network.

<details><summary>Show table</summary>

| Model | Status | Type | Zigbee role |
| ------- | ------- | ------ | -------- |
| [Screen Innovations "C4 Zigbee"](https://commercial.screeninnovations.com/accessories/c4-zigbee/) | **Unknown** | Shade motor interface (one per Screen Innovations motor) | Unknown |

</details>

### Climate

<details><summary>Show table</summary>

| Model | Status | Type | Zigbee role |
| ------- | ------- | ------ | -------- |
| [C4-THERM](https://docs.control4.com/docs/product/control4-wireless-thermostat-by-aprilaire/data-sheet/english/latest) | **Unknown** | Wireless Thermostat by Aprilaire (battery or 24VAC powered) | Unknown |
| [CCZ-T1-W](https://docs.control4.com/docs/product/wireless-thermostat-v2/data-sheet/english/latest) | **Unknown** | Wireless Thermostat (older model, 24VAC with battery backup) | Unknown |

</details>

### Remotes

<details><summary>Show table</summary>

| Model | Status | Type | Zigbee role |
| ------- | ------- | ------ | -------- |
| [C4-SR260 (SR-260)](https://docs.control4.com/docs/product/system-remote-control-sr-260/data-sheet/english/latest) | **Confirmed** (tested by @vemboy200, keys only; see below) | System Remote Control | End device |
| [C4-SR250B-Z-B (SR-250)](https://docs.control4.com/docs/product/system-remote-control-sr-250/setup-guide/english/latest) | **Unknown** | System Remote Control (4 AA batteries; setup guide, no data sheet) | End device (expected) |
| [C4-SR150B-Z-B (SR-150)](https://docs.control4.com/docs/product/system-remote-control-sr-150/setup-guide/english/latest) | **Unknown** | System Remote Control (4 AAA batteries; setup guide, no data sheet) | End device (expected) |

</details>

The SR260 uses Zigbee2MQTT's own definition for it, so it shows up in Zigbee2MQTT rather than in this integration. On the Control4 Zigbee2MQTT image it pairs as `C4-SR260`, and all its keys, holds and the wake event come through ([zigbee2mqtt-control4#15](https://github.com/bharat/zigbee2mqtt-control4/issues/15)). The screen (clock, room and source text, pop-ups) does not work on the current image yet; that support arrives with the image's next Zigbee2MQTT update. On a mixed network, keep a Control4 router near the remote: it asks its parent router which controller to send its messages to. Control4 routers answer that ([Control4's Zigbee docs](https://github.com/snap-one/docs-zigbee/blob/HEAD/source/includes/1_content/_4-Control4ZCLNetworkCluster.md)), and [captures by the control4-z2m project](https://github.com/home-controls/control4-z2m/wiki/SR260-remote) show other routers (a Hue bulb, a Third Reality plug) not answering, with the remote rejoining about every 11 minutes behind them. That part is untested here.

### Sensors and I/O

<details><summary>Show table</summary>

| Model | Status | Type | Zigbee role |
| ------- | ------- | ------ | -------- |
| [C4-Z2C](https://docs.control4.com/docs/product/z2c/data-sheet/english/latest) | **Unknown** | Zigbee Contact Sensor (2 AA batteries) | End device (expected) |
| [ZCA-WCS10A](https://docs.control4.com/docs/product/wireless-contact-sensor/data-sheet/english/latest) | **Unknown** | Wireless Contact Sensor (2 AA batteries or 9-24V supply) | End device (expected) |
| [ZCA-WMS10-2-ZP and variants](https://docs.control4.com/docs/product/wireless-motion-sensor/data-sheet/english/latest) | **Unknown** | Wireless Motion Sensor (wall or ceiling, battery or line powered) | End device (expected); line-powered versions may route |
| [ZCA-WCS10-R-ZP, ZCA-WCS10-R-EXT-ZP](https://docs.control4.com/docs/product/wireless-contact-relay/data-sheet/english/latest) | **Unknown** | Wireless Contact Relay (relays, contact input and temperature sensor) | Router |
| [C4-SGB10A-2D-ZP](https://docs.control4.com/docs/product/smart-garage-package/data-sheet/english/latest) | **Unknown** | Smart Garage Door Bundle (Zigbee to IO modules) | Router |

</details>

### Not supported

These are often mistaken for Control4 Zigbee devices, but have nothing for this integration to talk to.

<details><summary>Show table</summary>

| Model | Status | Type | Why |
| ------- | ------- | ------ | -------- |
| [C4-HALO-BL](https://docs.control4.com/docs/product/halo-remote/data-sheet/english/latest), [C4-HALO-TS-*](https://docs.control4.com/docs/product/halo-remote-touch/data-sheet/english/latest) | **Not supported** | Halo and Halo Touch remotes | Wi-Fi, no Zigbee radio |
| [Neeo](https://docs.control4.com/docs/product/neeo-remote/data-sheet/english/latest) | **Not supported** | Neeo Remote | Wi-Fi, no Zigbee radio |
| [C4-L-KCB](https://help.snapone.com/lux-qs/Content/156_24_LuxLighting_SpecSheet_C4-L-KCB.pdf) | **Not supported** | Lux Wired Keypad | Wired (RS-485), no Zigbee radio |
| [C4-MSW](https://www.control4.com/docs/product/mechanical-switch/data-sheet/english/latest), C4-MSW-C, [C4-L-MSW](https://help.snapone.com/lux-qs/Content/LuxMechanicalSwitchInstallagionGuide.pdf) | **Not supported** | Mechanical Switch, in original, Contemporary and Lux styles (sold only in packs: 10 for the original and Contemporary, 5 for Lux) | Plain on/off switch styled to match the other devices, no radio. For control, swap in the Wireless Switch of the same style |
| [C4-VB-FTW-A19](https://www.zigbee2mqtt.io/devices/VB-FTW-A19.html), [C4-VB-RGBTW-A19](https://www.zigbee2mqtt.io/devices/VB-RGBTW-A19.html) and other Vibrant bulbs | **Not supported** | Control4 Vibrant smart bulbs | Standard Zigbee 3.0, not the Control4 protocol. Pair them with Zigbee2MQTT directly, which supports the two A19 models. The integration doesn't filter them out yet, so one may still show up as a wall device (not tested with a real bulb) |
| Somfy, QMotion, Yale, Kwikset and other "works with Control4" devices | **Not supported** | Third-party shades and locks | Standard Zigbee 3.0 or Zigbee Home Automation, not the Control4 protocol. Pair them with Zigbee2MQTT directly |

</details>

## Prerequisites

- **Zigbee2MQTT running in Docker**, using the
  [zigbee2mqtt-control4](https://github.com/bharat/zigbee2mqtt-control4)
  image. It is a drop-in replacement for `koenkk/zigbee2mqtt`: stock
  Zigbee2MQTT plus a zigbee-herdsman-converters fork that adds the Control4
  device definition. Your other Zigbee devices keep working as before:

  ```bash
  docker pull ghcr.io/bharat/zigbee2mqtt-control4:latest
  ```

- **A Silicon Labs coordinator** (EmberZNet firmware), such as the SONOFF
  ZBDongle-E, SLZB-06 or Home Assistant SkyConnect / ZBT-1. Every tested
  setup uses one. Texas Instruments (CC2652) and ConBee sticks are untested.
- Physical access to each Control4 device for the button presses
- **Large homes: keep the size of the mesh in mind.** For its own controllers, Control4 recommends [fewer than 70 devices per mesh](https://docs.control4.com/docs/product/zigbee/infographic/english/latest/zigbee-infographic-rev-a.pdf), counting every Zigbee device on it and not only Control4 ones. That isn't a measured limit for Zigbee2MQTT or for any particular coordinator. One tested setup has about 70 devices, 67 of them Control4, on a single coordinator (EFR32MG24, EmberZNet 7.4.5). Zigbee2MQTT uses one coordinator per network, so splitting a bigger home into two meshes means running a second Zigbee2MQTT instance with its own coordinator.
- **Only one Home Assistant running this integration per Zigbee2MQTT.** If a test Home Assistant uses the same Zigbee2MQTT, disable the integration there. See [Troubleshooting](#troubleshooting) for what happens otherwise.

> [!IMPORTANT]
> **Home Assistant OS: the Zigbee2MQTT app is not supported.** The app
> runs its own Zigbee2MQTT image, and it has no setting to swap
> in a different one. If you run Home Assistant OS, run Zigbee2MQTT with
> this image in Docker on another machine and point it at the same MQTT
> broker. The integration itself installs on Home Assistant OS as usual.

| Setup | Status |
|---|---|
| Zigbee2MQTT in Docker, Silicon Labs coordinator | Supported |
| Zigbee2MQTT in Docker, TI or ConBee coordinator | Untested |
| Zigbee2MQTT app in Home Assistant OS | Not supported |
| ZHA | Not supported |

## Installation

### Through HACS (recommended)

The integration is in the HACS default store, so there is nothing to add by
hand:

1. Open HACS in Home Assistant.
2. Search for **Control4 Zigbee** and open it.
3. Click **Download** and confirm.
4. Restart Home Assistant.
5. Go to **Settings > Devices & services > Add integration**, search for
   **Control4 Zigbee**, and enter your Zigbee2MQTT base topic (usually
   `zigbee2mqtt`).

HACS installs the versioned zip attached to each GitHub release, so the
version shown in Home Assistant matches the release tag. Updates show up in
HACS like any other integration.

### Manual install

Download `control4_dimmers.zip` from the
[latest release](https://github.com/bharat/homeassistant-control4-zigbee/releases/latest),
unzip it into your Home Assistant `custom_components/control4_dimmers/`
folder, and restart Home Assistant. Then add the integration as in step 5
above.

### What the integration provides

The integration auto-discovers Control4 devices from Zigbee2MQTT and
provides:

- **Lovelace card** with an entities-card-style header, per-button LED
  indicators, and click-to-open light control.
- **Visual chassis editor** for naming buttons, choosing LED modes/colors,
  and configuring button sizes.
- **Event entities** for each button slot, with automation links shown
  directly in the editor.
- **Light entities** for dimmers with brightness control via the native HA
  more-info dialog.

### Added this repository as a custom repository earlier?

If you added `bharat/homeassistant-control4-zigbee` (or its old name,
`bharat/homeassistant-control4-dimmers`) as a custom repository in HACS,
remove that custom repository entry in HACS. The installed integration keeps
working and now updates from the default store. The integration domain
(`control4_dimmers`) is unchanged, so entities and automations are
unaffected.

## Migrating a Device from Control4

This guide walks through moving a C4 device from an existing Control4
system onto your Zigbee2MQTT mesh. The device retains its LED colors
from the C4 Director — no manual reconfiguration needed.

> [!NOTE]
> The core procedure below is maintainer-tested on the C4-APD120,
> C4-KD120 and C4-KC120277 (@bharat) and the C4-SW120277 (@vemboy200).
> Join behavior and LED patterns appear to vary across Control4 models
> and firmware vintages, so observations from a single setup are
> labeled with who tested them and the hardware they were seen on.
> Read those as "this worked for me and might work for you," not as
> guaranteed behavior.

> [!IMPORTANT]
> Before you start, have a strong Zigbee router you can place near the
> device (a mains smart plug works well). Scoping permit-join to a
> nearby router is the single biggest success factor.
>
> **Don't scope permit-join to a Control4 device.** Control4 devices that
> have already been migrated route traffic for the rest of the mesh, but
> new devices can't join *through* them: the Control4 router accepts the
> new device, but the coordinator never finishes the join, so the device
> gives up and starts over (recorded with a Zigbee sniffer by @vemboy200,
> [zigbee2mqtt-control4#20](https://github.com/bharat/zigbee2mqtt-control4/issues/20)).
> Scope permit-join to the coordinator with the device close by, or to a
> non-Control4 router (a mains smart plug) placed nearby.

### Step 1: Open permit-join in Zigbee2MQTT

In the Z2M web UI, enable **Permit Join scoped to the coordinator, or to
a strong non-Control4 Zigbee router physically near the device** (a mains smart plug next to the
dimmer works well: use the Permit Join dropdown to pick it). Do NOT
use unscoped permit-join or a distant router; in practice both fail:
the device attempts to associate, flashes its orange/yellow retry
pattern, and gives up back to unpaired (solid green).

Open permit-join **before** Step 2. The device only searches for a
network for a limited time after pressing top 4x.

### Step 2: Disconnect the device and start the search

1. **Disconnect it from Control4**, in one of two ways:
   - **In Composer:** under **Network**, select the device and click **Disconnect**. Tested by @vemboy200 on the C4-APD120, C4-KD120 and C4-SW120277, which kept their LED colors.
   - **On the device:** press **13-4-13** (top 13x, bottom 4x, top 13x). Control4's installation guides call this "Leave mesh and reset", so stored settings may not survive.
2. **Press top 4x.** Control4 calls this "Identify". A device without a network starts searching for one, and the LEDs blink orange/yellow.

> [!WARNING]
> **Tested by @vemboy200 (C4-APD120, C4-KD120, C4-SW120277, migrated
> from a Director-programmed system): flashing lights.**
> When the device finished joining, it rebooted and the connected light
> flashed several times before settling on. The flashing could trigger
> photosensitive epilepsy, so consider keeping anyone sensitive to
> flashing lights out of the room (or covering the fixture) while you
> pair.

#### Button sequences for other devices

The steps above are for the wall switches. Control4's installation and setup guides list the sequences for other devices below. Taps are quick, short presses. A sequence like 13-4-13 means 13 taps on the top (or only) button, 4 on the bottom, then 13 on the top again. "Leave mesh and reset" frees a device from its old Control4 network; 4 taps (identify) then makes it search for an open network.

<details><summary>Show table</summary>

| Devices | Identify / join | Factory reset | Leave mesh and reset | Source |
| ------- | ------- | ------- | ------- | ------- |
| Wall dimmers, switches and keypads (APD, FPD, KD, KC, SW, 0-10V) | Top button 4 | 9-4-9 | 13-4-13 | Installation guides ([APD](https://docs.control4.com/docs/product/wireless-adaptive-phase-dimmer/installation-guide-120v277v/english/latest), [KD](https://docs.control4.com/docs/product/wireless-keypad-dimmer/installation-guide-120v277v/english/latest), [SW](https://docs.control4.com/docs/product/wireless-switch-120v-277v/installation-guide/english/latest), [0-10V](https://docs.control4.com/docs/product/wireless-0-10v-dimmer/installation-guide-120v277v/english/latest)). On keypads, use the top-most and bottom-most buttons. Also: 7 taps shows the Zigbee channel, 15 reboots. Contemporary versions are expected to match |
| Essential Forward Phase Dimmer (C4-V-FPD120) | Top of rocker 4 | Not listed | 13-4-13 | [Installation guide](https://docs.control4.com/docs/product/essential-forward-phase-dimmer-120v-white/dealer-installation-guide/english/latest) |
| Lux | Top button 4 | 9-4-9 | 13-4-13 | Installation guides ([keypad](https://help.snapone.com/lux-qs/Content/LuxConfigurableKeypadInstallationGuide.pdf), [fan controller](https://help.snapone.com/lux-qs/Content/LuxVariableSpeedControllerInstallationGuide.pdf)). Zigbee channel is 7-4-7 instead of 7 |
| Puck Dimmer and Switch | ID button 4 | ID button 9 | ID button 13 | [Installation guide](https://docs.control4.com/docs/product/puck-dimmer/dealer-installation-guide/english/latest). From a switch wired to auxiliary contact 1: 4, 22 and 30 taps; across contacts 1 and 2: 9-4-9 and 13-4-13 |
| Receptacle Outlet Switch (C4-V-ROSW120) | Button 4 | Not listed | Button 13 | [Installation guide](https://docs.control4.com/docs/product/receptacle-outlet-switch/dealer-installation-guide/english/latest) |
| Plug-in and outdoor outlets (C4-V-ODIM120, C4-V-OSW120, C4-V-OOSW120) | Program button 4 | Program button 9 (plug-ins) | Program button 13 | Installation guides ([plug-in dimmer](https://docs.control4.com/docs/product/plug-in-outlet-dimmer/dealer-installation-guide/english/latest), [plug-in switch](https://docs.control4.com/docs/product/plug-in-outlet-switch/dealer-installation-guide/english/latest), [outdoor](https://docs.control4.com/docs/product/outdoor-plug-in-outlet-switch/dealer-installation-guide/english/latest)) |
| Thermostat by Aprilaire (C4-THERM) | Top-right button 4 | 9-4-9 | 13-4-13 | [Installation guide](https://docs.control4.com/docs/product/control4-wireless-thermostat-by-aprilaire/installation-guide/english/latest). Two-button sequences use the top-right and bottom-right buttons. HVAC settings survive the reset |
| Wireless Thermostat (CCZ-T1-W) | Not listed | Not listed | Not listed | [Installation guide](https://docs.control4.com/docs/product/wireless-thermostat-v2/installation-guide/english/latest) only gives reboot: left button 9, middle 4, left 9 |
| SR-150 remote | Red 4 button 4 times | Room Off, #, \*, 1, 3, 4, 1, 3 (also leaves the mesh) | Same | [Setup guide](https://docs.control4.com/docs/product/system-remote-control-sr-150/setup-guide/english/latest) |
| SR-250 remote | Red 4 button 4 times | LIST > Info > Config > Factory Default (after entering edit mode, see the guide) | Not listed | [Setup guide](https://docs.control4.com/docs/product/system-remote-control-sr-250/setup-guide/english/latest) |
| SR-260 remote | Not listed | LIST > Settings > Config > Factory Defaults | Not listed | [Setup guide](https://docs.control4.com/docs/product/system-remote-control-sr-260/dealer-installation-and-setup-guide/english/latest) for the menu |
| Zigbee Contact Sensor (C4-Z2C) | ID button 4 | ID button 9 | ID button 13 | [Installation guide](https://docs.control4.com/docs/product/z2c/dealer-installation-guide/english/latest) |
| Card Access sensors and relay (ZCA-*) | Button 4 | Not listed | Not listed | Installation guides ([motion sensor](https://docs.control4.com/docs/product/wireless-motion-sensor/dealer-installation-guide/english/latest), [contact relay](https://docs.control4.com/docs/product/wireless-contact-relay/dealer-installation-guide/english/latest)) |

</details>

### Step 3: Pair with Zigbee2MQTT

1. The device should appear in Z2M within 30 seconds of pressing top 4x.
2. **The interview completes successfully.** C4 devices fail standard
   genBasic reads, but zigbee-herdsman identifies them from the node
   descriptor and finishes the interview: the device gets model
   **C4-Zigbee**, manufacturer **Control4**, and mains power set
   automatically.
3. Z2M shows the device as **natively supported** with model
   **C4-Zigbee**.

If the device never appears and the LEDs settle back to solid green,
the search gave up. Check that permit-join is still open and scoped to
a router near the device, then press top 4x again.

LED patterns observed so far (rows from one setup name the tester; your hardware may differ):

| LEDs | Meaning | Seen on |
|------|---------|---------|
| All solid green | Unpaired, not searching | All models tested so far |
| Blinking orange/yellow | Searching for a network | All models tested so far |
| Orange/yellow, then briefly red, then solid green | Search gave up | Tested by @vemboy200: C4-APD120, C4-KD120, C4-SW120277 (migrated from a Director-programmed system) |
| Fast green blink, then the device reboots | Joined | Tested by @vemboy200: C4-APD120, C4-KD120, C4-SW120277 (migrated from a Director-programmed system) |

After a successful join the LEDs reflect the device's state and stored
programming (the device keeps its LED configuration from the C4
Director). For example, a dimmer controlling a load that is off shows
its off LED color.

### Step 4: Auto-detection (automatic)

Device type detection happens automatically — both at pairing time
(via Z2M's `configure` step) and when the HA integration starts (for
any device without a detected type). No manual action is needed.

You can verify detection in the Z2M logs:

```
[C4 DETECT] Device type: dimmer        (C4-APD120, 2 buttons + load)
[C4 DETECT] Device type: keypaddim     (C4-KD120, 6 buttons + load)
[C4 DETECT] Device type: keypad        (C4-KC120277, 6 buttons, no load)
```

A detection probe that times out (for example while mesh routes are still
converging right after the join) classifies the device as an assumed
keypad; the self-heal machinery then corrects it automatically from the
device's own load telemetry or a later probe answer, usually within a
minute. You can also trigger detection manually at any time:

```bash
mosquitto_pub -t 'zigbee2mqtt/DEVICE_NAME/set' -m '{"c4_detect": true}'
```

Detection also reads stored LED colors from the device firmware.

### Step 5: Rename in Z2M (do this BEFORE reloading HA)

Give the device a friendly name in Z2M (About tab → click the edit
icon next to the IEEE address). For example: "Kitchen", "Kitchen
Keypad". **Do this before reloading the HA integration** — HA entity
IDs are based on the name at creation time, so naming first avoids
entities with hex addresses.

The integration uses Z2M's light entity (MQTT+ approach), so the
device's Z2M name becomes the light entity name (e.g., `light.kitchen`).

### Step 6: Reload the HA integration

Go to **Settings → Devices & Services → Control4 Zigbee → ⋮ → Reload**.
This ensures the integration picks up the new device with its friendly
name. The device should now appear in the Control4 Dimmers card editor
dropdown.

> **Note:** Pairing the first device may trigger discovery, but
> subsequent devices may require an explicit reload. When in doubt,
> reload after renaming each new device.

### Step 7: Configure in the card editor

There are two card types:

**Control4 Dimmers** — a single-device card for individual control.
Add it to your dashboard, select the device from the dropdown, and
configure each button.

**Control4 Dimmer Grid** — an all-in-one card that auto-discovers
every C4 device and shows them in a grid. Add the card with
`type: custom:control4-dimmer-grid`. The editor has numbered tabs
to flip through each device. Configure grid-level title, column
count, and faceplate color, or override colors per device.

#### Button configuration

Each button has a **Mode** (for dimmers/keypad-dimmers):

- **Load Control** — firmware handles the physical button press
  directly (fast, no software round-trip). Choose Turn On, Turn Off,
  or Toggle. LED automatically follows the load state.
- **Programmable** — button fires an HA event entity. You can
  configure actions for Tap, Double Tap, and Hold using HA's
  `ha-service-picker` (any HA service + target entity).

#### Hold to dim another light

A Programmable button's Hold action starts about 400 ms into a press. Pointing it at a light dims that light for as long as the button is held, and this works straight from the card's Hold picker:

| Hold action | While held |
|---|---|
| `light.turn_on` | brightens (turns the light on if it is off) |
| `light.turn_off` | dims |
| `light.toggle` | alternates: brightens an off light, otherwise reverses this button's last direction, starting with dim |

The ramp runs at 15% per second. A `brightness_step_pct` in the action's data sets a different speed (and, for `light.turn_on`, a negative value dims):

```yaml
hold_action:
  action: light.turn_on
  target:
    entity_id: light.living_room
  data:
    brightness_step_pct: -25
```

For a Zigbee2MQTT light, the hold sends one `brightness_move` and the release sends the stop, so the light ramps itself as smoothly as holding a native dimmer. Other lights, including Zigbee2MQTT groups and lights with several endpoints, step once a second instead. If the release gets lost, the hold ends by itself about 3 seconds after the last repeat. Any other Hold action (a script, a light action with other data such as `brightness`) runs again about once a second for as long as the button is held.

A button with a Hold action runs its Tap action when a short press is released (about 100 ms after the press) instead of the moment it is pressed, so holding never runs the tap first. Buttons without a Hold action still act on press. The button's event entity fires `hold` once when the hold starts and `released` when it ends. An auxiliary switch's event entities do the same, so an automation can use them; the hold itself dims the device's own load, as the firmware does by itself.

#### LED modes (for Programmable buttons)

- **Fixed** — static LED color (single color picker).
- **Programmed** — LED tracks an entity's on/off state. Requires
  a tracking entity. Shows On and Off color pickers.
- **Push/Release** — LED lights while button is pressed. Shows
  Pushed and Released color pickers.

#### Faceplate color

Choose from official Control4 faceplate colors (Aluminum, Biscuit,
Black, Brown, Ivory, Light Almond, Midnight Black, White). The card
renders the chassis and buttons in the selected color with
appropriate contrast.

### What to expect per device type

| Type | Buttons | Load | Default config |
|------|---------|------|-------|
| **Dimmer** (C4-APD120) | 2 (rocker) | Yes | Top = Load On, Bottom = Load Off |
| **Keypad Dimmer** (C4-KD120) | 6 (rocker + 4 keypad) | Yes | Button 1 = Toggle Load, 2-6 = Programmable |
| **Keypad** (C4-KC120277) | 6 (configurable) | No | All Programmable |
| **Switch** (C4-SW120277) | 2 (rocker) | Yes (on/off only) | Top = Load On, Bottom = Load Off |

A switch gets a `switch.<name>_load` entity instead of a light, so there is
no brightness slider. If one of yours was previously exposed as a light,
the light entity is gone and the switch entity replaces it; update any
automations or dashboards that referenced the old entity id.

If a device's type changes (for example a keypad dimmer that was detected
as a dimmer before Zigbee2MQTT knew its model), button entities it no
longer has are removed, but the ones it keeps keep their existing entity
ids, such as `event.<ieee>_button_2` rather than `event.<ieee>_top`. They
keep working; rename them in Home Assistant if you want the new names.

### Paddle events and 3-way auxiliary switches

Each load-bearing device gets two event entities, **Paddle Up** and **Paddle Down**, which fire with the same event types as the buttons. They stay `unknown` if nothing reports on them. They need a Zigbee2MQTT image whose converter reports these presses as `paddle_up` / `paddle_down`; older converters report them as `button_8` / `button_9`, which the integration ignores.

On 3-way installs these events usually come from the auxiliary switch: a second switch with no Zigbee radio of its own, such as a Control4 [Auxiliary Keypad, C4-KA](https://docs.control4.com/docs/product/auxiliary-keypad/data-sheet/english/latest/auxiliary-keypad-data-sheet-rev-a.pdf). It talks to the Control4 device over the 3-way wiring, and that device reports its presses. An auxiliary has no LEDs, which is the easiest way to tell one apart. On some models these events come from the device's own paddle instead, including a 2-button dimmer with no auxiliary wired.

Tested by @vemboy200 (C4-APD120, C4-KD120 and C4-SW120277): with an auxiliary wired, the device's own buttons reported through its button entities and only the auxiliary fired these events, so check which one fires on your hardware. With two auxiliaries on one device (C4-APD120 and C4-KD120), both fire the same two entities, so you can't tell which one was pressed.

```yaml
trigger:
  platform: state
  entity_id: event.office_hallway_paddle_down
```

### Power readings and dimming settings

These need a Zigbee2MQTT image whose Control4 converter publishes `c4_load_*` and `c4_tv_*` (see [zigbee2mqtt-control4](https://github.com/bharat/zigbee2mqtt-control4)). With an older image the entities are simply never created or never get a value.

**Power sensors** appear on every device with a load (dimmers, keypad dimmers and relay switches) the first time it reports a reading:

| Sensor | Unit | Enabled by default |
|--------|------|--------------------|
| Power | W | Yes |
| Voltage | V | Yes |
| Current | mA | Yes |
| Apparent power | VA | Yes |
| Power factor | 0 to 1 | Yes |
| Load field 9, Load field 10 | none | No (diagnostic; meaning not confirmed yet) |

The device pushes a reading when its load changes (on, off, or a new level), so a light that stays on keeps its last reading. Readings can't be polled. The first reading right after turning on can be low; the next one settles. After a restart or integration reload, each sensor shows its last reading until the device reports again.

**Dimming settings** are number entities in each dimmer's Configuration section. They are disabled by default, so enable the ones you want first:

| Setting | Unit |
|---------|------|
| Default on level | % |
| Click ramp up / Click ramp down | ms |
| Hold ramp up / Hold ramp down | ms |
| Maximum level / Minimum level | % |
| Cold start time | ms |
| Cold start level | % |

The integration reads each device's dimming table once and Zigbee2MQTT keeps the values, so restarting HA doesn't read them again (a device that has never answered the read is asked again after each restart). Changing a setting writes it to the device and reads it back. After a restart or integration reload, each setting shows its last value until the device reports again. Only dimmers and keypad dimmers get dimming settings: relay switches (C4-SW120277), keypads and the outlet have no load to dim.

### Ambient light

Wall switches with a light sensor (the small window at the bottom of the paddle) get an **Ambient Light** sensor. Confirmed on the C4-APD120, C4-KD120, C4-SW120277 and C4-KC120277 (on a keypad, covering the faceplate takes the reading from 255 in a lit room to 0). It needs a Zigbee2MQTT image whose Control4 converter publishes `ambient_light`; with an older image the sensor stays unknown.

The value is the sensor's raw reading from 0 (dark) to 255, not lux: it measures the light at the switch rather than the light from its own load, isn't linear, and reaches 255 in ordinary room light. Use it for comparisons ("darker than 20") rather than as a light level.

Two settings in each device's Configuration section control how the reading updates:

| Setting | Default | What it does |
|---------|---------|--------------|
| Ambient light push | Off | On: the device sends its reading whenever it changes. Off: the integration reads it once when Home Assistant starts and when push is turned off, and never polls. |
| Ambient light push cooldown | 60 s (entity disabled by default) | The shortest time between two pushes, from 5 s to 1 hour. A change during the wait is sent with the next push. |

Push is off by default because it adds Zigbee traffic: a room of switches fading together all report at once. Turn it on for the switches you actually use in automations. Turning push off and on again resends the cooldown to the device.

### After a power outage

Tested by @vemboy200 (C4-APD120, C4-KD120, C4-SW120277 and C4-V-ROSW120, 66 devices on an Ember coordinator, one 35-minute outage): the switches keep their settings and their last light state through a full power cut. Nothing in Home Assistant or Zigbee2MQTT resends light states or LED colors when power returns, so what you see comes from the switch firmware itself.

When power comes back, each switch blinks its LEDs green, the connected lights flash briefly, and then every light returns to the on/off state it had before the cut. This is the same sequence as the restart after pairing.

The network can be slow for a while afterwards, because every switch reboots at the same moment and the Zigbee mesh has to rebuild its routes. How long this takes depends on the size of the mesh. On a mesh of 66 Control4 devices, commands took a few seconds to land and some reads timed out during the first hour. A smaller mesh may not notice.

If Zigbee2MQTT starts after the switches have already booted (for example because it runs on a server that takes longer to boot), it misses most of the switches' restart reports (`c4.dmx.warn 00 0000`). That's harmless.

When Zigbee2MQTT starts, it republishes each device's last cached state, including the last `c4_response`. Old button pushes from before the outage can show up in the log at startup this way. They are not new messages: their sequence numbers match the ones from before the cut.

### Troubleshooting

- **Device shows as "Unsupported"**: You are not running the
  [zigbee2mqtt-control4](https://github.com/bharat/zigbee2mqtt-control4)
  image (or another stack with the C4-aware forks). Stock Zigbee2MQTT
  does not know these devices. Also check for a stale `control4.mjs` in
  Z2M's `external_converters/` directory: the legacy external converter
  is obsolete and overrides the native definition (the image's entrypoint
  disables it automatically).

- **Device not appearing in HA card**: The HA integration discovers
  devices from `zigbee2mqtt/bridge/devices`. Verify the device shows
  as natively supported (model C4-Zigbee) in Z2M, then reload the
  integration.

- **Detection shows "unknown" or wrong type**: Usually self-heals within
  a minute from the device's own telemetry. To force it, run
  `{"c4_detect": true}` manually, or override with the
  `set_device_type` service.

- **A relay-only switch (C4-SW120277) shows a brightness slider**: The
  Zigbee side cannot tell a relay from a dimmer and reports it as a keypad
  dimmer. The integration recognises it as a switch from the model in
  Zigbee2MQTT's device list, or from a `00` answer to the dim query. If the
  model still shows as `C4-Zigbee` there and the unit does not answer, or
  its button settings were saved under another type, run `set_device_type`
  with `device_type: switch` on the device's sensor entity. The Z2M light
  entity for the device
  still exists; use the integration's `switch.<name>_load` entity instead.

- **A dimmer's bottom paddle sends events but does not switch its light
  (C4-APD120)**: Upgrade note. Releases up to v2026.11.29 wrote and
  audited the Bottom button's load behaviour on wire 04, but the
  firmware acts on wire 05, so a dimmer whose wire 05 held another value
  ignored its bottom paddle while `audit_config` reported it in sync.
  After upgrading, run `push_config` on the dimmer once: it now writes
  the Bottom behaviour to wire 05 as well. `audit_config` (and the
  periodic audit sweep) now reads wire 05 and reports these dimmers as a
  firmware mismatch on slot 5; in heal mode the sweep repairs them on
  its own. Stored configs, slot numbers and entities are unchanged.

- **Pairing fails (orange/yellow blinking, then back to solid green,
  unpaired)**: Open permit-join before pressing top 4x, and scope it to
  a strong Zigbee router physically near the device. Unscoped
  permit-join and distant routers both reliably fail. See
  [Step 3](#step-3-pair-with-zigbee2mqtt) for the LED patterns observed
  so far.

- **LED colors not changing**: Make sure you clicked **Save** in the card
  editor. Colors are pushed to the device firmware via `c4.dmx.led`
  commands on save — they persist across power cycles.

- **Some button LEDs look dimmer than others at the same color**:
  Tested by @vemboy200 (observed across a large migrated fleet of dimmers, switches, and keypads): LED brightness was first thought to track load state, but a later side-by-side test points to the individual unit instead. Two C4-APD120 dimmers on firmware 5.1.1, with identical LED colors, dimming settings, and ambient light settings, showed one top LED clearly dimmer than the other while both loads were on. Changing the load level (1% on one, 100% on the other, then the reverse) did not change which LED was dimmer, so load level and wattage don't explain it. This looks like unit-to-unit LED variation or aging. Changing the LED mode (fixed, push/release, or follow load) or color doesn't change it, and there is no known brightness command; the only workaround is to lower the brighter unit's color to match.

  Before concluding you are seeing this limitation, compare the
  button's stored on-state and off-state colors (visible in the card
  editor, or via the `set_led` / `set_slot_led` services): the firmware
  keeps separate colors per state, and a dim stored off-color looks
  identical to this symptom but is fixable by setting both states to
  the same value.

  The LEDs also have no color correction: each color channel runs at
  the value you set, so mixed colors can look slightly different
  between two LEDs on the same device, and `ffffff` (white) tends to look
  greenish rather than white. The dimming described above makes this
  more noticeable: the same mixed color shown on one LED at the dimmer
  level and at the brighter level (the same LED with its light off and
  then on) can look like two slightly different shades. Single-channel
  colors such as `0000ff` (blue) look the most consistent.

- **Buttons don't control the light**: Verify the button's mode is
  set to **Load Control** (not Programmable). The integration uses
  the Z2M light entity for load control.

- **Setting 100% brightness gives 99%**: Tested by @vemboy200 (C4-APD120 and C4-KD120). Zigbee brightness normally stops at 254, but these dimmers go up to 255 and appear to round down, so 254 becomes 99% and 127 (50%) becomes 49%. A Zigbee 3.0 bulb given the same commands reached 50% and 100%. To get the full 100%, tap the top of the switch or turn the light on without a brightness (tested with **Default on level** at 100%).

- **The same "Audit healed" lines keep coming back, or a button press seems to do nothing**: Check whether a second Home Assistant, such as a test one, is running this integration on the same Zigbee2MQTT. If their settings differ, the [config audit](#config-audit-sweep) on each one keeps putting its own settings back on the devices. That was seen by @vemboy200 on three C4-KD120s: the two undid each other's LED colors for hours, and every fix was logged as a success.

  Both also react to every button press. If both have the same toggle action on a button, one press can toggle the light twice (this follows from how it works, it wasn't tested).

  Disable the integration on one of them, under Settings > Devices & services. Setting its audit to **report** mode only stops the audit from writing: that Home Assistant still runs button actions and updates LEDs that track another entity.

- **All Control4 devices restart at the same time**: Tested by @vemboy200
  (C4-APD120, C4-KD120 and C4-SW120277 on an Ember coordinator): every
  device did the LED flash it does after pairing, then came back in its
  previous on/off state. Nothing left the network, and no command was
  sent. Each device reported `c4.dmx.warn 00 0000` when it came back.

  It happened during bursts of Zigbee route errors: the Z2M log showed
  hundreds of `ROUTE_ERROR_MANY_TO_ONE_ROUTE_FAILURE` errors per minute
  from devices all over the house, meaning they couldn't get messages
  back to the coordinator. Bursts that lasted a few minutes caused no
  restarts. In longer bursts, the restarts came about 4 to 20 minutes
  in. This is the device firmware reacting, so there is nothing to
  change in the integration.

  In that report, the bursts were caused by 2.4 GHz interference from
  a single device in the house, and only in one of its operating modes.
  Changing Wi-Fi channels didn't help. If you see route-error bursts,
  watch the error rate in the Z2M log while switching off suspect
  devices one at a time; when the source is switched off, the errors
  stop within about a minute. See
  [zigbee2mqtt-control4#3](https://github.com/bharat/zigbee2mqtt-control4/issues/3)
  for the full investigation.

## Security

### Securing your MQTT broker

Zigbee2MQTT and this integration talk to each other only through your MQTT
broker, and they trust what they read there. Anyone who can publish to the
broker can send Zigbee2MQTT commands to your devices and can forge button
presses, which run whatever actions you bound to those buttons. Treat
publish access to `zigbee2mqtt/#` like access to the switches themselves.

Give every client its own username and password, turn off anonymous
access, and let only the Zigbee2MQTT user and the Home Assistant user
publish under `zigbee2mqtt/#`. With Mosquitto, that looks like this:

```
# mosquitto.conf
allow_anonymous false
password_file /mosquitto/config/passwords
acl_file /mosquitto/config/acl
```

```
# /mosquitto/config/acl
user zigbee2mqtt
topic readwrite zigbee2mqtt/#
topic readwrite homeassistant/#

user homeassistant
topic readwrite zigbee2mqtt/#
topic readwrite homeassistant/#

# Any other client that needs to watch device state gets read-only access.
user dashboard
topic read zigbee2mqtt/#
```

Use your own usernames, and change `zigbee2mqtt` if you set a different
base topic. The `homeassistant/#` lines cover MQTT discovery. Once an ACL
file is in place, a user with no entry in it has no access at all.

The integration also limits what a forged message can do:

- Retained button presses are ignored, so a press left on the broker does
  not fire again when Home Assistant restarts or reconnects.
- Button actions run with the caller's permissions. An action started
  through the `control4_dimmers.press_button` service can only do what the
  user who called it is allowed to do.
- Commands are sent to each device by its Zigbee address (IEEE), not its
  name, so a forged device list that swaps two names does not send
  commands to the wrong device.

These limits reduce the damage; they do not replace broker access
control.

## Services

The integration exposes the following service actions you can call
from automations, scripts, or HA's Developer Tools.

Every service identifies a device by either `entity_id` (any entity
that belongs to the device, such as its sensor anchor or one of its
button event entities) or `ieee_address` (the raw Zigbee address).
Provide exactly one.

Services that change a device's stored configuration or write to its
firmware (`set_device_config`, `set_slot`, `set_device_type`,
`set_led`, `set_slot_led`, `push_config`, `audit_config`,
`send_raw_command`, `snapshot`, `restore`, `delete_snapshot`) are
limited to administrators. `press_button` is open to every user, but
it runs the button's action with that user's permissions: the user
must be allowed to control the button's event entity, and an action
that targets an entity they can't control or calls an admin-only
service is refused. Physical presses are unaffected.

### `control4_dimmers.set_device_config`

Apply a full device configuration in one call. This is the primary
service for scripting per-device setup (for example, migrating many
devices onto Zigbee2MQTT). Omitted fields are left unchanged. When
`slots` is provided it replaces the device's entire slot list, so
include every slot you want to keep. Returns the resulting stored
config (enable "Return response" to capture it).

```yaml
# Configure a keypad end to end (e.g. during a bulk migration)
service: control4_dimmers.set_device_config
data:
  ieee_address: "0x000fff0000ccc001"
  device_type_override: keypad
  faceplate_color: "ffffff"
  slots:
    - slot_id: 1
      name: Lights
      behavior: keypad
      led_mode: fixed
      led_off_color: "ffffff"
      tap_action:
        action: light.toggle
        target:
          entity_id: light.living_room
      led_track_entity_id: light.living_room
    - slot_id: 2
      name: Fan
      behavior: keypad
      led_mode: fixed
      led_off_color: "00ff00"
response_variable: result
```

You can also touch just one device-level field. With `slots` omitted,
the existing slots are left intact:

```yaml
# Recolor just the faceplate, leave slots and type unchanged
service: control4_dimmers.set_device_config
data:
  entity_id: sensor.theater_keypad
  faceplate_color: "0000ff"
```

### `control4_dimmers.set_slot`

Set or replace a single slot without resending every slot. Omitted
slot fields default from the existing slot if one is present, otherwise
from the built-in defaults. If no slot with that `slot_id` exists yet,
it is created. Returns the resulting stored config.

```yaml
# Rename slot 3 and point its tap at a scene, leaving its LED alone
service: control4_dimmers.set_slot
data:
  entity_id: event.theater_keypad_button_3
  slot_id: 3
  name: Movie Night
  tap_action:
    action: scene.turn_on
    target:
      entity_id: scene.movie_night
```

### `control4_dimmers.push_config`

Re-push a device's stored config to firmware and re-run LED tracking,
without changing anything in the store. Use this to resync a device
whose firmware drifted from the stored config.

```yaml
service: control4_dimmers.push_config
data:
  ieee_address: "0x000fff0000ccc001"
```

### `control4_dimmers.audit_config`

Read every stored slot of a device back right now and compare the
stored intent against both Zigbee2MQTT's cached button state and the
device firmware. This is the same pass the periodic audit sweep runs
(see [Config audit sweep](#config-audit-sweep)). The evidence is
logged before any re-push. Pass `mode: report` to read without
re-pushing, which preserves the evidence of a drift so you can inspect
it before healing with `push_config`. Returns the pass summary,
including every mismatched field with its store, cache, and firmware
values and the layer that drifted.

```yaml
service: control4_dimmers.audit_config
data:
  entity_id: sensor.entry_keypad
  mode: report
```

### Snapshot and restore

Four actions let you take a reversible checkpoint of a device's stored
config and put it back later. They are handy for temporary overrides:
darken keypads at night and restore them in the morning, or flip a
panel into a "party" look and roll it back when you are done.

- `control4_dimmers.snapshot` saves the device's current stored config
  under a `name`. It fails if the device has no stored config yet.
- `control4_dimmers.restore` re-applies a named snapshot, persisting it
  and pushing it to firmware just like `push_config`. Pass `delete:
  true` to discard the snapshot after a successful restore.
- `control4_dimmers.list_snapshots` returns the snapshot names saved for
  a device, sorted.
- `control4_dimmers.delete_snapshot` removes a named snapshot (returns
  `deleted: false` if it did not exist).

A Goodnight routine takes a checkpoint, darkens the keypad, and a
Good Morning routine restores it:

```yaml
# Goodnight: snapshot, then dim the keypad LEDs to off-white
- service: control4_dimmers.snapshot
  data:
    ieee_address: "0x000fff0000ccc001"
    name: before_goodnight
- service: control4_dimmers.set_slot_led
  data:
    entity_id: event.theater_keypad_button_1
    led_mode: fixed
    off_color: "050505"
```

```yaml
# Good Morning: restore the keypad and discard the one-shot snapshot
- service: control4_dimmers.restore
  data:
    ieee_address: "0x000fff0000ccc001"
    name: before_goodnight
    delete: true
```

### `control4_dimmers.set_slot_led`

Change a button slot's LED mode and/or colors at runtime. Any field
you omit keeps its current value.

```yaml
# Switch slot 2 to push/release with green on press, red at rest
service: control4_dimmers.set_slot_led
data:
  entity_id: event.entry_keypad_home
  led_mode: push_release
  on_color: "00ff00"
  off_color: "ff0000"
```

```yaml
# Just change the resting color, leave mode and press color alone
service: control4_dimmers.set_slot_led
data:
  entity_id: event.entry_keypad_home
  off_color: "0000ff"
```

```yaml
# Set the slot to a single fixed color
service: control4_dimmers.set_slot_led
data:
  entity_id: event.entry_keypad_home
  led_mode: fixed
  off_color: "ffffff"
```

Color semantics by mode:

- **fixed**: `off_color` is the displayed color (matches the
  chassis editor's single Color picker).
- **push_release**: `on_color` flashes while held, `off_color`
  shows at rest.
- **follow_load**: `on_color` shows while the load is on,
  `off_color` shows while off.

### `control4_dimmers.set_led`

Set a single LED color slot directly (lower-level than
`set_slot_led`). Useful when you only want to change one specific
color without re-publishing the slot config.

```yaml
service: control4_dimmers.set_led
data:
  entity_id: event.entry_keypad_home
  mode: "on"          # or "off"
  color: "#00ff00"
```

### `control4_dimmers.press_button`

Simulate a button press from an automation.

```yaml
service: control4_dimmers.press_button
data:
  entity_id: event.entry_keypad_home
  event_type: pressed    # or single_tap, double_tap, triple_tap, hold
```

### `control4_dimmers.set_device_type`

Override the auto-detected device type. Use this when detection
misclassifies a keypad as a dimmer or vice versa, or to flag a relay-only
wall switch (C4-SW120277) that detection filed as a keypad dimmer.

```yaml
service: control4_dimmers.set_device_type
data:
  entity_id: sensor.entry_keypad
  device_type: keypaddim    # or dimmer, keypad, switch
```

### `control4_dimmers.send_raw_command`

Forward an arbitrary `c4_cmd` string to the device's MQTT topic.
Intended for protocol experimentation from Developer Tools, not
normal use.

```yaml
service: control4_dimmers.send_raw_command
data:
  entity_id: sensor.entry_keypad
  command: "c4.dmx.led 04 05 ff00ff"
```

## How it works

Control4 dimmers split their Zigbee surface across two profiles on
endpoint 1. The standard HA profile carries on/off and dimming via
`genOnOff` (cluster `0x0006`) and `genLevelCtrl` (cluster `0x0008`). LED
colors, button events, and device identification ride on a separate
Control4-specific text protocol on profile `0xC25C` with ASCII payloads.

The stack has two halves:

1. **The Zigbee side** (the
   [zigbee2mqtt-control4](https://github.com/bharat/zigbee2mqtt-control4)
   image): stock zigbee-herdsman already accepts profile `0xC25C` and
   completes the interview for C4 hardware; a zigbee-herdsman-converters
   fork carries the in-tree `control4.ts` device definition (lights,
   actions, LED control, device detection with self-heal), which sends the
   ASCII protocol through the standard `zclCommand` path.
2. **HA Custom Component** (this repo) -- Lovelace card with a visual
   chassis editor, event entities for button automations, and light
   entities for dimmers. Talks to the Zigbee side purely over MQTT.

### Runtime device detection

All newer C4 devices share identical endpoint structures (1, 196, 197) and
the same manufacturer ID, so the type comes from the model name each
device reports about itself:

| Reported model | Type |
|----------------|------|
| C4-APD120, C4-FPD120 | `dimmer` (2 buttons + load) |
| C4-KD120 | `keypaddim` (6 buttons + load) |
| C4-KC120277 | `keypad` (6 buttons, no load) |
| C4-SW120277 | `switch` (2 buttons, on/off load); set by the integration, the Zigbee side reports `keypaddim` |
| C4-V-ROSW120 | `outlet` (1 button); set by the integration |

While the model is not known yet, the answer to a `c4.dmx.dim` query is
used as a guess: `01` is taken as a dimmer, `02` as a keypad dimmer, `00` as
a switch, and no answer as a keypad.

The dim code does not identify the model. Tested by @vemboy200: C4-APD120s
have answered `01`, `02` and `03`, most of them `02` like the C4-KD120, and
some dimmers gave a different answer after a power cut. Only `00` has been
specific to one model so far, the C4-SW120277.

### Config audit sweep

Writes to a slot are verified by reading the slot back (the
`in_sync` / `observed_*` / `last_verified` attributes on each button
event entity). That verification is write-triggered, so a device nothing
writes to is never checked and can drift unnoticed. The audit sweep
closes that gap with a rolling schedule: every N minutes the integration
picks the single device whose stored config has gone the longest without
verification (never-verified devices first) and reads back every one of
its slots. Worst-case staleness is bounded by the interval times the
device count, and the mesh never sees a burst. Reads use the same
pacing and serialization as config pushes (per device, plus one shared
pacing across all devices so writes to several keypads at once do not
flood the mesh), and a device with a config push in flight is skipped
until the next tick.

Each slot is compared three ways:

| Layer | What it is |
|-------|------------|
| store | The integration's persisted intent (what you configured) |
| cache | Zigbee2MQTT's cached `button_N_behavior` / `button_N_led_mode` / LED colors, as last published. The converter consults the cached behavior on every press, so a stale cache misbehaves even when the firmware is right |
| firmware | What the device answers to a read-back query |

A mismatch is logged at WARNING level before anything is re-pushed, one
line per field, in a greppable form:

```
Audit mismatch device=Entry ieee=0x000fff0000caa8e7 slot=1 field=behavior store=toggle_load cache=load_off firmware=load_off layer=both mode=heal
Audit verdict device=Entry ieee=0x000fff0000caa8e7 slot=1 layer=both fields=behavior mode=heal
```

`layer` names where the drift lives: `cache` (firmware is right, Z2M's
cached state is stale), `firmware` (Z2M agrees with the store, the
device does not), or `both`. A value of `absent` means that layer had
no reading for the field: for the cache, the integration has not seen
Zigbee2MQTT publish that key since Home Assistant started (the cache is
observed as a mirror of Z2M's published state, not queried directly).

A slot whose only disagreement is a stale cache, with the firmware
answering the stored value for every such field, is not treated as
drift. The audit's own read-back refreshes Zigbee2MQTT's cached values,
so there is nothing to re-push: the slot counts as verified, nothing is
written to the device, and the only trace is a DEBUG line
(`Audit cache refresh ...`) plus `slots_cache_refreshed` in the
`audit_config` response. This is the normal aftermath of a whole-device
push, which Zigbee2MQTT does not cache. A `cache` mismatch is still
reported when the firmware gave no reading for the field, or when
another field on the slot drifted in the firmware.

`control4_dimmers.restore` reads every restored slot back after the
push, so a restore is confirmed (and re-pushed once if it did not land)
and the cached values are refreshed right away instead of at the next
audit. The log shows how it went: an INFO line for each slot whose
re-push landed, and one line for the device once every slot is done
(INFO when all slots are verified, WARNING naming the slots that are
still out of sync or could not be read back).

In the default **heal** mode a mismatch is re-pushed once and read
again, exactly like the write-triggered loop; a mismatch that survives
is logged as an ERROR. In **report** mode nothing is re-pushed. Both the
interval (default 10 minutes, 0 disables) and the mode are set from the
integration's **Configure** dialog in Settings > Devices & services.

Coverage is visible at a glance on the diagnostic sensor
`sensor.config_audit_never_verified`: its state is the number of devices
that have not had every slot verified since Home Assistant started, and
its attributes list those devices, the stalest verified device and its
age in minutes, any slots currently out of sync, and the next device the
sweep will pick. Each button event entity also reports `verified_by`
(`write` or `audit`) and `diverged_layer` from its last verification.
Verification state is in memory only, so after a restart every device
starts as never verified and the sweep works through them in order.

## Development

```bash
# Run the HA integration dev environment (MQTT broker + simulator + HA)
scripts/develop

# Run Python tests for the custom component
python -m pytest tests/
```

The Zigbee-side code (device definition, protocol library, Docker image)
lives in its own repos: see
[zigbee2mqtt-control4](https://github.com/bharat/zigbee2mqtt-control4)
and the fork branches it builds from.

## Roadmap

See [PLAN.md](PLAN.md) for the full project arc.

- [x] HA custom component with event entities and light entities
- [x] Keypad configuration frontend (visual 6-slot chassis editor)
- [x] Zigbee side moved to in-tree native support (fork image; see
      [zigbee2mqtt-control4](https://github.com/bharat/zigbee2mqtt-control4))
- [x] Upstream the herdsman changes (profile whitelist and interview
      quirk, in zigbee-herdsman since 10.10.0)
- [ ] Upstream the converters device definition
- [ ] Complete device support (telemetry sensors, dimming tables)

## Credits

- **pstuart** -- Original SmartThings C4 driver that proved standard
  Zigbee commands work (2014)
- **ArcadeMachinist** -- Decoded the C4 keypad protocol and identified the
  EZSP adapter requirement (2022)
- **iankberry** -- Hubitat port confirming continued compatibility
- **samtherecordman** -- Z2M issue #160 pioneer work with
  `disableDefaultResponse` discovery
- **Koenkk** -- Zigbee2MQTT / zigbee-herdsman

## License

MIT
