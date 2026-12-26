# LLP v4 — low-resource (lite) profile (implementation plan)

**Status:** Phases 1–4 complete; release `v4.1.0` (wire `v4.0.0` unchanged; see
`include/llp_v4.h`, §7 and §8). Consumers migrated (grbl-llp #32,
esp8266-llp-bridge #8, llp-protocol-java parity, led-attiny13 handoff).

**Wire:** unchanged. The lite profile speaks **wire v4.0.0** — the normative
specification remains
[`llp-spec/docs/SPEC-v4.md`](https://github.com/flamicomm/llp-spec/blob/main/docs/SPEC-v4.md)
(vendored here as the pointer `docs/SPEC-v4.md`). It is a **minor, opt-in
library feature (release 4.1.0)**: no major bump, no dual-format mode, lite
and full v4 nodes interoperate on the same bus. Decision record:
[ADR-012](../DECISIONS.md).

**Companion document (non-normative profile guide):**
[`llp-spec/docs/LITE-PROFILE.md`](https://github.com/flamicomm/llp-spec/blob/main/docs/LITE-PROFILE.md).

---

## 1. Problem

LLP v4 fits an ATmega328P with room to spare, but a 1 KB-flash MCU spends
most of its program memory on the parser. The reference bench is the
ATtiny13A LED-dimmer node (`led-attiny13`, DIP-8, 1 KB flash / 64 B RAM):
its complete receive-only firmware (parser + software UART + OSCCAL
calibration + PWM + fade + channel addressing) sits at **1016 B of 1024**,
leaving no room for anything else.

### Where the parser flash goes

Reference measurement, 2026-12-26, `avr-gcc 7.3.0 -Os`, **no LTO**, Gate 0
method (`probe.c` minus `baseline.c`), target `attiny13a`. Re-derive with:

```bash
CC=~/.platformio/packages/toolchain-atmelavr/bin/avr-gcc
SIZE=~/.platformio/packages/toolchain-atmelavr/bin/avr-size
FLAGS="-mmcu=attiny13a -Os -std=c99 -Wall -Wextra -ffunction-sections \
       -fdata-sections -DLLP4_CRC_TABLE=0 -DLLP4_ENABLE_STATS=0 -I."
$CC $FLAGS -c probe.c    -o probe.o
$CC $FLAGS -c baseline.c -o baseline.o
$SIZE probe.o baseline.o     # parser = text(probe) - text(baseline)
```

| Component | Reference size | Note |
|---|---:|---|
| `llp4_parser_feed` | ~554 B | 86 % of the parser |
| ↳ state machine + struct writes | ~350 B | per-byte stores plus the `begin`/`fail`/`discard` resync routines (~6–8 stores each) |
| ↳ escape / byte stuffing | ~110 B | the three escape paths (resync, literal, sync error) |
| ↳ inter-byte timeout | ~90 B | 16-bit compare + full discard + magic re-examination |
| `llp4_parser_init` (guards) | ~60 B | the led-attiny13 firmware already bypasses it with a manual init (~40 B) |
| CRC (bitwise update + seed) | ~40 B | cheap; not worth touching |
| **Parser total** | **~642 B** | vs the full core documented for ATmega328P by `scripts/measure_v4.py` |

The conclusion that shapes the lite profile: the cost is **not the framing,
the CRC or the stuffing rule** — it is the state bookkeeping and the
resynchronisation routines.

## 2. What the lite profile is / is not

**Is:** a documented **low-resource profile** ("lite") implemented as
opt-in compile-time options on the same protocol, plus the usual
conformance evidence. The default ("full") profile stays byte-identical in
behaviour to 4.0.0.

**Is not:** a wire change. Magic, `LEN`, `CHANNEL`, CRC16-CCITT-FALSE,
stuffing, resync semantics, error codes and the channel conventions are
exactly v4. Nothing on the bus changes and no negotiation exists or is
needed.

## 3. Proposed optimizations (profile `lite`)

Estimated savings are for `attiny13a`, Gate 0 method; re-derive after
implementing each one.

| # | Change | Est. saving | Observable change |
|---|---|---:|---|
| 1 | Inter-byte timeout **opt-out** (`LLP4_TIMEOUT_MS=0` disables the check) | ~90 B, −2 B RAM | **Yes (the only one):** no `LLP_ERR_TIMEOUT`. A truncated frame is discarded at the next magic/resync instead of by timeout. CRC protection is unaffected: nothing partial is ever delivered. |
| 2 | **Unified resync reset**: one minimal-state reset routine instead of separate `begin`/`fail`/`discard` bodies with repeated stores | ~30–50 B | None: same error codes, same order of events |
| 3 | **Guard-free init** in the lite profile (guards stay in `full`) | ~20 B | None (the init contract stays documented; `full` keeps the runtime guards) |
| 4 | **`error` only on failure** (no `p->error = LLP4_OK` store on every byte) | ~10–20 B | None |
| 5 | **Bitwise CRC recommended** for lite (`LLP4_CRC_TABLE=0`); the header keeps `LLP4_CRC_TABLE` default 1 in both profiles | ~84 B vs nibble table | None on the wire |
| 6 | Optional 8-bit saturated `now_ms` compare when a timeout is kept | ~10–20 B | None (wrap-safe semantics documented) |

**Reference target:** parser ~642 B → **~450–500 B**; the led-attiny13
complete firmware would drop from ~1016 B to **~820–860 B**, opening room
for application features (ACK, EEPROM) on the same MCU.

### What is deliberately NOT proposed

- Dropping byte stuffing, a shorter/new magic, CRC8, or a header without
  `LEN`: every one changes the wire, forces a major bump, breaks v4 nodes
  on the same bus, and re-incurs the ADR-009 migration cost for savings
  the profile achieves without touching a byte.
- Changing resync/error semantics: the corpus is the contract; the lite
  profile must still pass it (minus the `LLP_ERR_TIMEOUT` cases of `timing.json`
  when disabled).
- Touching Profile R1: out of scope of the low-resource profile.

## 4. Phases

### Phase 1 — measurement of variants (no public code changes)

In a scratch area (`temp/lite_test/` or equivalent, never committed):

1. Variant A: timeout check compiled out → measure.
2. Variant B: A + unified resync reset → measure.
3. Variant C: B + guard-free init → measure.
4. Variant D: C + error-store-on-failure-only → measure.
5. Every variant must reproduce the vendored corpus
   (`spec/vectors/v4/`) exactly — same frames, same error codes, same
   order — except the `LLP_ERR_TIMEOUT` cases of `timing.json` when the
   timeout is disabled.
6. Measure on three targets: `attiny13a` (Gate 0 method), ATmega328P and
   host (`scripts/measure_v4.py --budget`).

### Phase 2 — implementation

- Decide **macro in the same header** (`LLP4_PROFILE_LITE`, like
  `LLP4_CRC_TABLE` / `LLP4_ENABLE_STATS`) **vs a separate header**
  (`llp_v4_lite.h`). Default recommendation: macro, same header; fall back
  to the split only if `#ifdef` density hurts readability. This decision
  is made **after** Phase 1 numbers exist.
- Update `scripts/measure_v4.py` (measure the lite profile too, update the
  README table, extend `--budget` gates), `src/llp_v4_check.c` (static
  asserts for the lite profile), and the Python reference
  `scripts/llp_v4.py` (same profile switches + `--self-test`).
- New test environment `pio test -e test_lite`; the full suite keeps
  running in `test` and `test_bits`.
- Fuzzer, `check_robustness.sh`, `check_examples.sh` and corpus checks run
  for both profiles.

### Phase 3 — normative/documentation side (llp-spec)

- `llp-spec/docs/LITE-PROFILE.md` (already written with this plan) is
  updated with the measured numbers **obtained by command**, never from memory.
- `docs/SPEC-v4.md` stays the normative wire spec; the profile document is
  explicitly non-normative.
- CHANGELOG entry in `llp-protocol` (`llp-spec` has no changelog).

### Phase 4 — consumer migration (one PR per consumer, after the library PR)

| Consumer | Action |
|---|---|
| `grbl-llp` (ATmega328P) | Evaluate lite; measure before/after with `scripts/measure_v4.py`-style budgeting in the consumer; run its suite; upgrade the vendored header. |
| `esp8266-llp-bridge` | Usually stays on `full` (resources are ample); upgrade header for API parity. |
| `llp-protocol-java` | Parity review only; the profile is a C concern. No wire change → no Java change unless the API surface moves. |
| `led-attiny13` (ATtiny13A) | Re-vendor `include/llp_v4.h`, enable the lite profile, re-measure the firmware, re-flash and re-run the full bench (calib/ramp/set/fade/noise/trunc/broadcast). |
| CNC end-to-end | G-code + noise soak with mixed v4 and lite builds on the same bus: frames delivered, error codes, resync behaviour identical. |

### Phase 5 — release

- One PR per repository, squashed to `dev` (protected branches, no direct
  commits).
- In the release commit: `library.properties` `version=4.1.0` and
  `CHANGELOG.md` `[Unreleased]` → `[4.1.0]` (the Arduino publish workflow
  fails unless the tag matches `library.properties`).
- Release `dev → main` with an annotated tag (`v4.1.0` — the **minor
  library** version; the wire version stays 4.0.0 everywhere).
- Post-release: the `llp-spec` `drift-watch` follows `dev` by default
  (llp-spec #8); set the `LLP_PROTOCOL_REF` repository variable to `main`
  if it should track the released branch only (they are equal once `main`
  lands).
- CI green: tests (full/lite/bits), fuzzer, robustness, corpus pins,
  budgets, examples, Java (if applicable).

## 5. Risks and acceptance criteria

- **Conformance:** the lite profile must deliver exactly the frames and
  error codes the corpus demands, in order, in every case except the
  `LLP_ERR_TIMEOUT` cases of `timing.json` when the timeout is disabled
  (those are documented as **full-only**; the other `timing.json` cases
  still apply — see `LITE-PROFILE.md`).
- **`#ifdef` density:** the header must stay readable; the split-header
  fallback exists precisely for this risk.
- **Budget gates:** never relax a gate without a measured justification
  (AGENTS). New lite gates are added, existing full gates are untouched.
- **No volatile numbers in docs:** every size cited in documentation must
  come with the command that produces it.
- **No corpus edits by hand:** lite-specific vectors, if ever needed, are
  added through `llp-spec/tools/build_vectors.py`.

## 6. Open questions (to resolve in Phase 1/2)

1. Macro in `llp_v4.h` vs separate `llp_v4_lite.h` — decided after
   measurement.
2. Does the unified resync reset keep `LLP_ERR_SYNC` ordering byte-exact on
   the corpus? (Must be yes; if not, the variant is rejected.)
3. Should the lite profile also offer the 8-bit saturated timeout (item 6)
   or only the off switch (item 1)? Bench feedback decides.
4. Versioning: the library release tag with the wire pinned at 4.0.0 —
   resolved in §7 (minor release `v4.1.0`, no `v5`).

## 7. Phase 1 results (measured, 2026-12-26)

Method: scratch variants of `include/llp_v4.h` (never committed), `avr-gcc
7.3.0 -Os`; parser-only flash is the Gate 0 delta (`probe.o` minus
`baseline.o`, no LTO) on ATtiny13A / ATmega328P, and the same method with the
host `cc`. Conformance: the vendored corpus fixture
(`test/v4_vectors_generated.h`, 60 encode + 101 decode cases) run against
each variant. Variants:

- **A** — inter-byte timeout compiled out; `timeout_ms` and `last_byte_time`
  fields removed (the `llp4_parser_init` signature is unchanged, the argument
  is ignored).
- **B** — A + one `static inline` reset routine (`llp4_parser_reset_frame`)
  shared by discard/begin/fail.
- **C** — B + guard-free `llp4_parser_init`.
- **D** — C + `p->error` written only on failure.

| Variant | ATtiny13A parser | Δ | RAM | ATmega328P parser | Δ | host parser | Δ | Corpus |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| v4 baseline | 642 B | — | 17 B | 656 B | — | 745 B | — | 60/60 enc, 101/101 dec |
| A (timeout off) | 550 B | −92 | 13 B | 564 B | −92 | 678 B | −67 | 60/60, 93/93* |
| B (A + unified reset, `static inline`) | **494 B** | **−148** | **13 B** | **510 B** | **−146** | **632 B** | **−113** | 60/60, 93/93* |
| C (B + guard-free init) | 494 B | −148 | 13 B | 510 B | −146 | 632 B | −113 | 60/60, 93/93* |
| D (C + error only on failure) | 490 B | −152 | 13 B | 506 B | −150 | 625 B | −120 | 60/60, 93/93* |

\* The 8 decode cases whose expected errors include `LLP_ERR_TIMEOUT` are
skipped when the timeout is disabled (documented full-only). All other cases —
including the 4 `timing.json` cases that do not expect a timeout — pass
unchanged, with identical frames, error codes and ordering.

Findings:

- **A+B is the lite profile**: 494 B on ATtiny13A (−148 B, −23 %), 510 B on
  ATmega328P (−146 B), 632 B on the host (−113 B); RAM 13 B (−4 B). On the
  reference ATtiny13A firmware (1016 B) the parser saving would leave roughly
  ~150 B free (estimate; re-derive after Phase 4 integration).
- **Guard-free init (C) is dropped**: the guards fold away when `init` is
  called with constant arguments (0 B on Gate 0) and cost only 8 B when called
  with runtime arguments — not worth removing the NULL-buffer and timeout
  clamp contracts. Keep the guards in both profiles.
- **Error-only-on-failure (D) is dropped**: 4 B (ATtiny13A/ATmega328P), 7 B
  (host) at the cost of `p->error` being stale after a successful byte and a
  C-suite assertion (`p.error == LLP4_OK` on success) that would need a
  profile branch. Keep the v4 semantics.
- **Unified reset (B)** is portable C99 as `static inline` (no warnings, no
  GCC attribute needed): GCC at `-Os` still emits one out-of-line copy and
  calls it from the three sites.
- **Measurement caveat**: the `scripts/measure_v4.py` "core flash" source
  feeds a single byte from a freshly initialized parser, so GCC specializes
  the inlined parser (the core figure is smaller than the parser alone). For
  profile comparisons use the Gate 0 parser-only method; the `measure_v4.py`
  table remains the reference for the full profile as published.
- **Open questions resolved**: (1) macro in the same header
  (`LLP4_PROFILE_LITE`, the diff is a handful of `#if` regions) — no separate
  header needed; (2) the corpus is exact on A+B (93/93 + 60/60, zero
  failures); (3) no 8-bit timeout variant — the lite profile only offers the
  timeout opt-out; (4) release naming resolved: minor library release
  `v4.1.0`, wire 4.0.0 (no `v5` generation).

## 8. Handoff — current state, next steps, working rules

### Repositories and branches (all work merged; release `v4.1.0`)

| Repo | Merged work |
|---|---|
| `llp-protocol` | #19 lite profile (squashed to `dev`, `1071328`); release PR for `v4.1.0` |
| `llp-spec` | #7 `LITE-PROFILE.md` + Python reference (`d680af1`); #8 reference pin + drift-watch fallback `dev` (`8c6c8d4`) |
| consumers | grbl-llp #32 (full, header + vendor pin/check), esp8266-llp-bridge #8 (full, header + `llp.py` pins), llp-protocol-java (parity, no change), led-attiny13 (handoff checklist) |

`dev` and `main` are protected: the work reaches them through PRs (squash);
release `dev → main` with an annotated tag `v4.1.0` (the wire version stays
4.0.0).

### What is implemented (Phase 2, `8e71433`)

- `include/llp_v4.h`: `LLP4_PROFILE_LITE` (default 0 = full, unchanged; 1 =
  lite: inter-byte timeout compiled out, shared `static inline`
  `llp4_parser_reset_frame`, `timeout_ms`/`last_byte_time` fields removed from
  the struct). Full profile preprocessed tokens are identical to the base
  commit. Guards and `p->error` semantics are the same in both profiles.
- Tests: `[env:test_lite]` (`pio test -e test_lite`, 48 tests: the three
  timeout-specific tests are excluded, `test_v4_lite_ignores_gaps` runs, the
  decode-vector test skips the 8 cases that expect `LLP_ERR_TIMEOUT`).
- `scripts/llp_v4.py`: `Parser(profile="full"|"lite")` + self-test; re-vendored
  in `llp-spec/reference/llp_v4.py` with the `VENDOR.md` pin updated.
- `scripts/measure_v4.py`: parser-only Gate 0 table (full `micro-bits` 656 B /
  lite 510 B on ATmega328P; host 745/632 B; RAM 17→13 B AVR) and lite budgets
  (`avr_parser_flash` 700, `avr_lite_parser_ram` 16, `avr_lite_parser_flash`
  550); README tables are generated with `--update-readme` and checked with
  `--check-readme`.
- Robustness/examples/CI: fuzzer and noise report also run with
  `-DLLP4_PROFILE_LITE=1`, examples compile/run in lite, CI runs `test_lite`.
- Docs: README (low-resource profile section, parser-only table), ADR-012
  (updated with the Phase 1 decisions), `docs/CONFORMANCE.md`, `AGENTS.md`,
  `llp-spec/docs/LITE-PROFILE.md`.

### Next steps

1. **Phase 3 (docs/normative sync) — done**: both branches are consistent
   (`LITE-PROFILE.md` non-normative, `SPEC-v4.md` untouched, lite entries in
   `CHANGELOG.md`, companion links fixed); PRs #19 and #7 merged.
2. **Phase 4 (consumer migration) — done**: `grbl-llp` #32 (evaluated lite,
   stays on full: it needs the inter-byte timeout), `esp8266-llp-bridge` #8
   (stays on full; header + Python reference pins), `llp-protocol-java`
   (parity verified: corpus manifest unchanged, 264 tests green, no change),
   `led-attiny13` (handoff checklist; runs in its own session), CNC
   end-to-end procedure documented for the bench (see §4, Phase 4).
3. **Phase 5 (release) — this PR**: release commit (`library.properties`
   `version=4.1.0`, `CHANGELOG [4.1.0] - 2026-12-26`), `dev → main` in both
   repos and annotated tag `v4.1.0` (minor library release; wire pinned at
   4.0.0). `led-attiny13` integration and the bench soak remain outside this
   repository (separate session/hardware).

### Working rules

- **Wire unchanged**: the lite profile is a minor, opt-in library feature
  (release 4.1.0). Any wire change needs a new ADR and a major bump, and
  starts in `llp-spec` (spec + vectors).
- **Order of change**: `llp-spec` first, then implementations
  (`llp-protocol`, `llp-protocol-java`), then firmwares. A behaviour change
  goes in the C **and** in `scripts/llp_v4.py` in the same change; the
  vendored copy in `llp-spec/reference/` is re-vendored and re-pinned
  (`reference/VENDOR.md`, `tools/check_vendor.py`).
- **Corpus is the contract**: never edit `vectors/` or the emitted fixture by
  hand; regenerate with the tools (`sh scripts/sync_corpus.sh`,
  `build_vectors.py --emit-c`).
- **No volatile numbers in docs without the command**: sizes come from
  `scripts/measure_v4.py` (core and parser-only tables) and the Gate 0 method;
  budgets are gates (`--budget`, `src/llp_v4_check.c` static asserts) and are
  not relaxed without a measured justification.
- **Measurement caveat**: the core-flash source of `measure_v4.py` specialises
  the inlined parser (single feed from a fresh parser); use the parser-only
  Gate 0 table to compare profiles.
- **Git**: branches `feature/<scope>-<slug>` / `docs/<slug>` from `dev`;
  Conventional Commits in Spanish; code, comments and docs in English;
  squash PRs to `dev`; release `dev → main` with an annotated tag.
- **Scratch work** goes under `/tmp/opencode/...` (never committed); the
  protocol repos never touch serial ports or hardware.
- **Review loop**: before committing a milestone, delegate a read-only code
  review to the `general` subagent with model
  `opencode-go/glm-5.3#max`; the report comes in Spanish with severity
  `[BLOCKER]/[MAJOR]/[MINOR]/[NIT]`, `file:line`, why it matters and a
  concrete proposal. Evaluate the report, apply the agreed fixes, re-run the
  checks; if something is disputed, discuss it with the reviewer (same
  subagent session) before deciding.
- **Checks to run before committing**: `pio test -e test`, `-e test_bits`,
  `-e test_lite`; `python3 scripts/check_corpus.py --spec-dir ../llp-spec`;
  `python3 scripts/llp_v4.py --self-test`; `scripts/llp_v4_rel.py --self-test`;
  `sh scripts/check_robustness.sh`; `sh scripts/check_examples.sh`;
  `python3 scripts/measure_v4.py --budget --toolchains avr,host` and
  `--check-readme`; in `llp-spec`: `tools/check_vendor.py`,
  `tools/build_vectors.py --check`, `tools/validate_vectors.py`,
  `tools/selftest_reference.py`, `tools/selftest_reliability.py`,
  `tools/check_schema.py`.
