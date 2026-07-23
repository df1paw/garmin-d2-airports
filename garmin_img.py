#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
#
# garmin_img.py -- minimal read/reshape helpers for the Garmin ".img" map format.
#
# Copyright (C) 2026 The d2-airports contributors
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version. See the LICENSE file for the full text.
"""
A tiny, dependency-free library for the parts of the Garmin ``.img`` container
format that this project needs.  It is deliberately *not* a full IMG
implementation -- it only understands the outer "DSKIMG" pseudo-filesystem well
enough to:

  * confirm a file really is an (unencrypted) Garmin map,
  * list the sub-files it contains (``AIRPORTS.TRE``, ``AIRPORTS.RGN`` ...),
  * read a sub-file's bytes, and
  * *reshape* a mkgmap-produced ``gmapsupp.img`` so that it carries the exact
    identity of the Garmin D2's built-in airport map.

Everything here was reverse-engineered by observation from real files, with a
mkgmap build of known parameters used as a "Rosetta stone" to pin down the
offsets.  The relevant findings are documented inline so the next person does
not have to rediscover them.

--------------------------------------------------------------------------------
The Garmin IMG container in a nutshell
--------------------------------------------------------------------------------
An ``.img`` file is a FAT-like image ("DSKIMG").  Layout that matters to us:

    offset 0x00   1  byte   XOR scrambling key. 0x00 => not scrambled.
    offset 0x10   7  bytes  ASCII signature  b"DSKIMG\\x00".
    offset 0x39   2  bytes  build year   (little-endian)
    offset 0x3B   1  byte   build month
    offset 0x49  20  bytes  human-readable map description, space-padded
                            (this is the name the device shows, e.g. "Airports 2201")
    offset 0x61   1  byte   block-size exponent E1
    offset 0x62   1  byte   block-size exponent E2   -> block size = 1 << (E1+E2)
    offset 0x1FE  2  bytes  0x55 0xAA  (classic MBR/boot signature; this is why
                            `file` reports "DOS/MBR boot sector")

The FAT "directory" is a run of 512-byte entries (this size is fixed and
independent of the block size).  Each entry we care about looks like:

    byte 0x00        subfile flag: 0x01 = present, 0x00 = free/deleted
    bytes 0x01..0x08 8-char subfile base name (space padded), e.g. "AIRPORTS"
    bytes 0x09..0x0B 3-char subfile type,                     e.g. "TRE"
    byte 0x0F        part number (large sub-files span several directory entries)
    bytes 0x20..     list of little-endian uint16 block numbers, 0xFFFF = end

The very first directory entry describes the directory itself and has an empty
(all-spaces) name; we skip it.

Sub-file types and their role in a Garmin map:
    TRE  overview / subdivision tree (governs which POIs appear at which zoom)
    RGN  the actual geometry (our airport points live here)
    LBL  label strings (ICAO codes and names)
    NET/NOD  road network / routing (not used by a POI-only airport map)
    SRT  collation / sort table
    MDR  searchable index -- this is what makes on-device search fast
    MPS  mapset descriptor used inside a "gmapsupp" bundle

--------------------------------------------------------------------------------
Why "reshape"?
--------------------------------------------------------------------------------
mkgmap emits a generic ``gmapsupp.img`` whose sub-files are named after the
numeric map id (e.g. ``29753959.TRE``) plus a mapset ``MAKEGMAP.MPS``.  The D2's
firmware, however, does not offer a map picker; it reads its airport data from a
map whose *identity* is fixed: mapset name ``AIRPORTS`` (index ``AIRPORT_.MDR``)
and a specific map id, delivered as ``gmapprom.img``.  To be recognised we make
our map wear that same identity -- see :func:`reshape_to_airports`.
"""

import struct

