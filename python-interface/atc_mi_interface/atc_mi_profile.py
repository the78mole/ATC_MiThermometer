#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#############################################################################
# atc_mi_profile.py
#############################################################################

"""Export a device configuration to JSON and apply it to other devices.

Intended for rolling out several thermometers with identical settings:
configure one device, export it, then apply the profile to the rest.

Settings are stored by meaning, not as raw configuration bytes, because
the same bit means different things on different hardware and firmware.
On DEVICE_LYWSD03MMC, cfg.flg bit 3 is the clock while on
DEVICE_LYWSD02MMC it is the battery display, and cfg.temp_offset stops
being a temperature offset from firmware 0x47 onwards (see _cfg_t in
src/app.h). A profile therefore records the hardware id and firmware
version it came from, and applying it to a different hardware id is
refused unless --force is given.

Fields that identify the device itself - the hardware version byte and
the firmware version - are never written back.
"""

import argparse
import asyncio
import json
import struct
import sys

from bleak import BleakClient, BleakScanner

from .__version__ import __version__

# Measured on a LYWSD03MMC: a connection that succeeds is established in
# 2..6 s and a reply arrives in ~0.1 s. Anything slower is a failed
# attempt that is better retried than waited out, so these are kept
# short to cycle through retries quickly.
BC_TIMEOUT = 20.0
SCAN_TIMEOUT = 8.0
REQUEST_TIMEOUT = 10.0

NOTIFY_UUID = "00001f10-0000-1000-8000-00805f9b34fb"
CHARACTERISTIC_UUID = "00001f1f-0000-1000-8000-00805f9b34fb"

CMD_ID_DNAME = 0x01  # Get/Set device name
CMD_ID_CFG = 0x55  # Get/set device config

PROFILE_VERSION = 1

# Hardware ids with an LCD, which use a different advertising-type menu
# (the "hwver_id <= 15 || 30..33 || 38 || 52" test in TelinkMiFlasher.html)
LCD_HWVER_IDS = frozenset(range(16)) | {30, 31, 32, 33, 38, 52}

# Hardware ids that are the same device in different board revisions, and
# therefore interpret the configuration bits identically. A profile may be
# applied across ids within one family, but not between families.
#
# TelinkMiFlasher.html groups these explicitly - see its "LYWSD03MMC" test
# combining ids 0/3/4/5/10/14 - and its hw_version_str table names all six
# LYWSD03MMC (revisions B1.4, B1.9, B1.6, B1.7|B2.0, B1.5, B1.6/B1.1).
HWVER_FAMILIES = {
    "LYWSD03MMC": frozenset({0, 3, 4, 5, 10, 14}),
    "MHO-C401": frozenset({1, 8}),
    "CGG1-M": frozenset({2, 7}),
    "MJWSD05MMC": frozenset({9, 12}),
}


def hwver_family(hwver_id):
    """Name of the device family, or the bare id if it stands alone."""
    for name, ids in HWVER_FAMILIES.items():
        if hwver_id in ids:
            return name
    return "hwver_id %d" % hwver_id


ADV_TYPES = {
    0: "ATC1441",
    1: "PVVX",
    2: "MIJIA",
    3: "BTHome_v2",
}

# cfg.flg bits, valid for hardware that is neither MJWSD05MMC nor LYWSD02MMC
FLG_BITS = [
    ("comfort_smiley", 0x04),
    ("show_clock", 0x08),
    ("fahrenheit", 0x10),
    ("show_battery", 0x20),
    ("tx_measures", 0x40),
    ("lp_measures", 0x80),
]

# cfg.flg2 bits above the smiley field
FLG2_BITS = [
    ("adv_crypto", 0x08),
    ("adv_flags", 0x10),
    ("bt5phy", 0x20),
    ("longrange", 0x40),
    ("screen_off", 0x80),
]


class ProfileError(Exception):
    """The profile cannot be read, or does not fit the target device."""


