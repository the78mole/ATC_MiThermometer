#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#############################################################################
# atc_mi_ota.py
#############################################################################

"""Telink BLE OTA firmware update.

Python port of the OTA part of TelinkMiFlasher.html (updateBegin,
sendOTAblock, sendLastOTA). The wire protocol is unchanged:

  - "00 FF" then "01 FF" switch the device into OTA mode
  - each data packet is 20 bytes: little-endian block index, 16 firmware
    bytes, and a little-endian CRC-16/MODBUS over the preceding 18
  - "02 FF" plus the last index and its complement ends the transfer

Two behaviours differ from the browser and are commented at their call
sites: BlueZ buffers write-without-response locally and therefore needs an
explicit liveness check, and a disconnect right after the final packet is
success (the device reboots into the new firmware), not an error.
"""

import asyncio
import argparse
import struct
import sys
import zlib

from bleak import BleakClient, BleakScanner

from .__version__ import __version__

BC_TIMEOUT = 40.0
SCAN_TIMEOUT = 15.0

# A single packet write must not be able to stall the whole update.
# Observed over a Raspberry Pi's adapter: one write blocked indefinitely
# at 98 % of the transfer and the process sat there for 32 minutes. A
# live link completes a write in milliseconds; if it does not, the link
# is gone and only retrying the attempt helps.
WRITE_TIMEOUT = 5.0

# Upper bound for one transfer. A local adapter needs ~15 s for the 5397
# packets of a full image and a slow link a few minutes, so anything
# beyond this is a stalled attempt rather than a slow one.
TRANSFER_TIMEOUT = 300.0

OTA_SERVICE_UUID = "00010203-0405-0607-0809-0a0b0c0d1912"
OTA_CHAR_UUID = "00010203-0405-0607-0809-0a0b0c0d2b12"

# Custom-firmware configuration characteristic, used to read back the
# running firmware version after an update
CONFIG_CHAR_UUID = "00001f1f-0000-1000-8000-00805f9b34fb"
CMD_ID_CFG = 0x55

# Seconds to wait for the device to reboot into the new firmware before
# reading its version back
REBOOT_DELAY = 12.0

# Waiting for the configuration reply notification
REQUEST_TIMEOUT = 12.0

# Status byte read back from OTA_CHAR_UUID
OTA_STATUS = {
    0: "success",
    1: "lost one or more packets",
    2: "CRC error in data",
    3: "error writing data to flash",
    4: "lost last one or more packets",
    5: "timeout",
    6: "firmware CRC check failed",
}


class InvalidFirmware(ValueError):
    """The file is not a usable Telink OTA image."""


class OtaError(Exception):
    """The device reported a failure or dropped out mid-transfer."""


def telink_crc32(data: bytes) -> int:
    """CRC32 as computed by the web flasher.

    Same polynomial and init value as zlib.crc32, but the flasher omits
    the standard final XOR with 0xFFFFFFFF, so the result is the bitwise
    complement of the usual CRC32.
    """
    return (zlib.crc32(data) ^ 0xFFFFFFFF) & 0xFFFFFFFF


def validate_firmware(data: bytes) -> int:
    """Validate a Telink OTA image and return its declared size in bytes.

    The size includes the trailing CRC32 and can be smaller than the file;
    only the first `size` bytes belong to the image.
    """
    if len(data) < 1024:
        raise InvalidFirmware("file too small (%d bytes)" % len(data))

    if struct.unpack_from("<I", data, 0)[0] == 0x0BEEF11E:
        raise InvalidFirmware(
            "this is a Zigbee OTA container, not a BLE Telink OTA image")

    magic = struct.unpack_from("<I", data, 0x08)[0]
    if magic != 0x544C4E4B:  # "TLNK" as a little-endian u32
        raise InvalidFirmware(
            "missing 'TLNK' marker at offset 8 (found 0x%08x)" % magic)

    size = struct.unpack_from("<I", data, 0x18)[0]
    if (size & 0x0F) != 4:
        raise InvalidFirmware(
            "declared size 0x%x is not of the form 16n+4" % size)
    if size > len(data):
        raise InvalidFirmware(
            "declared size 0x%x exceeds file size 0x%x" % (size, len(data)))

    stored = struct.unpack_from("<I", data, size - 4)[0]
    computed = telink_crc32(data[:size - 4])
    if stored != computed:
        raise InvalidFirmware(
            "CRC32 mismatch: image stores 0x%08x, computed 0x%08x" % (
                stored, computed))

    return size


