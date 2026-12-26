# Testing Guide — LLP wire 4.0.0

Everything runs on the host (PlatformIO `native` environment) plus two support
checks: the AVR example is cross-compiled with `avr-gcc` and the memory budget is
measured with the same toolchain. No hardware is needed.

## Prerequisites

```bash
pip install platformio
# optional, for the AVR example and the memory budget:
#   avr-gcc/avr-size come from the PlatformIO AVR toolchain (installed on first
#   `pio run -e arduino_uno`) or from your distro (gcc-avr / avr-libc).
# optional, for coverage: lcov
```

## Gate

One command runs everything CI runs:

```bash
pio test -e test && \
pio test -e test_bits && \
pio test -e test_lite && \
python3 scripts/check_corpus.py && \
sh scripts/check_robustness.sh && \
sh scripts/check_examples.sh && \
python3 scripts/measure_v4.py --budget
```

`test_bits` is the same suite compiled with `LLP4_CRC_TABLE=0`: without it the
bitwise branch of `llp4_crc16_update()` would never run in CI. `test_lite`
compiles the suite for the low-resource profile (`LLP4_PROFILE_LITE=1`, also
bitwise CRC): the three timeout-specific tests are excluded,
`test_v4_lite_ignores_gaps` is added and the decode-vector test skips the eight
cases that expect `LLP_ERR_TIMEOUT` (full-only). All three builds are anchored
to the normative KAT (`"123456789"` → `0x29B1`, SPEC-v4 §4).

## Unit and conformance suite

```bash
pio test -e test          # 50 test cases
pio test -e test_bits     # 50 test cases, bitwise CRC
pio test -e test_lite     # 48 test cases, lite profile (bitwise CRC)
pio test -e test -v       # with the Unity output of every case
pio test -e test --filter test_v4_rel   # one suite
```

Current result: **50 test cases, 50 succeeded** in `test` and `test_bits`, and
**48 test cases, 48 succeeded** in `test_lite`. The counts are derived, not
remembered:

```bash
grep -c 'RUN_TEST(' test/test_main.c                              # 51 registered lines
grep -c '^void test_' test/test_v4.c test/test_v4_ring.c test/test_v4_rel.c   # 18, 6, 27
```

Of the 51 registered lines, `test_v4_lite_ignores_gaps` is lite-only and the
three timeout tests (`test_v4_parser_init_clamps_timeout`,
`test_v4_timeout_wraps_at_16_bits`, `test_v4_timeout_while_waiting_for_magic2`)
are full-only: `test`/`test_bits` run 50 cases (17 + 6 + 27) and `test_lite`
runs 48 (15 + 6 + 27).

| Suite | Tests | Focus |
|---|---:|---|
| `test/test_v4.c` | 17 (15 in lite) | Core behaviour + both corpus tables (`llp4_vec_encode[]`, `llp4_vec_decode[]`) |
| `test/test_v4_ring.c` | 6 | SPSC ring helper |
| `test/test_v4_rel.c` | 27 | Profile R1 state machines + conformance traces T1–T9 |

`test_v4.c` walks the generated fixture row by row: each encode row checks the
streaming writer and the buffer wrapper against the expected frame, each decode
row feeds its per-byte steps (with `dt_ms`) and asserts the delivered frames, the
error codes in order, and — with `LLP4_ENABLE_STATS=1`, which `platformio.ini`
sets — the timeout and error counters. Two pins at the top of those tests
(`60` encode, `101` decode) make a truncated fixture fail loudly instead of
passing vacuously.

What the fixture covers, why 161 of 170 cases, and the nine Profile R1 cases that
`--emit-c` does not emit yet: [`docs/CONFORMANCE.md`](docs/CONFORMANCE.md).

## Corpus and fixture pins

```bash
python3 scripts/check_corpus.py      # manifest + fixture hash (+ regeneration if ../llp-spec exists)
sh scripts/sync_corpus.sh            # re-vendor from ../llp-spec and rebuild the fixture
```