class Config:
    """The device configuration block (command 0x55)."""

    def __init__(self, data: bytes):
        if not data or data[0] != CMD_ID_CFG:
            raise ProfileError("not a config response: %s" % data[:1].hex())
        length = len(data) - 1
        if length < 9:
            raise ProfileError("config response too short (%d bytes)" % length)
        self.ver = data[1]
        self.flg = data[2]
        self.flg2 = data[3]
        self.temp_offset = struct.unpack_from("<b", data, 4)[0]
        self.humi_offset = struct.unpack_from("<b", data, 5)[0]
        self.advertising_interval = data[6]
        self.measure_interval = data[7]
        self.rf_tx_power = data[8]
        self.connect_latency = data[9]
        self.lcd_tint = data[10] if length >= 10 else 55
        self.hver = None
        if length >= 11:
            self.hver = data[11] & 0x87 if self.ver < 0x36 else data[11]
        self.av_meas_mem = data[12] if length >= 12 else 0

    @property
    def version_str(self) -> str:
        return "%d.%d" % (self.ver >> 4, self.ver & 0x0F)

    @property
    def hwver_id(self) -> int:
        if self.ver < 0x48:
            hwver_id = (self.hver or 0) & 0x0F
            if hwver_id == 0x0F:
                hwver_id = 16 + (self.lcd_tint & 0x7F)
            return hwver_id
        return self.hver or 0

    def to_bytes(self) -> bytes:
        payload = bytes([
            CMD_ID_CFG,
            self.flg & 0xFF,
            self.flg2 & 0xFF,
            self.temp_offset & 0xFF,
            self.humi_offset & 0xFF,
            self.advertising_interval & 0xFF,
            self.measure_interval & 0xFF,
            self.rf_tx_power & 0xFF,
            self.connect_latency & 0xFF,
            self.lcd_tint & 0xFF,
        ])
        if self.ver >= 0x20 and self.hver is not None:
            payload += bytes([self.hver & 0xFF, self.av_meas_mem & 0xFF])
        return payload


def adv_type_name(cfg: Config) -> str:
    """Name of the currently selected advertising type.

    Slot 3 only means BTHome v2 from firmware 0x45 on LCD hardware; before
    that it was BTHome v1 or "All". On non-LCD hardware BTHome v2 was slot
    0 until firmware 0x48 and slot 3 afterwards.
    """
    slot = cfg.flg & 3
    if cfg.hwver_id in LCD_HWVER_IDS:
        if slot == 3:
            if cfg.ver >= 0x45:
                return "BTHome_v2"
            return "BTHome_v1" if cfg.ver >= 0x37 else "All"
        return ADV_TYPES[slot]
    if cfg.ver < 0x48:
        return {0: "BTHome_v2", 1: "PVVX", 2: "MIJIA", 3: "BTHome_v1"}[slot]
    return ADV_TYPES[slot]


def adv_type_slot(name: str, cfg: Config) -> int:
    """The cfg.flg low-2-bit value that selects `name` on this device."""
    if name == "BTHome_v2":
        if cfg.hwver_id in LCD_HWVER_IDS:
            if cfg.ver < 0x45:
                raise ProfileError(
                    "firmware %s does not support BTHome v2" % cfg.version_str)
            return 3
        return 0 if cfg.ver < 0x48 else 3
    for slot, slot_name in ADV_TYPES.items():
        if slot_name == name:
            if name == "BTHome_v2":
                continue
            return slot
    raise ProfileError("unknown advertising type %r" % name)


def config_to_profile(cfg: Config, name: str = None) -> dict:
    """Build the JSON-serialisable profile of a device configuration."""
    settings = {
        "advertising_type": adv_type_name(cfg),
        "smiley": cfg.flg2 & 7,
        "advertising_interval_ms": round(cfg.advertising_interval * 62.5),
        "measure_interval": cfg.measure_interval,
        "rf_tx_power": cfg.rf_tx_power,
        "connect_latency_ms": (cfg.connect_latency + 1) * 20,
        "lcd_refresh_s": round(cfg.lcd_tint * 0.05, 2),
        "averaging_measurements": cfg.av_meas_mem,
    }
    for key, mask in FLG_BITS:
        settings[key] = bool(cfg.flg & mask)
    for key, mask in FLG2_BITS:
        settings[key] = bool(cfg.flg2 & mask)
    # Only meaningful as offsets before firmware 0x47; later the same two
    # bytes carry the advertising delay and event counter instead.
    if cfg.ver < 0x47:
        settings["temp_offset"] = cfg.temp_offset
        settings["humi_offset"] = cfg.humi_offset

    profile = {
        "profile_version": PROFILE_VERSION,
        "source": {
            "firmware": cfg.version_str,
            "firmware_id": cfg.ver,
            "hwver_id": cfg.hwver_id,
        },
        "settings": settings,
    }
    if name:
        profile["source"]["name"] = name
    return profile


