#!/usr/bin/env python3
"""Measure the LLP v4 core footprint (RAM and flash) per target and profile.

For every target that has a toolchain available, this script compiles a minimal
translation unit that uses the whole v4 API and reports:

  - RAM: `sizeof(llp4_parser_t)`, `sizeof(llp4_tx_t)`, `sizeof(llp4_sink_t)` and
    the Profile R1 state (`llp4_rel_tx_t`, `llp4_rel_rx_t`), read from the
    object symbols (works for cross targets, no execution);
  - flash: the size delta between that unit and an identical one with empty
    function bodies, i.e. the code the core actually adds.

It also reports the parser-only flash (Gate 0 method: `probe.o` minus
`baseline.o`, `-Os -ffunction-sections`, no LTO): the complete parser state
machine without encoder or constant specialisation, which is the metric that
compares profiles fairly (`micro-bits` vs the `lite` profile).

Profiles:
  micro      - stats off, 16-nibble CRC (kept in flash on AVR)
  micro-bits - stats off, bitwise CRC (smallest flash)
  stats      - statistics counters on
  lite       - low-resource (lite) profile (LLP4_PROFILE_LITE=1, stats off,
               bitwise CRC; parser-only table)

Usage:
    python3 scripts/measure_v4.py                 # print the tables
    python3 scripts/measure_v4.py --update-readme # rewrite the README sections
    python3 scripts/measure_v4.py --check-readme  # fail if the README is stale
    python3 scripts/measure_v4.py --budget        # fail if a budget is exceeded

The budget gate is what CI runs: it fails if RAM or flash grows past
`BUDGET_*` below, so the numbers in the README cannot rot.
"""

from __future__ import annotations

import argparse
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INCLUDE = ROOT / "include"

README = ROOT / "README.md"
BEGIN_MARK = "<!-- LLP4-SIZE-TABLE:BEGIN -->"
END_MARK = "<!-- LLP4-SIZE-TABLE:END -->"
PARSER_BEGIN_MARK = "<!-- LLP4-PARSER-TABLE:BEGIN -->"
PARSER_END_MARK = "<!-- LLP4-PARSER-TABLE:END -->"

# Hard budgets for the smallest target (ATmega328P, stats off). CI fails if
# any of these are exceeded; the current numbers are printed by this script.
#  - avr_parser_ram / avr_tx_ram / avr_rel_*_ram: the core table, micro profile
#  - avr_flash: core flash (encode + parse + nibble CRC), micro profile
#  - avr_parser_flash: parser-only flash (Gate 0), full profile, bitwise CRC
#  - avr_lite_*: low-resource (lite) profile (timeout compiled out)
BUDGET = {
    "avr_parser_ram": 20,   # sizeof(llp4_parser_t), micro profile
    "avr_tx_ram": 8,        # sizeof(llp4_tx_t)
    "avr_rel_tx_ram": 76,   # sizeof(llp4_rel_tx_t), Profile R1 sender
    "avr_rel_rx_ram": 6,    # sizeof(llp4_rel_rx_t), Profile R1 receiver
    "avr_flash": 800,       # core code (encode + parse + nibble CRC table)
    "avr_parser_flash": 700,       # Gate 0 parser-only, micro-bits (full)
    "avr_lite_parser_ram": 16,     # sizeof(llp4_parser_t), lite profile
    "avr_lite_parser_flash": 550,  # Gate 0 parser-only, lite profile
}

# Tolerance when comparing the committed README table against a fresh
# measurement: different binutils versions can move a few bytes around.
TABLE_FLASH_TOLERANCE = 32

PROFILES = {
    "micro": ["-DLLP4_ENABLE_STATS=0", "-DLLP4_CRC_TABLE=1"],
    "micro-bits": ["-DLLP4_ENABLE_STATS=0", "-DLLP4_CRC_TABLE=0"],
    "stats": ["-DLLP4_ENABLE_STATS=1", "-DLLP4_CRC_TABLE=1"],
}

