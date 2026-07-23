#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
#
# img_info.py -- inspect a Garmin ".img" map file (read-only).
#
# Copyright (C) 2026 The d2-airports contributors
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version.  See the LICENSE file for the full text.
"""
Read-only inspector for Garmin ``.img`` maps.

Prints, for each file given on the command line, whether it is a valid and
*unencrypted* Garmin image, its on-device description and build date, its block
size and sub-file inventory (with sizes), and the TRE lock flag.  Handy for

  * checking a map you built before copying it to the watch, and
  * reading the identity (map id, description) of the watch's own gmapprom.img.

Nothing is ever modified.
"""

import os
import sys

import garmin_img


def _hexint(data, off):
    import struct
    return struct.unpack_from("<I", data, off)[0]


def inspect(path):
    with open(path, "rb") as fh:
        data = fh.read()

    print(f"== {path}  ({len(data):,} bytes) ==")

    if not garmin_img.is_garmin_img(data):
        print("  Not an unencrypted Garmin IMG "
              f"(signature={data[0x10:0x17]!r}, xor=0x{data[0]:02x}).")
        print()
        return

    year, month = garmin_img.build_date(data)
    boot = data[garmin_img.OFF_BOOT_SIG:garmin_img.OFF_BOOT_SIG + 2]

    print(f"  signature     DSKIMG (unscrambled, xor=0x{data[0]:02x})")
    print(f"  boot sig      {boot.hex()}  " +
          ("(0x55aa: valid FAT/MBR image)" if boot == b"\x55\xaa" else ""))
    print(f"  description   {garmin_img.description(data)!r}")
    print(f"  build date    {year}-{month:02d}")
    print(f"  block size    {garmin_img.block_size(data)} bytes")

    # TRE map id and lock flag, if a TRE sub-file is present.
    fb = garmin_img._part0_first_block(data, "TRE")
    if fb is not None:
        base = fb * garmin_img.block_size(data)
        map_id = _hexint(data, base + garmin_img.TRE_OFF_MAP_ID)
        lock = data[base + garmin_img.TRE_OFF_LOCK]
        print(f"  map id        {map_id}")
        print(f"  lock flag     0x{lock:02x}  " +
              ("(locked -- needs .unl/.gma)" if lock == 0x80 else "(unlocked)"))

    print("  sub-files:")
    for name_type, size in sorted(garmin_img.subfile_sizes(data).items()):
        typ = name_type.split(".")[-1]
        role = garmin_img.SUBFILE_ROLE.get(typ, "")
        print(f"     {name_type:14s} {size:>9,} B   {role}")
    print()


def main():
    if len(sys.argv) < 2:
        print(f"usage: {os.path.basename(sys.argv[0])} FILE.img [FILE.img ...]",
              file=sys.stderr)
        raise SystemExit(2)
    for path in sys.argv[1:]:
        inspect(path)


if __name__ == "__main__":
    main()