def apply_profile(profile: dict, cfg: Config, force: bool = False) -> list:
    """Overlay a profile onto `cfg` in place. Returns a list of changes."""
    if profile.get("profile_version") != PROFILE_VERSION:
        raise ProfileError(
            "unsupported profile_version %r" % profile.get("profile_version"))
    source = profile.get("source", {})
    settings = profile.get("settings")
    if not isinstance(settings, dict):
        raise ProfileError("profile has no 'settings' object")

    src_hw = source.get("hwver_id")
    if (src_hw is not None
            and hwver_family(src_hw) != hwver_family(cfg.hwver_id)
            and not force):
        raise ProfileError(
            "profile is from %s (hwver_id %s) but this device is %s "
            "(hwver_id %s); configuration bits differ between device types "
            "(use --force to apply anyway)" % (
                hwver_family(src_hw), src_hw,
                hwver_family(cfg.hwver_id), cfg.hwver_id))
    src_fw = source.get("firmware_id")
    if (src_fw is not None and (src_fw < 0x47) != (cfg.ver < 0x47)
            and not force):
        raise ProfileError(
            "profile is from firmware 0x%02x but this device runs 0x%02x; "
            "the offset fields changed meaning at 0x47 "
            "(use --force to apply anyway)" % (src_fw, cfg.ver))

    changes = []

    def note(field, old, new):
        if old != new:
            changes.append("%s: %s -> %s" % (field, old, new))

    if "advertising_type" in settings:
        old = adv_type_name(cfg)
        slot = adv_type_slot(settings["advertising_type"], cfg)
        cfg.flg = (cfg.flg & ~0x03) | slot
        note("advertising_type", old, adv_type_name(cfg))
    if "smiley" in settings:
        old = cfg.flg2 & 7
        cfg.flg2 = (cfg.flg2 & ~0x07) | (int(settings["smiley"]) & 7)
        note("smiley", old, cfg.flg2 & 7)
    for key, mask in FLG_BITS:
        if key in settings:
            old = bool(cfg.flg & mask)
            cfg.flg = (cfg.flg | mask) if settings[key] else (cfg.flg & ~mask)
            note(key, old, bool(cfg.flg & mask))
    for key, mask in FLG2_BITS:
        if key in settings:
            old = bool(cfg.flg2 & mask)
            cfg.flg2 = (cfg.flg2 | mask) if settings[key] else (cfg.flg2 & ~mask)
            note(key, old, bool(cfg.flg2 & mask))

    if "advertising_interval_ms" in settings:
        old = round(cfg.advertising_interval * 62.5)
        value = round(settings["advertising_interval_ms"] / 62.5)
        cfg.advertising_interval = max(1, min(160, value))
        note("advertising_interval_ms", old,
             round(cfg.advertising_interval * 62.5))
    if "measure_interval" in settings:
        old = cfg.measure_interval
        cfg.measure_interval = max(1, min(25, int(settings["measure_interval"])))
        note("measure_interval", old, cfg.measure_interval)
    if "rf_tx_power" in settings:
        old = cfg.rf_tx_power
        cfg.rf_tx_power = int(settings["rf_tx_power"]) & 0xFF
        note("rf_tx_power", old, cfg.rf_tx_power)
    if "connect_latency_ms" in settings:
        old = (cfg.connect_latency + 1) * 20
        value = round(settings["connect_latency_ms"] / 20) - 1
        cfg.connect_latency = max(0, min(49 if cfg.ver > 0x40 else 200, value))
        note("connect_latency_ms", old, (cfg.connect_latency + 1) * 20)
    if "lcd_refresh_s" in settings:
        old = round(cfg.lcd_tint * 0.05, 2)
        cfg.lcd_tint = max(10, min(255, round(settings["lcd_refresh_s"] / 0.05)))
        note("lcd_refresh_s", old, round(cfg.lcd_tint * 0.05, 2))
    if "averaging_measurements" in settings and cfg.ver >= 0x20:
        old = cfg.av_meas_mem
        cfg.av_meas_mem = int(settings["averaging_measurements"]) & 0xFF
        note("averaging_measurements", old, cfg.av_meas_mem)
    if cfg.ver < 0x47:
        for key, attr in (("temp_offset", "temp_offset"),
                          ("humi_offset", "humi_offset")):
            if key in settings:
                old = getattr(cfg, attr)
                setattr(cfg, attr, max(-127, min(127, int(settings[key]))))
                note(key, old, getattr(cfg, attr))

    return changes