# Parser-only table (Gate 0 method): full profile with the smallest CRC, and
# the low-resource (lite) profile (llp-spec docs/LITE-PROFILE.md).
PARSER_PROFILES = {
    "micro-bits": ["-DLLP4_ENABLE_STATS=0", "-DLLP4_CRC_TABLE=0"],
    "lite": ["-DLLP4_ENABLE_STATS=0", "-DLLP4_CRC_TABLE=0",
             "-DLLP4_PROFILE_LITE=1"],
}

SOURCE = """\
#include "llp_v4.h"
#include "llp_v4_rel.h"

llp4_parser_t g_parser;
llp4_tx_t g_tx;
llp4_sink_t g_sink;
llp4_rel_tx_t g_rel_tx;
llp4_rel_rx_t g_rel_rx;

static void sink(void *ctx, uint8_t byte)
{
    (void)ctx;
    (void)byte;
}

size_t use_all(const uint8_t *in, uint8_t len, uint8_t *out, size_t cap,
               uint16_t now)
{
    llp4_parser_t p;
    int rc;
    uint8_t got;
    llp4_tx_t tx;
    uint8_t i;

    llp4_parser_init(&p, out, len, LLP4_DEFAULT_TIMEOUT_MS);
    rc = llp4_parser_feed(&p, in[0], now);
    if (rc == LLP4_EV_FRAME) {
        (void)llp4_parser_payload(&p, &got);
        (void)llp4_parser_channel(&p);
    }

    llp4_tx_begin(&tx, 1, len, sink, 0);
    for (i = 0; i < len; i++) {
        llp4_tx_byte(&tx, in[i]);
    }
    llp4_tx_end(&tx);

    return llp4_encode(1, in, len, out, cap) + (size_t)rc;
}
"""

BASELINE = """\
#include "llp_v4.h"

llp4_parser_t g_parser;
llp4_tx_t g_tx;
llp4_sink_t g_sink;

size_t use_all(const uint8_t *in, uint8_t len, uint8_t *out, size_t cap,
               uint16_t now)
{
    (void)in;
    (void)len;
    (void)out;
    (void)cap;
    (void)now;
    return 0;
}
"""

# Gate 0 parser-only measurement: the input byte is volatile and the parser is
# a global, so the compiler cannot specialise the state machine.
PARSER_SOURCE = """\
#include <stdint.h>
#include "llp_v4.h"

llp4_parser_t g_parser;
uint8_t g_payload[8];

volatile uint8_t g_in;
volatile uint8_t g_out;
volatile uint8_t g_chan;
volatile uint8_t g_len;

void probe_init(void)
{
    llp4_parser_init(&g_parser, g_payload, sizeof(g_payload), 300);
}

void probe_feed(void)
{
    int rc = llp4_parser_feed(&g_parser, g_in, (uint16_t)g_out);
    if (rc == LLP4_EV_FRAME) {
        uint8_t len;
        const uint8_t *data = llp4_parser_payload(&g_parser, &len);
        g_chan = llp4_parser_channel(&g_parser);
        g_len = len;
        g_out = data[0];
    }
}
"""

PARSER_BASELINE = """\
#include <stdint.h>
#include "llp_v4.h"

llp4_parser_t g_parser;
uint8_t g_payload[8];

volatile uint8_t g_in;
volatile uint8_t g_out;
volatile uint8_t g_chan;
volatile uint8_t g_len;

void probe_init(void)
{
    (void)g_parser;
}

void probe_feed(void)
{
    (void)g_in;
    (void)g_out;
}
"""


@dataclass
class Toolchain:
    name: str
    cc: str
    nm: str
    size: str
    flags: list[str]
    ram_note: str


def _find_platformio(tool: str, package: str) -> str | None:
    pattern = os.path.expanduser(f"~/.platformio/packages/{package}/bin/{tool}")
    matches = sorted(glob.glob(pattern))
    return matches[-1] if matches else None


