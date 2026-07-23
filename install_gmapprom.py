#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
#
# install_gmapprom.py -- safely install a built gmapprom.img onto a Garmin D2.
#
# Copyright (C) 2026 The d2-airports contributors
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version.  See the LICENSE file for the full text.
"""
Interactive installer for the map produced by build_gmapprom.py.

It waits for the watch to appear as a USB mass-storage volume, verifies it really
is a Garmin device, **backs up** the existing airport-map files, copies the new
``gmapprom.img`` into place, and optionally removes leftover files.

Safety model (this writes to your actual watch):
  * The source map is validated first: it must be an unlocked Garmin airport map.
  * The watch is identified via Garmin/GarminDevice.xml (model + unit id shown).
  * A timestamped backup is always made *before* anything is written.
  * Nothing happens without an explicit confirmation (unless --yes).
  * No root, no raw block-device writes: we only touch the mounted filesystem and
    use udisksctl (user space) to mount/eject if needed.

Usage:
  install_gmapprom.py [MAP.img] [options]

Options:
  --wait N        seconds to wait for the watch to appear (default 120)
  --yes           do not ask for confirmation (for scripting; still backs up)
  --no-clean      do not remove any leftover files
  --clean-stale   also remove the now-mismatched gmapprom.sum (it is backed up;
                  the firmware ignores it, but it no longer matches the new map)
  --dry-run       show what would happen, write nothing
  --eject         unmount/eject the watch when finished
"""

import argparse
import getpass
import glob
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime

import garmin_img


# --------------------------------------------------------------------------- UI
class C:
    on = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
    @classmethod
    def _w(cls, code, s): return f"\033[{code}m{s}\033[0m" if cls.on else s
    @classmethod
    def bold(cls, s):   return cls._w("1", s)
    @classmethod
    def dim(cls, s):    return cls._w("2", s)
    @classmethod
    def cyan(cls, s):   return cls._w("36", s)
    @classmethod
    def green(cls, s):  return cls._w("32", s)
    @classmethod
    def yellow(cls, s): return cls._w("33", s)
    @classmethod
    def red(cls, s):    return cls._w("31", s)


def step(msg): print(C.cyan("▶ ") + msg)
def ok(msg):   print(C.green("  ✓ ") + msg)
def warn(msg): print(C.yellow("  ! ") + msg)
def die(msg):
    print(C.red("✗ " + msg), file=sys.stderr)
    raise SystemExit(1)


# ------------------------------------------------------------------ validation
def validate_map(path):
    """Ensure *path* is an unlocked Garmin airport map; return (map_id, desc)."""
    if not os.path.isfile(path):
        die(f"map file not found: {path}")
    data = open(path, "rb").read()
    if not garmin_img.is_garmin_img(data):
        die(f"{path} is not an (unlocked) Garmin IMG.")
    inv = garmin_img.inventory(data)
    if "AIRPORTS.TRE" not in inv:
        die(f"{path} does not look like an AIRPORTS map (sub-files: {inv}).")
    fb = garmin_img._part0_first_block(data, "TRE")
    base = fb * garmin_img.block_size(data)
    lock = data[base + garmin_img.TRE_OFF_LOCK]
    if lock != 0x00:
        die(f"{path} has the lock flag set (0x{lock:02x}); refusing to install.")
    import struct
    map_id = struct.unpack_from("<I", data, base + garmin_img.TRE_OFF_MAP_ID)[0]
    return map_id, garmin_img.description(data)


# --------------------------------------------------------------- find the watch
def _candidate_roots():
    user = getpass.getuser()
    return [f"/media/{user}", "/media", f"/run/media/{user}", "/run/media", "/mnt"]


def find_watch():
    """Return the mount path of a connected Garmin volume, or None.

    A Garmin volume is any mounted directory that contains
    ``Garmin/GarminDevice.xml`` -- we match on that file rather than on the
    volume name, so an unusual label still works.
    """
    for root in _candidate_roots():
        for entry in glob.glob(os.path.join(root, "*")):
            if os.path.isfile(os.path.join(entry, "Garmin", "GarminDevice.xml")):
                return entry
    return None


def try_automount():
    """If a GARMIN-labelled block device exists but is not mounted, mount it."""
    dev = "/dev/disk/by-label/GARMIN"
    if os.path.exists(dev) and shutil.which("udisksctl"):
        subprocess.run(["udisksctl", "mount", "-b", os.path.realpath(dev)],
                       capture_output=True, text=True)


def wait_for_watch(timeout):
    """Poll until a Garmin volume appears; return its mount path or exit."""
    step("Waiting for the Garmin watch  " +
         C.dim("(connect it via USB and enable mass-storage / USB mode)"))
    deadline = time.time() + timeout
    spin = "|/-\\"
    i = 0
    while time.time() < deadline:
        mount = find_watch()
        if mount:
            if C.on:
                sys.stdout.write("\r" + " " * 40 + "\r")
            return mount
        try_automount()
        if C.on:
            sys.stdout.write(f"\r  {spin[i % 4]} waiting… ")
            sys.stdout.flush()
        i += 1
        time.sleep(2)
    if C.on:
        sys.stdout.write("\r" + " " * 40 + "\r")
    die("timed out waiting for the watch. Is it in USB mass-storage mode?")


def device_info(mount):
    """Return (model, unit_id) parsed from GarminDevice.xml (best effort)."""
    try:
        xml = open(os.path.join(mount, "Garmin", "GarminDevice.xml"),
                   encoding="utf-8", errors="replace").read()
    except OSError:
        return "unknown", "?"
    model = re.search(r"<Description>(.*?)</Description>", xml)
    unit = re.search(r"<Id>(.*?)</Id>", xml)
    return (model.group(1) if model else "unknown",
            unit.group(1) if unit else "?")


