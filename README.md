# d2-airports

**Build your own, up-to-date airport map for the original Garmin D2 pilot watch
from free [OurAirports](https://ourairports.com/) data.**

The first-generation Garmin **D2** (part number `006-B1551-00`) ships with a
worldwide airport database that is a plain Garmin map named `AIRPORTS`
(delivered as `gmapprom.img`, shown on the watch as e.g. *"Airports 2201"*).
That built-in map is frozen at whatever cycle the last firmware shipped, and the
watch has no way to update or extend it.

This project rebuilds that map from current OurAirports data — including the
small grass strips and airfields the official database leaves out — and writes a
`gmapprom.img` the watch reads directly.

```console
$ ./build_gmapprom.py --lean --country DE,AT,CH,FR,NL,BE,LU,CZ,PL,DK,ES
┌──────────────────────────────────────────────────────────┐
│                      build_gmapprom                      │
│  OurAirports  →  Garmin D2 airport map                   │
└──────────────────────────────────────────────────────────┘
▶ AIRAC 2607   description 'Airports 2607'   map-id 29753959
▶ Filtering OurAirports
  ✓ 1011 airports selected
▶ Compiling the Garmin map (mkgmap)
  ✓ compiled
▶ Reshaping into an AIRPORTS-identity gmapprom.img
  ✓ wrote gmapprom.img
```

---

## ⚠️ Disclaimer — read this first

* **Not for navigation.** This produces *hobbyist* data for convenience only. It
  is **not** certified aeronautical information, may be incomplete or wrong, and
  must **never** be used for flight planning or navigation. Always use official,
  current aeronautical data and charts.
* **Use at your own risk.** Modifying the files on your watch can render features
  unusable. **Always back up** the original `gmapprom.*` files first (the tool
  reminds you how). Everything here is provided **without any warranty**.
* **Not affiliated** with Garmin or Jeppesen. "Garmin" and "D2" are trademarks of
  their respective owners.

## What this is (and is not)

* It uses **only** public-domain [OurAirports](https://ourairports.com/data/)
  data (released into the public domain / CC0).
* It produces an **unlocked** Garmin map. It does **not** read, copy or
  redistribute Garmin/Jeppesen data, and it does **not** forge or bypass any
  unlock code or signature — the map it makes simply needs none.
* The `.sum`, `.gma` and `.unl` files on your watch are left completely
  untouched.

## How it works

1. **Filter** OurAirports to the places you want.
2. **Compile** them into a Garmin map with [`mkgmap`](https://www.mkgmap.org.uk/).
3. **Reshape** that map so it carries the exact identity the firmware expects —
   mapset name `AIRPORTS`, search index `AIRPORT_.MDR`, the built-in map's id,
   and the on-device description — while keeping the TRE *lock flag* at `0x00`
   (unlocked).
4. **Write** `gmapprom.img`.

The watch's airport map turned out to be an ordinary, **unencrypted** Garmin
`DSKIMG` file (only the *authorisation* is protected, via the separate
`.unl`/`.gma` files, which we never touch). Because our replacement is unlocked,
it needs no authorisation. The gory details are documented in the source
comments — see [`garmin_img.py`](garmin_img.py).

## Requirements

* Python 3.8+
* [`mkgmap`](https://www.mkgmap.org.uk/) — `sudo apt install mkgmap` on Debian/Ubuntu
* `curl` (only for the first-run data download)

## Usage

```bash
# Fetches airports.csv automatically on first run.
./build_gmapprom.py --lean --country DE,AT,CH

# Central Europe + Spain (islands included, see the note on continents below):
./build_gmapprom.py --lean --country DE,AT,CH,FR,NL,BE,LU,CZ,PL,DK,ES

# All of Europe:
./build_gmapprom.py --lean --continent EU
```

Run `./build_gmapprom.py --help` for the full list of options.

### Selecting places

Three geographic selectors combine as a **union (OR)**:

| Option | Example | Meaning |
| --- | --- | --- |
| `--country` | `--country DE,AT,CH` | ISO country codes |
| `--continent` | `--continent EU` | `AF, AN, AS, EU, NA, OC, SA` |
| `--icao-prefix` | `--icao-prefix ED,LF` | ICAO prefixes (ED = Germany, LF = France…) |

These further constrain the result (**AND**): `--type`, `--bbox`, `--max`,
`--icao-only`.

> **Note on continents and overseas territories.** OurAirports classifies some
> territory by geography, not sovereignty — e.g. Spain's **Canary Islands are
> `AF`**, not `EU`. So `--continent EU` misses them. For complete national
> coverage, filter by **`--country`** (which catches every region of a country
> regardless of its continent tag), or add it as a union, e.g.
> `--continent EU --country ES`.

### `--lean` — the recommended balance

`--lean` is a preset equal to `--icao-only` plus zoom levels `0:24,1:20`. It:

* keeps only places with a 4-letter **ICAO-style code** (from `icao_code`,
  `ident` *or* `gps_code`, so small fields like `EDKI` are not dropped), and
* keeps the **search index full** so on-device search stays fast, while staying
  compact.

Rough sizes (ICAO-coded places, `--lean`): Germany-only ≈ 30 KB, Central Europe
≈ 65 KB, **all of Europe ≈ 205 KB** — smaller than the Garmin original's 716 KB
(which is worldwide). A **whole-world** build is much larger *and* mkgmap's
search index becomes unreliable at that scale — regional scope is recommended.

### Description / AIRAC cycle

The on-device map name defaults to `Airports <AIRAC>`, where `<AIRAC>` is the
AIRAC cycle in effect today (e.g. `2607`). Override with `--airac 2608` or
replace the whole string with `--description "..."`.

## Why it stays small (and how it compares to Garmin)

The Garmin original fits ~9,000 worldwide airports into 716 KB. Ours matches or
beats that because the size of an airport map comes down to a few things:

* **Labels** — irreducible, and we already match Garmin: only 4-letter ICAO
  codes, no full names (~10 bytes/airport).
* **Selection** — `--icao-only` mirrors Garmin's curated, ICAO-coded set instead
  of every OurAirports micro-site. Airport **count** is the main size driver.
* **Coordinate precision** — the big lever. mkgmap's default finest zoom (24) ≈
  2.4 m; airports do not need that. `--lean` uses resolution **22** (~10 m),
  which keeps the search index fully intact but shrinks the geometry massively
  (all of Europe drops from ~1.35 MB to ~205 KB). Going coarser than 22 breaks
  the search index, so 22 is the floor.

Per airport, our resolution-22 maps are actually a touch *more* compact than the
Garmin original (≈54 vs ≈79 bytes/airport). A whole-world build is only larger
than Garmin's because it can include ~2× more airfields; to get a worldwide map
*smaller* than Garmin's, narrow the selection, e.g.
`--type large_airport,medium_airport` (≈5,000 places, ≈490 KB).


## Installing on the watch

**Automatic** — build and install in one go (or install an existing map):

```bash
./build_gmapprom.py --lean --country DE,AT,CH --install
# or, separately:
./install_gmapprom.py gmapprom.img
```

The installer waits for the watch to appear over USB, verifies it is a Garmin
device (and warns if it is not a D2), makes a timestamped **backup** under
`~/d2-airports-backup/`, copies the new `gmapprom.img`, and removes leftover
files (a stray `gmapsupp.img`; add `--clean-stale` to also drop the now-mismatched
`gmapprom.sum`). It never uses root or raw block devices, always backs up first,
and asks for confirmation (skip with `--yes`, preview with `--dry-run`, eject
when done with `--eject`). `gmapprom.gma`/`.unl` are kept — the working setup
keeps them.

**Manual** — if you prefer to do it yourself:

```bash
cd /media/<user>/GARMIN/Garmin
mkdir -p ~/d2-backup && cp gmapprom.* ~/d2-backup/    # ← back up first!
cp /path/to/gmapprom.img ./gmapprom.img && sync
```

Leave `gmapprom.sum`, `gmapprom.gma` and `gmapprom.unl` untouched. To roll back,
copy the backup files back.

## Inspecting a map

```bash
./img_info.py gmapprom.img            # your build
./img_info.py /media/.../gmapprom.img # the watch's original
```

Shows signature, description, build date, block size, map id, lock flag and the
sub-file inventory with sizes — read-only.

## Limitations & honest notes

* Tested on the **original D2** (`006-B1551-00`). Other D2 variants may use a
  different airport-map id; read it with `img_info.py` and pass `--map-id`.
* Places appear as map **POIs / navigable points**. Whether they also populate
  every corner of the firmware's aviation UI depends on the firmware; test on
  your watch.
* On-device labels are the **ICAO code** (e.g. `EDDF`), never a full name -- this
  matches the Garmin original, whose database also stores only codes (~9.8 bytes
  per airport). Searching on the watch is therefore by ICAO code.
* mkgmap cannot match Garmin's extreme worldwide compactness — use a **regional**
  scope, which is what a watch wants anyway.

## Credits

* Airport data: [OurAirports](https://ourairports.com/) (public domain).
* Map compiler: [mkgmap](https://www.mkgmap.org.uk/) (GPL).

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