# --- Offsets in the IMG header (see module docstring) -------------------------
SIGNATURE          = b"DSKIMG\x00"
OFF_XOR            = 0x00
OFF_SIGNATURE      = 0x10
OFF_BUILD_YEAR     = 0x39
OFF_BUILD_MONTH    = 0x3B
OFF_DESCRIPTION    = 0x49          # 20 bytes, space padded
LEN_DESCRIPTION    = 20
OFF_BLOCKSIZE_E1   = 0x61
OFF_BLOCKSIZE_E2   = 0x62
OFF_BOOT_SIG       = 0x1FE         # expect b"\x55\xaa"

# --- Offsets inside a TRE sub-file --------------------------------------------
TRE_OFF_LOCK       = 0x0D          # 0x80 = locked map (needs .unl/.gma), 0x00 = free
TRE_OFF_MAP_ID     = 0x74          # uint32 little-endian map id

# --- FAT directory geometry ---------------------------------------------------
DIR_START          = 0x400         # we scan from here (the real directory sits a
                                   # little later; scanning from 0x400 is safe)
DIR_ENTRY_SIZE     = 512
_SCAN_LIMIT        = 0x40000       # don't scan past this; the directory is always
                                   # near the front of the file

# Human-readable one-liners for the sub-file types, used by the inspector.
SUBFILE_ROLE = {
    "TRE": "overview / zoom structure",
    "RGN": "point geometry",
    "LBL": "labels (ICAO codes, names)",
    "NET": "road network",
    "NOD": "routing nodes",
    "DEM": "elevation model",
    "MDR": "search index",
    "SRT": "sort / collation",
    "TYP": "style / symbols",
    "GMP": "container",
    "MPS": "mapset descriptor",
}


def block_size(data):
    """Return the image's block size in bytes (``1 << (E1 + E2)``)."""
    return 1 << (data[OFF_BLOCKSIZE_E1] + data[OFF_BLOCKSIZE_E2])


def is_garmin_img(data):
    """True if *data* starts with a valid, unscrambled Garmin IMG header."""
    return data[OFF_SIGNATURE:OFF_SIGNATURE + 7] == SIGNATURE and data[OFF_XOR] == 0


def build_date(data):
    """Return the map's build date as a ``(year, month)`` tuple."""
    year = struct.unpack_from("<H", data, OFF_BUILD_YEAR)[0]
    return year, data[OFF_BUILD_MONTH]


def description(data):
    """Return the map description shown by the device (0x49, 20 bytes)."""
    return data[OFF_DESCRIPTION:OFF_DESCRIPTION + LEN_DESCRIPTION].decode("latin1").rstrip()


def iter_dir_entries(data):
    """Yield ``(offset, name, type)`` for every *present* FAT directory entry.

    Entries are validated defensively: the flag byte must be 0x01 and the 11
    name+type bytes must all be printable ASCII.  The directory's own entry
    (empty name) is yielded too; callers usually skip it.
    """
    for off in range(DIR_START, min(len(data), _SCAN_LIMIT), DIR_ENTRY_SIZE):
        entry = data[off:off + DIR_ENTRY_SIZE]
        if len(entry) < DIR_ENTRY_SIZE or entry[0] != 0x01:
            continue
        name, typ = entry[1:9], entry[9:12]
        if not all(0x20 <= c <= 0x7E for c in name + typ):
            continue
        yield off, name.decode("latin1").rstrip(), typ.decode("latin1")


def inventory(data):
    """Return the sorted set of ``"NAME.TYPE"`` sub-files (directory entry aside)."""
    return sorted({f"{name}.{typ}" for _, name, typ in iter_dir_entries(data)
                   if name and typ != "."})


def _part0_first_block(data, want_type):
    """Return the first data block number of *part 0* of the given sub-file type.

    Used to locate a sub-file's payload without fully walking the block list --
    enough to read/patch a header field such as the TRE lock flag.
    """
    for off in range(DIR_START, min(len(data), _SCAN_LIMIT), DIR_ENTRY_SIZE):
        entry = data[off:off + DIR_ENTRY_SIZE]
        if len(entry) < DIR_ENTRY_SIZE or entry[0] != 0x01:
            continue
        if entry[9:12].decode("latin1") == want_type and entry[0x0F] == 0:
            return struct.unpack_from("<H", entry, 0x20)[0]
    return None