def discover_toolchains(only: set[str] | None = None) -> list[Toolchain]:
    found: list[Toolchain] = []

    if only is None or "avr" in only:
        cc = _find_platformio("avr-gcc", "toolchain-atmelavr") or shutil.which("avr-gcc")
        if cc:
            base = str(Path(cc).parent)
            found.append(
                Toolchain(
                    name="ATmega328P",
                    cc=cc,
                    nm=f"{base}/avr-nm",
                    size=f"{base}/avr-size",
                    flags=["-mmcu=atmega328p"],
                    ram_note="AVR",
                )
            )

    if only is None or "arm" in only:
        cc = _find_platformio("arm-none-eabi-gcc", "toolchain-gccarmnoneeabi") or shutil.which(
            "arm-none-eabi-gcc"
        )
        if cc:
            base = str(Path(cc).parent)
            found.append(
                Toolchain(
                    name="ARM Cortex-M4",
                    cc=cc,
                    nm=f"{base}/arm-none-eabi-nm",
                    size=f"{base}/arm-none-eabi-size",
                    flags=["-mcpu=cortex-m4", "-mthumb"],
                    ram_note="ARM",
                )
            )

    if only is None or "host" in only:
        cc = shutil.which("cc") or shutil.which("gcc")
        if cc:
            found.append(
                Toolchain(
                    name="x86-64 (host)",
                    cc=cc,
                    nm="nm",
                    size="size",
                    flags=[],
                    ram_note="host",
                )
            )

    return found


def compile_object(toolchain: Toolchain, source: str, defines: list[str],
                   out_dir: Path, stem: str,
                   extra: list[str] | None = None) -> Path:
    src = out_dir / f"{stem}.c"
    obj = out_dir / f"{stem}.o"
    src.write_text(source, encoding="utf-8")
    cmd = [
        toolchain.cc,
        "-Os",
        "-std=c99",
        "-Wall",
        "-Wextra",
        "-I",
        str(INCLUDE),
        *toolchain.flags,
        *defines,
        *(extra or []),
        "-c",
        str(src),
        "-o",
        str(obj),
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return obj


def text_size(toolchain: Toolchain, obj: Path) -> int:
    """Sum every `.text*` section (with -ffunction-sections there are many)."""
    out = subprocess.run([toolchain.size, "-A", str(obj)], check=True,
                         capture_output=True, text=True).stdout
    total = 0
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith(".text"):
            total += int(parts[1])
    return total


def symbol_sizes(toolchain: Toolchain, obj: Path) -> dict[str, int]:
    out = subprocess.run([toolchain.nm, "-S", str(obj)], check=True,
                         capture_output=True, text=True).stdout
    sizes: dict[str, int] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[3] in (
            "g_parser", "g_tx", "g_sink", "g_rel_tx", "g_rel_rx"
        ):
            sizes[parts[3]] = int(parts[1], 16)
    return sizes


def measure(toolchains: list[Toolchain]) -> list[dict]:
    rows: list[dict] = []
    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp)
        for toolchain in toolchains:
            for profile, defines in PROFILES.items():
                full = compile_object(toolchain, SOURCE, defines, out_dir,
                                      f"full_{profile}_{toolchain.ram_note}")
                base = compile_object(toolchain, BASELINE, defines, out_dir,
                                      f"base_{profile}_{toolchain.ram_note}")
                sizes = symbol_sizes(toolchain, full)
                rows.append(
                    {
                        "target": toolchain.name,
                        "profile": profile,
                        "parser": sizes.get("g_parser", 0),
                        "tx": sizes.get("g_tx", 0),
                        "sink": sizes.get("g_sink", 0),
                        "rel_tx": sizes.get("g_rel_tx", 0),
                        "rel_rx": sizes.get("g_rel_rx", 0),
                        "flash": text_size(toolchain, full) - text_size(toolchain, base),
                    }
                )
    return rows