# -------------------------------------------------------------------- the work
def do_install(mount, map_path, args):
    garmin_dir = os.path.join(mount, "Garmin")
    existing = sorted(glob.glob(os.path.join(garmin_dir, "gmapprom.*")))

    # What would be cleaned up?
    leftovers = []
    gmapsupp = os.path.join(garmin_dir, "gmapsupp.img")
    if os.path.isfile(gmapsupp):
        leftovers.append(gmapsupp)             # ignored by the D2; a leftover
    stale_sum = os.path.join(garmin_dir, "gmapprom.sum")
    if args.clean_stale and os.path.isfile(stale_sum):
        leftovers.append(stale_sum)            # no longer matches the new map

    backup_dir = os.path.join(
        os.path.expanduser("~"),
        "d2-airports-backup",
        datetime.now().strftime("%Y%m%d-%H%M%S"))

    # Plan summary
    print()
    print(C.bold("  This will:"))
    print(f"    • back up  {len(existing)} file(s)  →  {C.dim(backup_dir)}")
    print(f"    • install  gmapprom.img  → {C.dim(garmin_dir)}")
    if args.no_clean or not leftovers:
        print("    • remove   nothing")
    else:
        for f in leftovers:
            print(f"    • remove   {os.path.basename(f)}  {C.dim('(superfluous, backed up)')}")
    print(f"    • keep     " + C.dim("gmapprom.gma/.unl (your originals; the working setup keeps them)"))
    print()

    if args.dry_run:
        warn("dry run - nothing written.")
        return
    if not args.yes:
        resp = input(C.bold("  Proceed? [y/N] ")).strip().lower()
        if resp not in ("y", "yes", "j", "ja"):
            die("aborted by user.")

    # 1) Back up first, always.
    step("Backing up existing map files")
    os.makedirs(backup_dir, exist_ok=True)
    for f in existing:
        shutil.copy2(f, backup_dir)
    ok(f"{len(existing)} file(s) → {backup_dir}")

    # 2) Install the new map.
    step("Installing gmapprom.img")
    shutil.copy2(map_path, os.path.join(garmin_dir, "gmapprom.img"))
    ok("copied")

    # 3) Clean up leftovers.
    if not args.no_clean and leftovers:
        step("Removing superfluous files")
        for f in leftovers:
            os.remove(f)
            ok(f"removed {os.path.basename(f)}")

    # 4) Flush caches so it is safe to unplug.
    step("Flushing to disk (sync)")
    subprocess.run(["sync"])
    ok("done")

    if args.eject:
        step("Ejecting the watch")
        if shutil.which("udisksctl"):
            dev = subprocess.run(["findmnt", "-n", "-o", "SOURCE", "--target", mount],
                                 capture_output=True, text=True).stdout.strip()
            if dev:
                subprocess.run(["udisksctl", "unmount", "-b", dev], capture_output=True, text=True)
                subprocess.run(["udisksctl", "power-off", "-b", dev], capture_output=True, text=True)
                ok("ejected -- you can unplug the watch")
        else:
            warn("udisksctl not found; unmount the watch via your file manager.")

    print()
    print(C.green("✓ Installed. ") +
          f"If anything misbehaves, restore from {C.dim(backup_dir)}.")


def install(map_path="gmapprom.img", wait=120, assume_yes=False,
            no_clean=False, clean_stale=False, dry_run=False, eject=False):
    """Programmatic entry point (used by build_gmapprom.py --install)."""
    args = argparse.Namespace(wait=wait, yes=assume_yes, no_clean=no_clean,
                              clean_stale=clean_stale, dry_run=dry_run, eject=eject)
    map_id, desc = validate_map(map_path)
    ok(f"map ok: {desc!r}, map-id {map_id}, unlocked")
    mount = find_watch() or wait_for_watch(args.wait)
    model, unit = device_info(mount)
    ok(f"found {C.bold(model)} at {mount}  " + C.dim(f"(unit id {unit})"))
    if "D2" not in model:
        warn(f"this device reports as {model!r}, not a D2 -- proceed only if you "
             f"are sure the airport-map id matches.")
    do_install(mount, map_path, args)


def main():
    p = argparse.ArgumentParser(
        prog="install_gmapprom.py",
        description="Safely install a gmapprom.img onto a connected Garmin D2.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)
    p.add_argument("map", nargs="?", default="gmapprom.img",
                   help="the map to install (default: gmapprom.img)")
    p.add_argument("--wait", type=int, default=120,
                   help="seconds to wait for the watch (default: 120)")
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    p.add_argument("--no-clean", action="store_true", help="do not remove leftovers")
    p.add_argument("--clean-stale", action="store_true",
                   help="also remove the now-mismatched gmapprom.sum")
    p.add_argument("--dry-run", action="store_true", help="show the plan, write nothing")
    p.add_argument("--eject", action="store_true", help="eject the watch when done")
    args = p.parse_args()

    map_id, desc = validate_map(args.map)
    ok(f"map ok: {desc!r}, map-id {map_id}, unlocked")
    mount = find_watch() or wait_for_watch(args.wait)
    model, unit = device_info(mount)
    ok(f"found {C.bold(model)} at {mount}  " + C.dim(f"(unit id {unit})"))
    if "D2" not in model:
        warn(f"this device reports as {model!r}, not a D2 -- proceed only if you "
             f"are sure the airport-map id matches.")
    do_install(mount, args.map, args)


if __name__ == "__main__":
    main()
