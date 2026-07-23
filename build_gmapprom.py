#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
#
# build_gmapprom.py -- build a Garmin D2 airport map from OurAirports data.
#
# Copyright (C) 2026 The d2-airports contributors
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version.  This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
# FITNESS FOR A PARTICULAR PURPOSE.  See the LICENSE file for the full text.
"""
build_gmapprom.py -- turn public-domain OurAirports data into a ``gmapprom.img``
that the original Garmin D2 (part number 006-B1551-00) reads as its airport map.

The watch stores airports as an ordinary -- and, crucially, *unencrypted* --
Garmin map named ``AIRPORTS`` (shipped as ``gmapprom.img``, described on-device
as e.g. "Airports 2201").  There is no map picker on this watch, so a generic
supplemental map is ignored; the firmware only reads a map that carries that
exact identity.  This tool therefore:

  1. filters OurAirports to the places you want,
  2. compiles them into a Garmin map with mkgmap,
  3. reshapes that map so it wears the ``AIRPORTS`` identity (same map id, same
     sub-file names, same on-device description) but stays *unlocked*, and
  4. writes ``gmapprom.img``.

It only ever uses your own OurAirports data.  It does not read, copy or
redistribute Garmin/Jeppesen data, and it does not forge or bypass any unlock or
signature -- the map it produces is simply unlocked, so it needs none.

See ``--help`` for usage, and the README for the backup/install procedure and
the safety disclaimer (this is hobbyist data -- never rely on it for actual
navigation).
"""

import argparse
import csv
import os
import re
import struct
import subprocess
import sys
import tempfile
import shutil
from datetime import date, timedelta
from xml.sax.saxutils import escape

import garmin_img  # local module: Garmin IMG read/reshape helpers


# =============================================================================
# Identity of the D2's built-in airport map
# =============================================================================
# These were read straight out of a real gmapprom.img.  The map id is the value
# at TRE offset 0x74; the description is the 20-byte string at IMG offset 0x49.
# If a different D2 variant/region uses a different airport-map id, override it
# with --map-id (the value is printed by img_info.py for any real gmapprom.img).
DEFAULT_MAP_ID = 29753959

# OurAirports "type" -> OSM aeroway tag.  mkgmap's default style renders these as
# point POIs, which is what we want on the watch.
TYPE_AEROWAY = {
    "large_airport":  "aerodrome",
    "medium_airport": "aerodrome",
    "small_airport":  "aerodrome",
    "heliport":       "heliport",
    "seaplane_base":  "aerodrome",
    "balloonport":    "aerodrome",
}

OURAIRPORTS_URL = ("https://raw.githubusercontent.com/davidmegginson/"
                   "ourairports-data/main/airports.csv")


# =============================================================================
# Pretty console output
# =============================================================================
# Colour is enabled only on a real TTY and honours the NO_COLOR convention, so
# piping the output into a file or another program stays clean.
class Ansi:
    on = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None

    @classmethod
    def _w(cls, code, s):
        return f"\033[{code}m{s}\033[0m" if cls.on else s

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


def banner():
    # Build each inner line as plain text first, pad to width, then colourise --
    # padding a string that already contains ANSI codes would miscount its width.
    width = 58
    title = "build_gmapprom".center(width)
    sub = "  OurAirports  →  Garmin D2 airport map".ljust(width)
    top = "┌" + "─" * width + "┐"
    bot = "└" + "─" * width + "┘"
    print(Ansi.cyan(top))
    print(Ansi.cyan("│") + Ansi.bold(title) + Ansi.cyan("│"))
    print(Ansi.cyan("│") + Ansi.dim(sub) + Ansi.cyan("│"))
    print(Ansi.cyan(bot))


def step(msg):
    """Print a numbered progress step (▶)."""
    print(Ansi.cyan("▶ ") + msg)


def ok(msg):
    print(Ansi.green("  ✓ ") + msg)


def warn(msg):
    print(Ansi.yellow("  ! ") + msg)


