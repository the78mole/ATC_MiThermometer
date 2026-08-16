#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#############################################################################
# atc_mi_provision.py
#############################################################################

"""Flash the custom firmware and apply a configuration in one step.

Combines atc_mi_ota and atc_mi_profile for setting up a new device:

    atc_mi_provision -m A4:C1:38:AA:BB:CC -f bin/ATC_v58.bin \\
                     -a room-sensor.json -n "ATC_{mac6}"

The firmware image is validated before anything is written, and the
device is given time to reboot into it before the configuration is
applied. Use --skip-flash on a device that already runs the custom
firmware, or --skip-config to only flash.
"""

import argparse
import asyncio
import json
import sys

from . import atc_mi_ota
from . import atc_mi_profile
from .__version__ import __version__

# The device reboots into the new firmware after the transfer. It needs a
# few seconds before it advertises again; atc_mi_profile then retries on
# its own, so this only avoids a first attempt that is certain to fail.
REBOOT_DELAY = 8.0


async def provision(args: argparse.Namespace):
    """Flash and configure. Returns True on success."""
    if not args.skip_flash:
        print("== Step 1/2: firmware update ==")
        ota_args = argparse.Namespace(
            address=args.address,
            firmware=args.firmware,
            yes=True,  # already confirmed below, for the whole run
            poll=args.poll,
            quiet=args.quiet,
            verbosity=args.verbosity,
            attempts=args.attempts,
            verify=True,  # the configuration step depends on the update
        )
        await atc_mi_ota.atc_mi_ota(ota_args)
        print("Waiting %.0f s for the device to reboot..." % REBOOT_DELAY)
        await asyncio.sleep(REBOOT_DELAY)
    else:
        print("== Step 1/2: firmware update skipped ==")

    if args.skip_config:
        print("== Step 2/2: configuration skipped ==")
        return True

    print("== Step 2/2: configuration ==")
    profile_args = argparse.Namespace(
        address=args.address,
        export=None,
        apply=args.profile,
        name=args.name,
        force=args.force,
        attempts=args.attempts,
        verbosity=args.verbosity,
    )
    await atc_mi_profile.atc_mi_profile(profile_args)
    return True


def main():
    parser = argparse.ArgumentParser(
        prog='atc_mi_provision',
        epilog='Xiaomi Mijia Thermometer - Flash and configure in one step')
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
        '-a',
        "--apply",
        dest='profile',
        metavar='FILE',
        action='store',
        help="JSON profile to apply after flashing")
    parser.add_argument(
        '-n',
        "--name",
        dest='name',
        action='store',
        help='Set the device name; "{mac6}" is replaced by the last three '
             'address bytes, e.g. -n "ATC_{mac6}"')
    parser.add_argument(
        '-y',
        "--yes",
        dest='yes',
        action='store_true',
        help="Do not ask for confirmation before writing")
    parser.add_argument(
        "--skip-flash",
        dest='skip_flash',
        action='store_true',
        help="Only configure; the device already runs the custom firmware")
    parser.add_argument(
        "--skip-config",
        dest='skip_config',
        action='store_true',
        help="Only flash the firmware")
    parser.add_argument(
        '-p',
        "--poll",
        dest='poll',
        action='store_true',
        help="Read the OTA status every 8 packets (see atc_mi_ota --poll)")
    parser.add_argument(
        '-F',
        "--force",
        dest='force',
        action='store_true',
        help="Apply the profile even if it comes from different hardware"
             " or an incompatible firmware version")
    parser.add_argument(
        '-t',
        "--attempts",
        dest='attempts',
        type=int,
        default=20,
        help="Max number of attempts to configure the device (default=20)")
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
        print(f'atc_mi_provision version {__version__}')
        sys.exit(0)
    if args.skip_flash and args.skip_config:
        parser.error("--skip-flash and --skip-config leave nothing to do")
    if not args.skip_flash and not args.firmware:
        parser.error("a firmware file is required (-f/--firmware)")
    if not args.skip_config and not args.profile:
        parser.error("a JSON profile is required (-a/--apply)")

    # Validate the image before touching the device, so a bad file fails
    # here rather than half-way through an update.
    if not args.skip_flash:
        try:
            with open(args.firmware, "rb") as file:
                size = atc_mi_ota.validate_firmware(file.read())
            print("Firmware %s validated (%d bytes)" % (args.firmware, size))
        except (atc_mi_ota.InvalidFirmware, OSError) as exception:
            print('Error:', exception)
            sys.exit(1)

    if not args.yes:
        print("About to update and configure %s." % args.address)
        if input("Proceed? [y/N] ").strip().lower() != "y":
            print("Aborted.")
            sys.exit(0)

    try:
        ret = asyncio.run(provision(args))
    except KeyboardInterrupt:
        print('\nInterrupted')
        sys.exit(2)
    except (atc_mi_ota.InvalidFirmware, atc_mi_ota.OtaError,
            atc_mi_profile.ProfileError, OSError,
            json.JSONDecodeError) as exception:
        print('Error: %s%s' % (
            type(exception).__name__,
            ': %s' % exception if str(exception) else ''))
        sys.exit(1)
    if ret is False:
        sys.exit(1)
    print("Device %s is ready." % args.address)
    sys.exit(0)


if __name__ == "__main__":
    main()