def measure_parser(toolchains: list[Toolchain]) -> list[dict]:
    """Gate 0 parser-only measurement (probe.o minus baseline.o, no LTO)."""
    rows: list[dict] = []
    extra = ["-ffunction-sections", "-fdata-sections"]
    with tempfile.TemporaryDirectory() as tmp:
        out_dir = Path(tmp)
        for toolchain in toolchains:
            for profile, defines in PARSER_PROFILES.items():
                probe = compile_object(toolchain, PARSER_SOURCE, defines, out_dir,
                                       f"pprobe_{profile}_{toolchain.ram_note}",
                                       extra)
                base = compile_object(toolchain, PARSER_BASELINE, defines, out_dir,
                                      f"pbase_{profile}_{toolchain.ram_note}",
                                      extra)
                sizes = symbol_sizes(toolchain, probe)
                rows.append(
                    {
                        "target": toolchain.name,
                        "profile": profile,
                        "parser": sizes.get("g_parser", 0),
                        "flash": text_size(toolchain, probe) - text_size(toolchain, base),
                    }
                )
    return rows


def markdown_table(rows: list[dict]) -> str:
    lines = [
        "| Target | Profile | `sizeof(parser)` | `sizeof(tx)` | "
        "`sizeof(rel_tx)` | `sizeof(rel_rx)` | Core flash |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            f"| {row['target']} | `{row['profile']}` | {row['parser']} B | "
            f"{row['tx']} B | {row['rel_tx']} B | {row['rel_rx']} B | "
            f"{row['flash']} B |"
        )
    lines.append("")
    lines.append(
        "_Generated by `scripts/measure_v4.py`. \"Core flash\" is the code the "
        "v4 core adds over an empty build (encode + parse + CRC), not a full "
        "application; the `rel_*` columns are the Profile R1 state, which adds "
        "no flash unless a side is used._"
    )
    return "\n".join(lines)


def parser_markdown_table(rows: list[dict]) -> str:
    lines = [
        "| Target | Profile | `sizeof(parser)` | Parser flash |",
        "|---|---|---:|---:|",
    ]
    for row in rows:
        lines.append(
            f"| {row['target']} | `{row['profile']}` | {row['parser']} B | "
            f"{row['flash']} B |"
        )
    lines.append("")
    lines.append(
        "_Generated by `scripts/measure_v4.py`. Parser-only flash is the Gate 0 "
        "delta (`probe.o` minus `baseline.o`, `-Os -ffunction-sections`, no "
        "LTO): the complete parser state machine, without encoder or constant "
        "specialisation. `micro-bits` is the full profile with the bitwise "
        "CRC; `lite` is the low-resource (lite) profile "
        "(`LLP4_PROFILE_LITE=1`, timeout compiled out)._"
    )
    return "\n".join(lines)


def _replace_section(begin: str, end: str, table: str) -> None:
    text = README.read_text(encoding="utf-8")
    if begin not in text or end not in text:
        raise SystemExit(f"README.md is missing {begin} / {end} markers")
    pattern = re.compile(
        re.escape(begin) + r".*?" + re.escape(end), re.DOTALL
    )
    text = pattern.sub(lambda _m: f"{begin}\n{table}\n{end}", text)
    README.write_text(text, encoding="utf-8")


def _read_section(begin: str, end: str) -> str | None:
    text = README.read_text(encoding="utf-8")
    pattern = re.compile(
        re.escape(begin) + r"\n(.*?)\n" + re.escape(end), re.DOTALL
    )
    match = pattern.search(text)
    return match.group(1) if match else None


def update_readme(table: str, parser_table: str) -> None:
    _replace_section(BEGIN_MARK, END_MARK, table)
    _replace_section(PARSER_BEGIN_MARK, PARSER_END_MARK, parser_table)
    print("README.md updated")