def die(msg):
    """Print an error and exit non-zero."""
    print(Ansi.red("✗ " + msg), file=sys.stderr)
    raise SystemExit(1)


def human_size(n):
    """Format a byte count as a compact human-readable string."""
    if n < 1024:
        return f"{n} B"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 ** 2:.2f} MB"


# =============================================================================
# AIRAC cycle
# =============================================================================
def current_airac(on=None):
    """Return the AIRAC identifier ``"YYCC"`` in effect on *on* (default: today).

    AIRAC cycles are a worldwide, fixed 28-day grid.  We anchor on a known
    effective date (2026-01-22 == cycle 2601) and count 28-day steps; the cycle
    number restarts each calendar year, counted by effective date.  Verified
    e.g. 2026-07-14 -> 2607 and the year boundary 2026-01-21 -> 2513.
    """
    on = on or date.today()
    anchor = date(2026, 1, 22)                      # known effective date, AIRAC 2601
    steps = (on - anchor).days // 28
    eff = anchor + timedelta(days=steps * 28)       # effective date of the active cycle
    # Walk back to the first cycle whose effective date lies in eff's year.
    first = eff
    while (first - timedelta(days=28)).year == eff.year:
        first -= timedelta(days=28)
    cycle = (eff - first).days // 28 + 1
    return f"{eff.year % 100:02d}{cycle:02d}", eff


# =============================================================================
# OurAirports  ->  OSM
# =============================================================================
def _to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def xml_attr(s):
    """Make a string safe as an XML attribute value.

    ``xml.sax.saxutils.escape`` only handles ``& < >`` by default; we also escape
    quotes and strip control characters.  This matters at continental scale,
    where a handful of airport names contain quotes that would otherwise produce
    malformed OSM and cause mkgmap to emit an empty map.
    """
    s = "".join(ch for ch in s if ch >= " " or ch == "\t")
    return escape(s, {'"': "&quot;", "'": "&#39;"})


_ICAO_RE = re.compile(r"^[A-Z]{4}$")


def icao_of(row):
    """Return the best 4-letter ICAO code for an OurAirports row, or ``None``.

    OurAirports only fills the official ``icao_code`` column for some airports;
    plenty of smaller fields carry their ICAO-style code only in ``ident`` or
    ``gps_code`` (e.g. EDKI, a grass strip whose ``icao_code`` is blank).  We
    therefore accept the first ICAO-shaped value from any of the three columns,
    so ``--icao-only`` does not silently drop real airfields.
    """
    for col in ("icao_code", "ident", "gps_code"):
        v = (row.get(col) or "").strip().upper()
        if _ICAO_RE.match(v):
            return v
    return None