class ConfigConnection:
    """Send a command and wait for the device's notification reply."""

    def __init__(self, client):
        self.client = client
        self._pending = None

    async def start(self):
        await self.client.start_notify(CHARACTERISTIC_UUID, self._on_notify)

    async def stop(self):
        if self.client.is_connected:
            await self.client.stop_notify(CHARACTERISTIC_UUID)

    def _on_notify(self, _handle, data):
        if self._pending and not self._pending.done():
            self._pending.set_result(bytes(data))

    async def request(self, payload: bytes) -> bytes:
        self._pending = asyncio.get_running_loop().create_future()
        try:
            # Write with response, as atc_mi_config does. Measured on a
            # LYWSD03MMC: with response=True the notification arrives in
            # ~0.1 s, with response=False it takes 15 s or never comes,
            # even though the characteristic only advertises the
            # write-without-response property.
            await self.client.write_gatt_char(
                CHARACTERISTIC_UUID, payload, response=True)
            return await asyncio.wait_for(self._pending, REQUEST_TIMEOUT)
        finally:
            self._pending = None

    async def get_config(self) -> Config:
        return Config(await self.request(bytes([CMD_ID_CFG])))

    async def set_config(self, cfg: Config) -> Config:
        # The firmware writes the block to flash itself, so there is no
        # separate save command.
        return Config(await self.request(cfg.to_bytes()))

    async def set_name(self, name: str):
        encoded = name.encode("utf-8")
        if not 1 <= len(encoded) <= 18:
            raise ProfileError("name must encode to 1..18 UTF-8 bytes")
        await self.client.write_gatt_char(
            CHARACTERISTIC_UUID, bytes([CMD_ID_DNAME]) + encoded,
            response=True)


async def connect(address: str, verbosity: bool = False):
    """Connect to `address` once.

    Connections to these devices frequently time out: the default 2.5 s
    advertising interval and 1 s connection latency make establishing a
    link slow, and more so with many BLE devices nearby. Lowering
    connect_latency_ms in a profile makes this markedly more reliable.

    A full scan is used rather than an early-exit lookup by address,
    which proved unreliable on BlueZ.
    """
    devices = await BleakScanner.discover(timeout=SCAN_TIMEOUT)
    device = next(
        (d for d in devices if d.address.upper() == address.upper()), None)
    if device is None:
        raise OSError("device not advertising")
    client = BleakClient(device, timeout=BC_TIMEOUT)
    await client.connect()
    if verbosity:
        print("Connected")
    return client