def crc16_modbus(data: bytes) -> int:
    """CRC-16/MODBUS (poly 0xA001, init 0xFFFF), one per OTA packet."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            odd = crc & 1
            crc >>= 1
            if odd:
                crc ^= 0xA001
    return crc


def build_packets(firmware: bytes) -> list:
    """Split the image into the 20-byte packets sent to the device.

    The image is first padded with 0xFF to a multiple of 16 bytes, as the
    web flasher does.
    """
    padded = firmware + b"\xff" * ((-len(firmware)) % 16)
    packets = []
    for index in range(len(padded) // 16):
        body = struct.pack("<H", index) + padded[index * 16:index * 16 + 16]
        packets.append(body + struct.pack("<H", crc16_modbus(body)))
    return packets


async def read_ota_status(client, char):
    """Read the device status byte, or None if it could not be read."""
    try:
        value = await asyncio.wait_for(
            client.read_gatt_char(char), WRITE_TIMEOUT)
    except Exception:
        return None
    return value[0] if value else None


class _ConfigReply:
    """Collects one notification. A plain object, so it stays a real
    callable no matter which interpreter calls it."""

    def __init__(self):
        self.future = asyncio.get_event_loop().create_future()

    def __call__(self, _characteristic, data):
        if not self.future.done():
            self.future.set_result(bytes(data))


async def read_firmware_version(address, attempts=6, verbosity=False):
    """Return the running custom-firmware version as (major, minor).

    Returns None if the device cannot be reached, or runs a firmware
    without the custom configuration characteristic - the original
    Xiaomi firmware, for instance, before the first update.
    """
    for attempt in range(1, attempts + 1):
        client = None
        try:
            devices = await BleakScanner.discover(timeout=SCAN_TIMEOUT)
            device = next(
                (d for d in devices if d.address.upper() == address.upper()),
                None)
            if device is None:
                continue
            client = BleakClient(device, timeout=BC_TIMEOUT)
            await client.connect()
            if client.services.get_characteristic(CONFIG_CHAR_UUID) is None:
                return None  # no custom firmware, nothing to compare
            reply = _ConfigReply()
            await client.start_notify(CONFIG_CHAR_UUID, reply)
            # write-with-response: the reply then arrives in ~0.1 s,
            # without it in 15 s or not at all
            await client.write_gatt_char(
                CONFIG_CHAR_UUID, bytes([CMD_ID_CFG]), response=True)
            raw = await asyncio.wait_for(reply.future, REQUEST_TIMEOUT)
            if len(raw) > 1:
                return (raw[1] >> 4, raw[1] & 0x0F)
            return None
        except Exception as exception:
            if verbosity:
                print("  version read attempt %d: %s" % (
                    attempt, type(exception).__name__))
        finally:
            # Never leave the link open: a connected device stops
            # advertising and then no scan can find it again.
            if client is not None and client.is_connected:
                try:
                    await client.disconnect()
                except Exception:
                    pass
        await asyncio.sleep(2.0)
    return None


async def flash_once(args: argparse.Namespace, packets: list):
    """One full attempt: find the device, transfer, disconnect."""
    total = len(packets)

    # Resolve the device once and reuse it. The device leaves OTA mode if
    # the transfer stalls (bls_ota_setTimeout, 16 s, in src/ble.c), so
    # re-scanning between the handshake and the data stream would consume
    # most of that window and the transfer would time out part-way.
    devices = await BleakScanner.discover(timeout=SCAN_TIMEOUT)
    device = next(
        (d for d in devices if d.address.upper() == args.address.upper()),
        None)
    if device is None:
        raise OtaError("device %s not advertising" % args.address)

    client = BleakClient(device, timeout=BC_TIMEOUT)
    await client.connect()
    try:
        if args.verbosity:
            print("Connected: %s" % client.is_connected)
        char = client.services.get_characteristic(OTA_CHAR_UUID)
        if char is None:
            raise OtaError(
                "no Telink OTA characteristic (%s) - is OTA supported?"
                % OTA_CHAR_UUID)

        await asyncio.sleep(0.5)
        await asyncio.wait_for(
            client.write_gatt_char(char, b"\x00\xff", response=False),
            WRITE_TIMEOUT)
        await asyncio.wait_for(
            client.write_gatt_char(char, b"\x01\xff", response=False),
            WRITE_TIMEOUT)
        await asyncio.sleep(0.3)

        # Some devices reset the link when entering OTA mode. Rejoin at
        # once; the cached device object keeps this inside the OTA window.
        if not client.is_connected:
            if args.verbosity:
                print("Device reset the link, reconnecting into OTA mode")
            client = BleakClient(device, timeout=BC_TIMEOUT)
            await client.connect()
            char = client.services.get_characteristic(OTA_CHAR_UUID)
            if char is None:
                raise OtaError("OTA characteristic vanished after reconnect")

        deadline = asyncio.get_running_loop().time() + TRANSFER_TIMEOUT
        for index, packet in enumerate(packets):
            # BlueZ accepts write-without-response into a local queue even
            # after the peer is gone, which would fake a complete transfer.
            if not client.is_connected:
                raise OtaError("device disconnected after %d of %d packets"
                               % (index, total))
            if asyncio.get_running_loop().time() > deadline:
                raise OtaError(
                    "transfer stalled: only %d of %d packets in %.0f s"
                    % (index, total, TRANSFER_TIMEOUT))
            try:
                await asyncio.wait_for(
                    client.write_gatt_char(char, packet, response=False),
                    WRITE_TIMEOUT)
            except asyncio.TimeoutError:
                raise OtaError(
                    "write blocked for %.0f s at packet %d of %d"
                    % (WRITE_TIMEOUT, index, total))
            if args.poll and (index + 1) % 8 == 0:
                status = await read_ota_status(client, char)
                if status:
                    raise OtaError("device reported: %s"
                                   % OTA_STATUS.get(status, status))
            if not args.quiet and (index + 1) % 100 == 0:
                print("\r  %d/%d packets (%d%%)" % (
                    index + 1, total, (index + 1) * 100 // total),
                    end="", flush=True)

        last = total - 1
        await asyncio.wait_for(
            client.write_gatt_char(
                char,
                b"\x02\xff" + struct.pack("<HH", last, (~last) & 0xFFFF),
                response=False),
            WRITE_TIMEOUT)
        await asyncio.sleep(0.5)

        # On success the device reboots into the new firmware, so losing
        # the link here is the expected outcome. Only a device that is
        # still connected can tell us something went wrong.
        if client.is_connected:
            status = await read_ota_status(client, char)
            if status:
                raise OtaError("device reported: %s"
                               % OTA_STATUS.get(status, status))
    finally:
        if client.is_connected:
            await client.disconnect()

    if not args.quiet:
        print("\r  %d/%d packets (100%%)" % (total, total))
    print("All %d packets sent." % total)
    return True


async def atc_mi_ota(args: argparse.Namespace):
    """Run the OTA update described by `args`. Returns True on success.

    The attempt is repeated on failure: with many BLE devices nearby a
    link is often not established at all, or drops during the transfer.
    Retrying is safe because the device keeps running its current
    firmware until a complete, CRC-correct image has been received.
    """
    with open(args.firmware, "rb") as file:
        data = file.read()
    size = validate_firmware(data)
    packets = build_packets(data[:size])
    print("Firmware %s: %d bytes, %d packets" % (
        args.firmware, size, len(packets)))

    if not args.yes:
        print("This overwrites the firmware of %s over Bluetooth." %
              args.address)
        if input("Proceed? [y/N] ").strip().lower() != "y":
            print("Aborted.")
            return False

    # Read the running version first, so the update can be confirmed
    # afterwards. Sending every packet proves nothing: a device that
    # discards the image reports no error, it simply keeps running what
    # it had, which is exactly what a lost packet looks like.
    before = None
    if args.verify:
        before = await read_firmware_version(args.address, 3, args.verbosity)
        print("Firmware before: %s" % (
            "%d.%d" % before if before else "unknown (no custom firmware?)"))

    last_error = None
    sent = False
    for attempt in range(1, args.attempts + 1):
        try:
            sent = await flash_once(args, packets)
            break
        except Exception as exception:
            last_error = exception
            print("Attempt %d/%d failed: %s%s" % (
                attempt, args.attempts, type(exception).__name__,
                ': %s' % exception if str(exception) else ''))
            if attempt < args.attempts:
                await asyncio.sleep(3.0)
    if not sent:
        raise OtaError("no attempt succeeded after %d tries (last: %s)" % (
            args.attempts, type(last_error).__name__))

    if not args.verify:
        print("Update sent. Verification skipped (--no-verify).")
        return True

    print("Waiting %.0f s for the device to reboot..." % REBOOT_DELAY)
    await asyncio.sleep(REBOOT_DELAY)
    after = await read_firmware_version(args.address, 6, args.verbosity)
    if after is None:
        raise OtaError(
            "cannot read the version back - the update may or may not have"
            " been applied; check the device before retrying")
    print("Firmware after : %d.%d" % after)
    if before is not None and after == before:
        raise OtaError(
            "device still runs %d.%d: the image was sent but not applied"
            " (re-flashing the same version looks identical - use"
            " --no-verify if that is what you intended)" % after)
    print("Update confirmed: the device now runs %d.%d." % after)
    return True


def main():
    parser = argparse.ArgumentParser(
        prog='atc_mi_ota',
        epilog='Xiaomi Mijia Thermometer - OTA firmware update')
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
    parser.add_argument(
        '-f',
        "--firmware",
        dest='firmware',
        action='store',
        help="Telink OTA firmware file (e.g. bin/ATC_v58.bin)")
    parser.add_argument(
        '-y',
        "--yes",
        dest='yes',
        action='store_true',
        help="Do not ask for confirmation before writing")
    parser.add_argument(
        '-p',
        "--poll",
        dest='poll',
        action='store_true',
        help="Read the status byte every 8 packets, like the web flasher."
             " Over BlueZ these mid-transfer reads often drop the link;"
             " the device checks the firmware CRC at the end regardless")
    parser.add_argument(
        '-t',
        "--attempts",
        dest='attempts',
        type=int,
        default=10,
        help="Max number of attempts to update the device (default=10)")
    parser.add_argument(
        "--no-verify",
        dest='verify',
        action='store_false',
        help="Do not read the firmware version back afterwards. Sending"
             " every packet is not proof: a device that discards the image"
             " reports nothing and keeps running its old firmware")
    parser.add_argument(
        '-q',
        "--quiet",
        dest='quiet',
        action='store_true',
        help="Do not print transfer progress")
    parser.add_argument(
        '-v',
        "--verbosity",
        dest='verbosity',
        action='store_true',
        help="Print more information")

    args = parser.parse_args()
    if args.version:
        print(f'atc_mi_ota version {__version__}')
        sys.exit(0)
    if not args.firmware:
        parser.error("a firmware file is required (-f/--firmware)")
    try:
        ret = asyncio.run(atc_mi_ota(args))
    except KeyboardInterrupt:
        print('\nInterrupted')
        sys.exit(2)
    except (InvalidFirmware, OtaError, OSError) as exception:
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