def build_osm(args, osm_path):
    """Filter OurAirports and write a minimal OSM file of airport nodes.

    Filter semantics:
      * The three geographic selectors (--country / --continent / --icao-prefix)
        form a UNION: a place is kept if it matches *any* of them.
      * --type, --bbox, --max and --icao-only are additional AND constraints.

    Returns the number of nodes written.
    """
    csvset = lambda s: {x.strip().upper() for x in s.split(",") if x.strip()}
    type_filter      = {t.strip() for t in args.type.split(",")} if args.type else None
    country_filter   = csvset(args.country)   if args.country   else None
    continent_filter = csvset(args.continent) if args.continent else None
    icao_prefixes    = tuple(csvset(args.icao_prefix)) if args.icao_prefix else None

    bbox = None
    if args.bbox:
        bbox = tuple(float(x) for x in args.bbox.split(","))
        if len(bbox) != 4:
            die("--bbox needs four values: min_lon,min_lat,max_lon,max_lat")

    geo_active = bool(country_filter or continent_filter or icao_prefixes)

    def geo_ok(row):
        """True if the row satisfies the geographic UNION (or none was given)."""
        if not geo_active:
            return True
        if country_filter and (row.get("iso_country") or "").strip().upper() in country_filter:
            return True
        if continent_filter and (row.get("continent") or "").strip().upper() in continent_filter:
            return True
        if icao_prefixes:
            icao = (row.get("icao_code") or "").strip().upper()
            ident = (row.get("ident") or "").strip().upper()
            if any(icao.startswith(p) or ident.startswith(p) for p in icao_prefixes):
                return True
        return False

    n = 0
    with open(args.input, newline="", encoding="utf-8") as fin, \
         open(osm_path, "w", encoding="utf-8") as out:
        out.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        out.write('<osm version="0.6" generator="build_gmapprom.py">\n')
        for row in csv.DictReader(fin):
            typ = (row.get("type") or "").strip()
            if typ == "closed":
                continue
            if type_filter and typ not in type_filter:          # AND
                continue
            code = icao_of(row)
            if args.icao_only and not code:                     # AND (ICAO fields)
                continue
            if not geo_ok(row):                                 # OR-group
                continue
            lat, lon = _to_float(row.get("latitude_deg")), _to_float(row.get("longitude_deg"))
            if lat is None or lon is None:
                continue
            if bbox and not (bbox[1] <= lat <= bbox[3] and bbox[0] <= lon <= bbox[2]):  # AND
                continue

            n += 1
            # Label shown on the watch.  Like the Garmin original, we store only
            # the short code: the ICAO code in --icao-only mode, otherwise the
            # chosen name field (falling back to ident).  Full descriptive names
            # are deliberately not stored -- mkgmap's default style drops a POI
            # "description" tag anyway, and the D2 displays the code, not a name.
            if args.icao_only:
                name = code or (row.get(args.name_field) or "").strip()
            else:
                name = (row.get(args.name_field) or "").strip() or (row.get("ident") or "").strip()

            # One OSM node per airport, tagged so mkgmap's default style renders
            # it as a POI.  Negative ids are the convention for generated data.
            out.write(f'  <node id="{-n}" lat="{lat:.7f}" lon="{lon:.7f}" version="1">\n')
            out.write(f'    <tag k="aeroway" v="{TYPE_AEROWAY.get(typ, "aerodrome")}"/>\n')
            out.write(f'    <tag k="name" v="{xml_attr(name)}"/>\n')
            out.write('  </node>\n')

            if args.max and n >= args.max:
                break
        out.write('</osm>\n')
    return n


# =============================================================================
# mkgmap
# =============================================================================
def run_mkgmap(osm_path, workdir, map_id, description, levels=None):
    """Compile the OSM file into a ``gmapsupp.img`` with mkgmap.

    Notes on the flags:
      * --gmapsupp bundles the tile and the search index (MDR) into one image,
        which is the shape we later reshape into gmapprom.img.
      * --index builds the MDR that makes on-device search fast.
      * --code-page=1252 keeps western-European names correct.
      * --levels: see the --levels/--lean help.  IMPORTANT: the finest level
        (level 0) must be resolution >= 22 or the MDR search index is built as a
        near-empty stub and on-device search becomes painfully slow.  Resolution
        22 (~10 m) is the sweet spot: full search, minimal geometry.  24 (mkgmap's
        default) also works but bloats the geometry for no useful precision gain.
    """
    cmd = [
        "mkgmap",
        f"--mapname={map_id}",
        "--family-id=452", "--product-id=1",
        "--family-name=Airports", "--series-name=Airports",
        f"--description={description}",
        "--country-name=GERMANY", "--country-abbr=DEU",
        "--code-page=1252", "--index", "--gmapsupp",
    ]
    if levels:
        cmd.append(f"--levels={levels}")
    cmd.append(osm_path)

    proc = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True)
    gmapsupp = os.path.join(workdir, "gmapsupp.img")
    if proc.returncode != 0 or not os.path.exists(gmapsupp):
        sys.stderr.write(proc.stdout + proc.stderr)
        die("mkgmap failed (see output above).")
    return gmapsupp