def readme_table() -> str | None:
    return _read_section(BEGIN_MARK, END_MARK)


def readme_parser_table() -> str | None:
    return _read_section(PARSER_BEGIN_MARK, PARSER_END_MARK)


def _parse_table(text: str) -> dict[tuple[str, str], tuple[int, int, int, int, int]]:
    rows: dict[tuple[str, str], tuple[int, int, int, int, int]] = {}
    for line in text.splitlines():
        if not line.startswith("|") or line.startswith("|---"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) != 7 or cells[0] == "Target":
            continue
        target, profile = cells[0], cells[1].strip("`")
        rows[(target, profile)] = (
            int(cells[2].split()[0]),
            int(cells[3].split()[0]),
            int(cells[4].split()[0]),
            int(cells[5].split()[0]),
            int(cells[6].split()[0]),
        )
    return rows


def compare_tables(committed: str, generated: str) -> list[str]:
    old = _parse_table(committed)
    new = _parse_table(generated)
    problems: list[str] = []

    if set(old) != set(new):
        missing = set(old) - set(new)
        extra = set(new) - set(old)
        if missing:
            problems.append(f"rows missing from the new measurement: {sorted(missing)}")
        if extra:
            problems.append(f"rows not present in the README: {sorted(extra)}")

    for key in sorted(set(old) & set(new)):
        old_parser, old_tx, old_rel_tx, old_rel_rx, old_flash = old[key]
        new_parser, new_tx, new_rel_tx, new_rel_rx, new_flash = new[key]
        label = f"{key[0]} / {key[1]}"
        if old_parser != new_parser:
            problems.append(f"{label}: parser {old_parser} -> {new_parser} B")
        if old_tx != new_tx:
            problems.append(f"{label}: tx {old_tx} -> {new_tx} B")
        if old_rel_tx != new_rel_tx:
            problems.append(f"{label}: rel_tx {old_rel_tx} -> {new_rel_tx} B")
        if old_rel_rx != new_rel_rx:
            problems.append(f"{label}: rel_rx {old_rel_rx} -> {new_rel_rx} B")
        if abs(old_flash - new_flash) > TABLE_FLASH_TOLERANCE:
            problems.append(
                f"{label}: flash {old_flash} -> {new_flash} B "
                f"(tolerance {TABLE_FLASH_TOLERANCE})"
            )
    return problems


def _parse_parser_table(text: str) -> dict[tuple[str, str], tuple[int, int]]:
    rows: dict[tuple[str, str], tuple[int, int]] = {}
    for line in text.splitlines():
        if not line.startswith("|") or line.startswith("|---"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) != 4 or cells[0] == "Target":
            continue
        target, profile = cells[0], cells[1].strip("`")
        rows[(target, profile)] = (
            int(cells[2].split()[0]),
            int(cells[3].split()[0]),
        )
    return rows


def compare_parser_tables(committed: str, generated: str) -> list[str]:
    old = _parse_parser_table(committed)
    new = _parse_parser_table(generated)
    problems: list[str] = []

    if set(old) != set(new):
        missing = set(old) - set(new)
        extra = set(new) - set(old)
        if missing:
            problems.append(
                f"parser rows missing from the new measurement: {sorted(missing)}"
            )
        if extra:
            problems.append(f"parser rows not present in the README: {sorted(extra)}")

    for key in sorted(set(old) & set(new)):
        label = f"{key[0]} / {key[1]} (parser)"
        if old[key][0] != new[key][0]:
            problems.append(
                f"{label}: parser RAM {old[key][0]} -> {new[key][0]} B"
            )
        if abs(old[key][1] - new[key][1]) > TABLE_FLASH_TOLERANCE:
            problems.append(
                f"{label}: parser flash {old[key][1]} -> {new[key][1]} B "
                f"(tolerance {TABLE_FLASH_TOLERANCE})"
            )
    return problems