`check_corpus.py` is offline-safe: without a `llp-spec` checkout it verifies the
vendored manifest and `FIXTURE.sha256`, and prints a note instead of failing. With
`../llp-spec` present it also proves that `build_vectors.py --emit-c` reproduces
the committed header byte for byte.

## Robustness

```bash
sh scripts/check_robustness.sh
```

Two gates, both built with `-fsanitize=address,undefined`:

- **Property fuzzer** (`tools/fuzz_v4.c`): four input distributions, five
  wire/parser invariants, 100 000 inputs (seed 1) with the CRC table, 20 000
  with the bitwise CRC (`LLP4_CRC_TABLE=0`) and 20 000 with the lite profile
  (`LLP4_PROFILE_LITE=1`, also bitwise CRC). Each campaign is followed by
  20 000 random R1 command/ACK/HELLO + ring push/pop interleavings (invariants
  6–8: delivery bytes, retransmission identity/bounds, FIFO order).
- **Noise channel** (`tools/noise_report.c`): bit flips, drops, inserts and bursts
  over 400 frames per scenario, plus a false-accept run over pure random bytes.
  The table in `docs/ROBUSTNESS.md` must match the measurement, so a regression in
  either direction fails the script. The report also runs for the lite profile
  (`LLP4_PROFILE_LITE=1`): the measured table is identical, so the same
  `docs/ROBUSTNESS.md` table is checked for both.

## Examples

```bash
sh scripts/check_examples.sh
```

Builds `examples/v4/avr_baremetal` with `avr-gcc` (`avr-size` prints the footprint)
and compiles/runs `examples/v4/host_posix --selftest` (roundtrips + noise).

## Memory footprint

```bash
python3 scripts/measure_v4.py            # print the table
python3 scripts/measure_v4.py --budget   # CI gate: AVR parser/tx/rel_*/flash
python3 scripts/measure_v4.py --check-readme --toolchains avr,host
```

Budgets (ATmega328P, `micro` profile, stats off): parser ≤ 20 B, tx ≤ 8 B,
`rel_tx` ≤ 76 B, `rel_rx` ≤ 6 B, core flash ≤ 800 B; parser-only Gate 0 flash
(full, bitwise CRC) ≤ 700 B. Lite profile: parser ≤ 16 B and parser-only Gate 0
flash ≤ 550 B. `src/llp_v4_check.c` carries the compile-time twin of the RAM
budgets (full and lite, with and without stats), so the AVR cross-build fails
as soon as the AVR struct grows past one of them.

## Cross-compilation smoke

```bash
pio run -e arduino_uno     # compiles src/llp_v4_check.c for every environment
pio run -e esp8266
```

`src/llp_v4_check.c` is a compile smoke test: it instantiates the state and calls
the API, it is not an application.

## Coverage

`platformio.ini` passes `-coverage` and loads `scripts/platformio_coverage.py`, so
`pio test -e test` leaves `.gcda` files in `.pio/build/test`.

```bash
lcov --capture --directory .pio/build/test --output-file coverage/lcov.info \
     --ignore-errors inconsistent
lcov --remove coverage/lcov.info '*/libdeps/*' '*/Unity/*' \
     --output-file coverage/lcov.info --ignore-errors inconsistent,unused
genhtml coverage/lcov.info --output-directory coverage/html
```

`coverage/` is gitignored; CI uploads `coverage/lcov.info` to Codecov.

## Debugging

```bash
pio test -e test -vvv               # compiler and link lines
pio test -e test --filter test_v4_rel   # one suite by source file name
```

A failing vector names its `id` in the assertion message (`TEST_ASSERT_*_MESSAGE`
uses `c->id`), so the message points at the JSON case in `spec/vectors/v4/`.
Do not edit the fixture or the JSON by hand: see `docs/CONFORMANCE.md`,
"When a case fails".