# =============================================================================
# Orchestration
# =============================================================================
def summarise(path):
    """Print a compact, verified summary of the finished image."""
    data = open(path, "rb").read()
    sizes = garmin_img.subfile_sizes(data)
    mdr = sum(v for k, v in sizes.items() if k.endswith(".MDR"))
    fb = garmin_img._part0_first_block(data, "TRE")
    lock = data[fb * garmin_img.block_size(data) + garmin_img.TRE_OFF_LOCK] if fb is not None else None

    print()
    print(Ansi.bold("  Result"))
    print(f"    file          {os.path.basename(path)}  ({human_size(os.path.getsize(path))})")
    print(f"    signature     {'DSKIMG, unlocked' if garmin_img.is_garmin_img(data) else 'INVALID'}")
    print(f"    description   {garmin_img.description(data)!r}")
    print(f"    sub-files     {', '.join(garmin_img.inventory(data))}")
    print(f"    search index  {human_size(mdr)}  " +
          (Ansi.green("(full)") if mdr > 2048 else Ansi.yellow("(minimal - search may be slow)")))
    print(f"    lock flag     " +
          ("0x%02x" % lock if lock is not None else "n/a") +
          Ansi.dim("  (0x00 = unlocked, needs no .unl/.gma)"))


def install_hint(output):
    """Print the copy-to-watch procedure, backup first."""
    print()
    print(Ansi.bold("  Install on the watch") + Ansi.dim("  (mass-storage mode)"))
    print(Ansi.dim("    cd /media/<user>/GARMIN/Garmin"))
    print(Ansi.dim("    mkdir -p ~/d2-backup && cp gmapprom.* ~/d2-backup/   # back up first!"))
    print(Ansi.dim(f"    cp {os.path.abspath(output)} ./gmapprom.img && sync"))
    print(Ansi.dim("    # leave gmapprom.sum/.gma/.unl untouched; restore from backup if needed"))


def main():
    parser = build_arg_parser()
    args = parser.parse_args()

    if shutil.which("mkgmap") is None:
        die("mkgmap not found. Install it, e.g.  sudo apt install mkgmap")

    banner()

    # --lean is a convenience preset: official-style ICAO selection plus a level
    # set that keeps the search index full while staying compact.  The finest
    # level is 22 (~10 m), not mkgmap's default 24 (~2.4 m): airport precision
    # does not need 24, and dropping to 22 shrinks the geometry dramatically
    # (all of Europe: ~1.35 MB -> ~205 KB) with no loss of search quality.
    if args.lean:
        args.icao_only = True
        if not args.levels:
            args.levels = "0:22,1:16"

    # Fetch OurAirports on first run if the input file is missing.
    if not os.path.exists(args.input):
        step(f"Downloading OurAirports data → {args.input}")
        try:
            subprocess.run(["curl", "-sSL", "-o", args.input, OURAIRPORTS_URL], check=True)
        except (subprocess.CalledProcessError, FileNotFoundError):
            die("Could not download airports.csv. Fetch it manually from "
                "https://ourairports.com/data/ and pass it with --input.")
        ok("downloaded")

    airac = args.airac or current_airac()[0]
    description = args.description or f"Airports {airac}"
    step(f"AIRAC {Ansi.bold(airac)}   description {description!r}   map-id {args.map_id}")

    with tempfile.TemporaryDirectory() as tmp:
        step("Filtering OurAirports")
        osm = os.path.join(tmp, "airfields.osm")
        count = build_osm(args, osm)
        if count == 0:
            die("No airports matched the filters. Check --country/--continent/--bbox.")
        ok(f"{count} airports selected")

        step("Compiling the Garmin map (mkgmap)")
        gmapsupp = run_mkgmap(osm, tmp, args.map_id, description, levels=args.levels)
        ok("compiled")

        step("Reshaping into an AIRPORTS-identity gmapprom.img")
        reshaped = garmin_img.reshape_to_airports(open(gmapsupp, "rb").read(), description)
        with open(args.output, "wb") as fout:
            fout.write(reshaped)
        ok(f"wrote {args.output}")

    summarise(args.output)

    # "Query at the end": optionally hand off to the installer, which waits for
    # the watch, backs up, installs and cleans up (with its own confirmation).
    if args.install:
        print()
        try:
            import install_gmapprom
            install_gmapprom.install(args.output)
        except ImportError:
            warn("install_gmapprom.py not found next to this script; "
                 "showing manual steps instead.")
            install_hint(args.output)
    else:
        install_hint(args.output)
    print()