async def run_once(args: argparse.Namespace, profile: dict):
    """One full attempt: connect, exchange, disconnect."""
    client = await connect(args.address, args.verbosity)
    try:
        connection = ConfigConnection(client)
        await connection.start()
        try:
            cfg = await connection.get_config()
            print("Device %s: firmware %s, hwver_id %d" % (
                args.address, cfg.version_str, cfg.hwver_id))

            if args.export:
                output = config_to_profile(cfg)
                output["source"]["mac"] = args.address
                with open(args.export, "w", encoding="utf-8") as file:
                    json.dump(output, file, indent=2, sort_keys=True)
                    file.write("\n")
                print("Profile written to %s" % args.export)
                return True

            changes = apply_profile(profile, cfg, args.force)
            if not changes:
                print("Configuration already matches the profile")
            else:
                for change in changes:
                    print("  %s" % change)
                written = await connection.set_config(cfg)
                print("Configuration written (flg=0x%02x flg2=0x%02x)" % (
                    written.flg, written.flg2))

            if args.name:
                name = args.name.replace(
                    "{mac6}", args.address.replace(":", "")[-6:])
                await connection.set_name(name)
                print("Device name set to %r" % name)
            return True
        finally:
            await connection.stop()
    finally:
        # Always disconnect: a connected device stops advertising and
        # becomes invisible to every later scan.
        if client.is_connected:
            await client.disconnect()


async def atc_mi_profile(args: argparse.Namespace):
    """Export or apply a profile. Returns True on success.

    The whole exchange is retried, not just the connection: with many BLE
    devices nearby a link is often established but the first request then
    goes unanswered, and retrying the connection alone would not recover.
    """
    profile = None
    if args.apply:
        with open(args.apply, encoding="utf-8") as file:
            profile = json.load(file)

    last_error = None
    for attempt in range(1, args.attempts + 1):
        try:
            return await run_once(args, profile)
        except ProfileError:
            raise  # a mismatched profile will not fix itself by retrying
        except Exception as exception:
            last_error = exception
            if args.verbosity or attempt == 1:
                print("Attempt %d/%d: %s" % (
                    attempt, args.attempts, type(exception).__name__))
            if attempt < args.attempts:
                await asyncio.sleep(2.0)
    raise OSError("no attempt succeeded after %d tries (last: %s)" % (
        args.attempts, type(last_error).__name__))


def main():
    parser = argparse.ArgumentParser(
        prog='atc_mi_profile',
        epilog='Xiaomi Mijia Thermometer - Export/apply a JSON configuration')
    config_group = parser.add_mutually_exclusive_group(required=True)
    config_group.add_argument(
        '-V',
        "--version",
        dest='version',
        action='store_true',
        help="Print version and exit")
    config_group.add_argument(
        '-m',
        '--mac',
        dest='address',
        action="store",
        help='Device MAC Address (required). Example: -m A4:C1:38:AA:BB:CC')
    action_group = parser.add_mutually_exclusive_group()
    action_group.add_argument(
        '-e',
        "--export",
        dest='export',
        metavar='FILE',
        action='store',
        help="Read the device configuration and write it to FILE as JSON")
    action_group.add_argument(
        '-a',
        "--apply",
        dest='apply',
        metavar='FILE',
        action='store',
        help="Apply the JSON profile in FILE to the device")
    parser.add_argument(
        '-n',
        "--name",
        dest='name',
        action='store',
        help='Also set the device name; "{mac6}" is replaced by the last '
             'three address bytes, e.g. -n "ATC_{mac6}"')
    parser.add_argument(
        '-f',
        "--force",
        dest='force',
        action='store_true',
        help="Apply even if the profile comes from different hardware or an"
             " incompatible firmware version")
    parser.add_argument(
        '-t',
        "--attempts",
        dest='attempts',
        type=int,
        default=20,
        help="Max number of attempts to connect the device (default=20)")
    parser.add_argument(
        '-v',
        "--verbosity",
        dest='verbosity',
        action='store_true',
        help="Print more information")

    args = parser.parse_args()
    if args.version:
        print(f'atc_mi_profile version {__version__}')
        sys.exit(0)
    if not args.export and not args.apply:
        parser.error("either --export or --apply is required")
    try:
        ret = asyncio.run(atc_mi_profile(args))
    except KeyboardInterrupt:
        print('\nInterrupted')
        sys.exit(2)
    except (ProfileError, OSError, json.JSONDecodeError) as exception:
        # TimeoutError is an OSError subclass and carries no message
        print('Error: %s%s' % (
            type(exception).__name__,
            ': %s' % exception if str(exception) else ''))
        sys.exit(1)
    if ret is False:
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