def check_budget(rows: list[dict], parser_rows: list[dict],
                 toolchains: list[Toolchain]) -> int:
    if not any(t.ram_note == "AVR" for t in toolchains):
        print("budget: AVR toolchain not found, skipping gate")
        return 0

    failures: list[str] = []
    for row in rows:
        if row["target"] != "ATmega328P":
            continue
        if row["profile"] == "micro":
            if row["parser"] > BUDGET["avr_parser_ram"]:
                failures.append(
                    f"parser RAM {row['parser']} B > {BUDGET['avr_parser_ram']} B"
                )
            if row["tx"] > BUDGET["avr_tx_ram"]:
                failures.append(f"tx RAM {row['tx']} B > {BUDGET['avr_tx_ram']} B")
            if row["rel_tx"] > BUDGET["avr_rel_tx_ram"]:
                failures.append(
                    f"rel_tx RAM {row['rel_tx']} B > "
                    f"{BUDGET['avr_rel_tx_ram']} B"
                )
            if row["rel_rx"] > BUDGET["avr_rel_rx_ram"]:
                failures.append(
                    f"rel_rx RAM {row['rel_rx']} B > "
                    f"{BUDGET['avr_rel_rx_ram']} B"
                )
            if row["flash"] > BUDGET["avr_flash"]:
                failures.append(f"flash {row['flash']} B > {BUDGET['avr_flash']} B")

    for row in parser_rows:
        if row["target"] != "ATmega328P":
            continue
        if row["profile"] == "micro-bits":
            if row["flash"] > BUDGET["avr_parser_flash"]:
                failures.append(
                    f"parser flash (full) {row['flash']} B > "
                    f"{BUDGET['avr_parser_flash']} B"
                )
        if row["profile"] == "lite":
            if row["parser"] > BUDGET["avr_lite_parser_ram"]:
                failures.append(
                    f"lite parser RAM {row['parser']} B > "
                    f"{BUDGET['avr_lite_parser_ram']} B"
                )
            if row["flash"] > BUDGET["avr_lite_parser_flash"]:
                failures.append(
                    f"lite parser flash {row['flash']} B > "
                    f"{BUDGET['avr_lite_parser_flash']} B"
                )

    if failures:
        print("BUDGET EXCEEDED:")
        for failure in failures:
            print("  -", failure)
        return 1

    print("budget OK (ATmega328P, micro + lite profiles)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update-readme", action="store_true")
    parser.add_argument("--check-readme", action="store_true")
    parser.add_argument("--budget", action="store_true")
    parser.add_argument(
        "--toolchains",
        default="avr,host",
        help="comma separated: avr,arm,host (default: avr,host, for CI "
        "determinism; add 'arm' locally for the Cortex-M row)",
    )
    args = parser.parse_args()

    only = {name.strip() for name in args.toolchains.split(",") if name.strip()}
    toolchains = discover_toolchains(only)
    if not toolchains:
        print("no toolchains found")
        return 2

    rows = measure(toolchains)
    table = markdown_table(rows)
    parser_rows = measure_parser(toolchains)
    parser_table = parser_markdown_table(parser_rows)

    if args.update_readme:
        update_readme(table, parser_table)
        print(table)
        print()
        print(parser_table)
        return 0

    if args.check_readme:
        problems: list[str] = []
        current = readme_table()
        if current is None:
            print("README.md: size table markers not found")
            return 1
        problems.extend(compare_tables(current, table))
        current_parser = readme_parser_table()
        if current_parser is None:
            print("README.md: parser table markers not found")
            return 1
        problems.extend(compare_parser_tables(current_parser, parser_table))
        if problems:
            print("README.md size tables are stale; run --update-readme")
            for problem in problems:
                print("  -", problem)
            return 1
        print("README.md size tables match the measurement")
        return 0

    print(table)
    print()
    print(parser_table)

    if args.budget:
        return check_budget(rows, parser_rows, toolchains)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