def read_subfile(data, name, typ):
    """Return the concatenated bytes of a sub-file, following its block list.

    Large sub-files span several directory entries.  In the images produced
    here those extra entries all carry part number 0, so we must NOT key by the
    part byte -- instead we concatenate the block lists of every matching entry
    in directory order (which is the correct part order).  Trailing block-slack
    is not trimmed, which is fine for size accounting and header inspection.
    """
    bs = block_size(data)
    out = bytearray()
    for off, nm, tp in iter_dir_entries(data):
        if nm != name or tp != typ:
            continue
        entry = data[off:off + DIR_ENTRY_SIZE]
        p = 0x20
        while p + 1 < DIR_ENTRY_SIZE:
            b = struct.unpack_from("<H", entry, p)[0]
            if b == 0xFFFF:
                break
            out += data[b * bs:b * bs + bs]
            p += 2
    return bytes(out)


def subfile_sizes(data):
    """Return ``{ "NAME.TYPE": size_in_bytes }`` for every sub-file."""
    sizes, seen = {}, set()
    for _, name, typ in iter_dir_entries(data):
        if not name or typ == "." or (name, typ) in seen:
            continue
        seen.add((name, typ))
        sizes[f"{name}.{typ}"] = len(read_subfile(data, name, typ))
    return sizes


def _pad8(s):
    """Return *s* as an 8-byte, space-padded latin1 sub-file base name."""
    return (s + " " * 8)[:8].encode("latin1")


def reshape_to_airports(gmapsupp_bytes, desc):
    """Turn a mkgmap ``gmapsupp.img`` into a D2 ``gmapprom.img`` look-alike.

    Steps (all purely structural -- no Garmin data is copied, no protection is
    touched):

      1. Rename the tile sub-files (mkgmap names them after the numeric map id,
         e.g. ``29753959.TRE``) and the sort table to base ``AIRPORTS``.
      2. Rename the search index (``00000452.MDR``) to ``AIRPORT_`` to match the
         original's index name.
      3. Delete the ``MAKEGMAP.MPS`` mapset descriptor by clearing its directory
         flag: the preloaded airport map has no MPS, and its presence would make
         the firmware treat our file as an ordinary (ignored) supplemental map.
      4. Write the 20-byte map description at 0x49 (what the watch displays).
      5. Force the TRE lock flag to 0x00 so the map is *unlocked* -- it needs no
         ``.unl``/``.gma`` authorisation and forges none.

    Returns the reshaped image as ``bytes``.
    """
    data = bytearray(gmapsupp_bytes)

    for off, name, typ in list(iter_dir_entries(data)):
        if name == "":                       # the directory's own entry
            continue
        if typ == "MPS":
            data[off] = 0x00                 # free the entry -> sub-file removed
        elif typ == "MDR":
            data[off + 1:off + 9] = _pad8("AIRPORT_")
        elif typ in ("TRE", "RGN", "LBL", "SRT", "NET", "NOD"):
            data[off + 1:off + 9] = _pad8("AIRPORTS")

    # Map description shown on the device (space-padded to 20 bytes).
    data[OFF_DESCRIPTION:OFF_DESCRIPTION + LEN_DESCRIPTION] = \
        desc.ljust(LEN_DESCRIPTION)[:LEN_DESCRIPTION].encode("latin1")

    # Make sure the map is unlocked (mkgmap already emits 0x00, but be explicit).
    fb = _part0_first_block(data, "TRE")
    if fb is not None:
        data[fb * block_size(data) + TRE_OFF_LOCK] = 0x00

    return bytes(data)