def build_arg_parser():
    epilog = """\
place selection (geographic selectors combine as a UNION / OR):
  --country DE,AT,CH            ISO country codes
  --continent EU                continents: AF, AN, AS, EU, NA, OC, SA
  --icao-prefix ED,LF           ICAO prefixes (ED = Germany, LF = France, ...)

additional constraints (AND):
  --type ...                    OurAirports types (small_airport, heliport, ...)
  --bbox min_lon,min_lat,max_lon,max_lat
  --max N                       cap the number of places
  --icao-only                   keep only places with a 4-letter ICAO-style code
                                (looks in icao_code, ident and gps_code)

examples:
  build_gmapprom.py --lean --country DE,AT,CH,FR,NL,BE,LU,CZ,PL,DK
  build_gmapprom.py --lean --continent EU
  build_gmapprom.py --icao-only --country DE --airac 2608 -o gmapprom.img

tip: --lean = --icao-only plus levels 0:22,1:16 -- a good balance of size and a
     full, fast on-device search index.  Regional scope is recommended; a
     whole-world build is large and the search index becomes unreliable.
"""
    p = argparse.ArgumentParser(
        prog="build_gmapprom.py",
        description="Build a Garmin D2 airport map (gmapprom.img) from OurAirports data.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--input", default="airports.csv",
                   help="OurAirports airports.csv (downloaded on first run if missing)")

    g = p.add_argument_group("place selection")
    g.add_argument("--country", metavar="ISO",
                   help="ISO country codes, e.g. DE or DE,AT,CH")
    g.add_argument("--continent", metavar="CONT",
                   help="continents: AF,AN,AS,EU,NA,OC,SA. Note: overseas "
                        "territories may be classified oddly (e.g. Spain's Canary "
                        "Islands are 'AF'); use --country for full national coverage")
    g.add_argument("--icao-prefix", dest="icao_prefix", metavar="PFX",
                   help="ICAO prefixes, e.g. ED (Germany), LF (France), or ED,LF")
    g.add_argument("--type", metavar="T",
                   help="OurAirports types, comma separated")
    g.add_argument("--bbox", metavar="BOX",
                   help="bounding box min_lon,min_lat,max_lon,max_lat")
    g.add_argument("--max", type=int, metavar="N",
                   help="cap the number of places")
    g.add_argument("--icao-only", dest="icao_only", action="store_true",
                   help="only ICAO-coded places (like Garmin's selection); label = ICAO")

    m = p.add_argument_group("map options")
    m.add_argument("--name-field", default="ident",
                   choices=["ident", "gps_code", "iata_code", "local_code", "name"],
                   help="OurAirports column used as the label (default: ident)")
    m.add_argument("--airac",
                   help="AIRAC cycle YYCC for the description (default: current cycle)")
    m.add_argument("--description",
                   help="override the whole description (default: 'Airports <AIRAC>')")
    m.add_argument("--levels",
                   help="mkgmap zoom levels, e.g. 0:22,1:16. The finest level "
                        "(level 0) must be >= 22 or search will be very slow.")
    m.add_argument("--lean", action="store_true",
                   help="preset: --icao-only plus levels 0:22,1:16 (very compact, full search)")
    m.add_argument("--map-id", type=int, default=DEFAULT_MAP_ID,
                   help=f"airport-map id to impersonate (default: {DEFAULT_MAP_ID})")
    m.add_argument("--install", action="store_true",
                   help="after building, offer to install onto a connected watch "
                        "(waits for USB, backs up, installs, cleans up)")
    m.add_argument("-o", "--output", default="gmapprom.img",
                   help="output file (default: gmapprom.img)")
    return p


if __name__ == "__main__":
    main()
