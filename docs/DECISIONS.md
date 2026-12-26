# Design decisions — LLP v4.0.0

Architecture Decision Records for the v4 wire format and library. Each record
states the context, the decision, the consequences we accept, and what was
rejected (and why). The normative result lives in the specification repository
([`llp-spec`](https://github.com/flamicomm/llp-spec/blob/main/docs/SPEC-v4.md));
see ADR-011 for that ownership split.

Format: one record per decision, newest last. A record is **immutable** once
accepted; superseding it means writing a new one.

---

## ADR-001 — Fixed 6-byte header

**Context.** v3.1.0 carries `MAGIC(2) + LEN(2)` and puts a layer chain (with
per-layer metadata) inside the payload. Every consumer we have (grbl-llp, the
ESP bridge, Java, Python) uses exactly one layer: FinalNode. The chain costs
one byte per frame plus a metadata parser and a chain walker in every
implementation.

**Decision.** v4 uses a fixed header: `MAGIC(2) + LEN(1) + CHANNEL(1)`. The
payload is opaque bytes. Minimum frame size drops from 7 to 6 bytes.

**Consequences.**
- One byte less per frame than v3, and a whole subsystem (metadata parsing)
  disappears from the parser, the encoder and every port.
- Multiplexing is preserved with `CHANNEL` (see ADR-005).
- A future transform layer (compression, encryption) would need a new wire
  version rather than being negotiated inside the frame.

**Rejected.** Keeping the chain for “future extensibility”: it was never used,
and the extension point that matters (multiple streams) is covered by 256
channels. Extension by version bump is explicit and cheap.

---

## ADR-002 — Keep `0xAA` escaping instead of COBS

**Context.** COBS guarantees a delimiter (`0x00`) never appears in the encoded
payload and has bounded overhead (`n + n/254 + 1`). LLP escapes `0xAA` as
`0xAA 0x00`, with a worst case of `2n`. For a 2 KB MCU, the 2× worst case looks
expensive.

**Decision.** Keep the `0xAA` escape and the `AA 55` magic.

**Consequences.**
- Worst-case wire size is `10 + 2n`; with a streaming encoder (ADR-008) this
  costs **wire time only**, never RAM.
- Resync is fast and local: the parser finds the next frame at the first
  `AA 55`, no need to wait for a delimiter.
- Text payloads (the common case) contain no `0xAA` at all, so the average
  overhead is zero.
- The stuffing rule is already implemented and tested in three languages.

**Rejected.**
- *COBS*: bounded overhead, but requires an encoding pass over the whole payload
  (or a stateful encoder with the same complexity), loses the “magic gives an
  immediate resync” property, and would invalidate the existing test vectors,
  ESP firmware and Java/Python ports for a gain that only materialises on
  pathological payloads.
- *SLIP*: same class of escaping (`0xC0`), no advantage here.
- *HDLC/PPP*: bit stuffing — inappropriate for a byte-oriented API.

---

## ADR-003 — CRC16-CCITT-FALSE, fixed in the wire

**Context.** CRC16 costs 2 bytes per frame. For tiny payloads (2–8 bytes) a
CRC8 would be cheaper, and some links would prefer CRC32.

**Decision.** CRC16-CCITT-FALSE (poly `0x1021`, init `0xFFFF`, no reflection, no
final XOR) over `MAGIC + LEN + CHANNEL + PAYLOAD`, transmitted little-endian.
Not configurable.

**Consequences.**
- Residual error probability ≈ 2⁻¹⁶ per corrupted frame, which is what “never
  delivers a corrupt frame” needs in a noisy environment.
- Implementations may use bitwise, nibble-table or full-table CRC; the wire
  bytes are identical.
- Mixed configurations cannot happen by accident (a common source of
  “works on my board” bugs).

**Rejected.** Making CRC width a compile-time option: two devices with different
settings would silently fail to interoperate, and there is no way to negotiate
it in a 6-byte header.

---

## ADR-004 — One-byte length, maximum payload 255

**Context.** v3 used a 2-byte little-endian length supporting 512+ byte
payloads. Real payloads are lines of text (≤ 64 bytes) or small telemetry
records.

**Decision.** `LEN` is 1 byte; payloads are 0–255 bytes. The parser validates
`LEN` against the instance capacity as soon as it is read.

**Consequences.**
- One byte less per frame and one byte less of state.
- Applications needing larger messages fragment at the application layer (or use
  a future version).
- A parser can be built for a 16-byte capacity and still be conformant: `LEN`
  greater than capacity yields `LLP_ERR_LEN`.

**Rejected.** A length-extension escape (like the metadata `0xFF` prefix in v3):
it reintroduces a variable header and the associated parsing edge cases for a
case nobody has.

---

## ADR-005 — `CHANNEL` byte replaces the layer chain

**Context.** v3 multiplexed with layer IDs plus per-layer metadata
(`[LAYER_ID][META_LEN][META...]...[0x00][RAW]`), supporting passthrough and
transform layers.

**Decision.** A single `CHANNEL` byte, opaque to the protocol, always present.

**Consequences.**
- Routing information costs 1 byte and is fixed-size, so the parser needs no
  chain walker (less flash, no malformed-chain error class).
- Receivers that do not care about channels use channel 0 and ignore the field.
- Reserved ranges leave room for future conventions (ADR-006).

**Rejected.** Keeping the chain “in case”: it is the single largest source of
code and error codes in the v3 parser (`LLP_ERR_MALFORMED_LAYER`,
`LLP_ERR_TRANSFORM_LAYER`) for a feature with no consumer.

---

## ADR-006 — No sequencing or ARQ in the base protocol

**Context.** In a noisy link, a frame can be lost or duplicated. Some links
(TCP) already guarantee delivery; raw UART does not.

**Decision.** Sequence numbers, acknowledgements and retransmission are **not**
in the header. They are an application-layer concern (or a future channel
convention).

**Consequences.**
- The base stays 6 bytes of overhead and provably stateless.
- A link that needs ARQ pays for it only there: one byte of sequence plus a
  small retransmission table in the application.
- Corrupted frames are already handled by the CRC; only whole-frame loss needs
  ARQ.

**Rejected.** A 1-byte sequence in every frame: it costs 17% of the overhead for
every user, including those over TCP, and does not by itself provide
retransmission.

---

## ADR-007 — Inter-byte timeout with a 16-bit wrap-safe timestamp

**Context.** A truncated frame must not block the parser forever, and reading a
clock inside the library would tie it to an OS/HAL.

**Decision.** The caller passes `now_ms` on every byte; the parser stores a
16-bit timestamp and compares with modular arithmetic:

```c
if ((uint16_t)(now_ms - last_byte_time) > timeout_ms) { /* timeout */ }
```

Default 2000 ms, configurable per instance, maximum 32767 ms. Strictly greater
than; no timeout is reported while waiting for the magic.

**Consequences.**
- 2 bytes of state instead of 4, no clock dependency, works from an ISR.
- Callers with a 32-bit millisecond counter simply truncate it (the arithmetic
  works as long as one timeout fits in 16 bits).
- Timeouts longer than 32767 ms are not representable (documented).

**Rejected.** Storing a 32-bit timestamp (+2 bytes per instance) to support
multi-minute timeouts.

---

## ADR-008 — Parser with caller-supplied payload buffer

**Context.** v3 embeds `uint8_t payload[LLP_MAX_PAYLOAD]` in the parser struct:
77 bytes at 64, 141 bytes at 128. On an ATmega328P with 2 KB of RAM that is a
significant share, and the typical consumer already has a line buffer where the
payload ends up.

**Decision.** The parser can be attached to an external buffer
(`llp_parser_attach(&p, buf, cap)`). The embedded-buffer mode remains available
for compatibility and for platforms where the simplicity matters more.

**Consequences.**
- Parser state drops to ~17 bytes in the low-RAM profile, and the payload is
  written directly into the consumer's buffer (usually a shared line buffer).
- The invariant “no side effects before CRC” is preserved: the consumer only
  *acts* on the payload when `feed()` reports a completed frame. On failure the
  consumer discards the partial buffer (a single length counter).
- The encoder mirrors this with a streaming writer (write callback), so no
  frame buffer is needed either: worst case `10 + 2n` bytes of wire, zero bytes
  of extra RAM.

**Rejected.** Requiring a fixed embedded buffer for simplicity: it forces every
consumer to pay 64–128 bytes regardless of its needs.

---

## ADR-009 — Breaking wire change, no dual-format mode

**Context.** v3.1.0 is deployed in grbl-llp, the ESP bridge, Java and Python,
but not in production (single machine, in testing).

**Decision.** v4 replaces v3 on the wire. The library does **not** support
parsing both formats. v3.1.0 remains available in branch `feature/v3.1.0`; all
consumers migrate together (done in the v4.0.0 release).

**Consequences.**
- The parser keeps one state machine and one error table: minimal flash.
- Migration is coordinated and verifiable with the conformance vectors.
- Anyone still on v3 must pin the tag; the changelog says so explicitly.

**Rejected.** A `version` nibble in the header: it costs a byte per frame and
doubles the parser’s job forever to support a transitional case that will last
weeks.

---

## ADR-010 — No multi-byte fields (endianness-free header)

**Context.** v3 had a 2-byte little-endian length; that is the only place where
byte order mattered, and it is a classic portability bug on big-endian MCUs.

**Decision.** All header fields are single bytes. The only multi-byte field is
the CRC, fixed little-endian.

**Consequences.**
- No endianness dependency anywhere in the parser or encoder except the final
  CRC pair (documented and covered by vectors).
- Reading a frame with a struct cast is still wrong (packing + stuffing); the
  API is byte-at-a-time.

---

## ADR-011 — `llp-spec` is the normative home of the wire specification

**Context.** Two repositories documented the same wire format. `llp-protocol`
held `docs/SPEC-v4.md` and the C implementation; `llp-spec` presented itself as
the single source of truth for third parties and already carried the 199-vector
corpus, the JSON schema and the Python runner. The v4 release made the split
visible: the vectors that the specification promised were not the ones the
library tested, and the two descriptions of the same bytes could drift.

**Decision.** `llp-spec` owns everything that defines conformance: the normative
specification (`docs/SPEC-v4.md`), the vector contract (`docs/CONFORMANCE.md`),
the corpus (`vectors/`), the schema, and the canonical Python reference
(`reference/llp_v4.py`). This repository owns the implementation and its
evidence: `include/llp_v4.h`, the ADR log, the measurements and the integration
guides.

The move is compatible at the link level: `docs/SPEC-v4.md` and
`docs/CONFORMANCE.md` remain here as pointers, so the 20 existing references —
including the one in the vendored `include/llp_v4.h` — keep resolving and the
header does not have to be re-vendored into consumers.

**Consequences.**
- The wire format is defined once. A change to it is a change to `llp-spec`
  plus a new ADR here; the reference implementation is vendored there with a
  sha256 pin, and a scheduled job reports drift.
- This repository's vectors (`spec/vectors/v4/`) become a *fixture* for the C
  suite rather than a second contract. The convergence is a follow-up: the C
  tests consume the header generated from `llp-spec`, and the duplicated
  generator is deleted.
- Nothing about the bytes changes. This ADR reallocates documentation
  ownership only; the wire decisions are ADR-001…ADR-010.
- **Landed.** The convergence above is done: `spec/vectors/v4/` is the vendored
  corpus with its `MANIFEST.sha256`, `test/v4_vectors_generated.h` is emitted
  from it by `llp-spec/tools/build_vectors.py --emit-c` and pinned by
  `FIXTURE.sha256`, `scripts/gen_vectors_v4.py` is gone, and
  `scripts/check_corpus.py` fails on drift. The nine Profile R1 wire cases are
  still not emitted by `--emit-c` (L-I1b in `llp-spec`); see
  [`CONFORMANCE.md`](CONFORMANCE.md).

**Rejected.** Keeping two normative copies and relying on review to keep them in
sync: the v3 corpus already drifted (the README claimed 199 vectors while its own
table summed 189). A pointer cannot drift.

---

## ADR-012 — Low-resource (lite) profile of LLP v4, wire unchanged

**Context.** LLP v4 fits an ATmega328P with room to spare, but a 1 KB-flash
MCU (the ATtiny13A LED-dimmer node, `led-attiny13`) spends most of its
program memory on the parser: its complete receive-only firmware occupies
~1016 B of the 1024 B available. A reference measurement on that target
(Gate 0 method, `avr-gcc 7.3.0 -Os`, no LTO) shows the cost is **not the
framing, the CRC or the stuffing rule** — it is the state bookkeeping:
per-byte struct writes, the `begin`/`fail`/`discard` resynchronisation
routines, the escape handling and the inter-byte timeout.

**Decision.** The low-resource ("lite") profile is a **minor, opt-in library
feature (release 4.1.0), not a wire revision and not a new protocol
generation**. The wire format stays exactly v4.0.0 — magic, `LEN`,
`CHANNEL`, CRC16-CCITT-FALSE, byte stuffing, resync semantics and error
codes — so lite and full v4 nodes interoperate on the same bus with no
negotiation, and the specification keeps its major version; the library
version moves 4.0.0 -> 4.1.0 because the feature is backwards compatible
and opt-in. The profile is exposed as a compile-time switch
(`LLP4_PROFILE_LITE=1`): the inter-byte timeout is compiled out and the
frame-state reset is one shared routine instead of three store-heavy bodies.
The **full** profile remains the default and remains conformant to the whole
v4 corpus; the lite profile is conformant to every corpus case except the
`LLP_ERR_TIMEOUT` cases of `timing.json`, which are documented as full-only
when the timeout is disabled (the other `timing.json` cases still apply).
Phase 1 measured guard-free init and error-only-on-failure and **rejected**
them (the guards fold away with constant arguments and cost only a few
bytes with runtime ones; the per-byte error store is kept), so the guards
and the `p->error` semantics are the same
in both profiles, and `LLP4_CRC_TABLE` keeps its default (pair lite with
`LLP4_CRC_TABLE=0` for the smallest flash). The implementation plan,
measurements and migration steps live in
[`docs/plans/LITE-PROFILE.md`](plans/LITE-PROFILE.md); the non-normative
profile guide lives in `llp-spec/docs/LITE-PROFILE.md`.

**Consequences.**
- Same wire: no major bump of the specification, no dual-format mode, no
  migration risk on the bus. The profile ships in a minor library release
  (4.1.0); the wire version stays 4.0.0 everywhere.
- 1–2 KB MCUs gain an estimated ~150 B of parser flash and 4 B of parser RAM
  (Phase 1 reference measurement on the ATtiny13A: 642 -> 494 B and 17 -> 13 B;
  re-derive with the Gate 0 method and `scripts/measure_v4.py --budget`
  before trusting any number).
- The observable difference of the lite profile is limited to
  `LLP_ERR_TIMEOUT` not being reported when the timeout is disabled: a
  truncated frame is then discarded at the next magic/resync instead of by
  timeout. Nothing partial is ever delivered — the CRC guarantee is
  untouched. Everything else (frames delivered, error codes, resync
  behaviour, event ordering) must stay exactly what the v4 vectors demand.
- The corpus is not edited: lite conformance is the existing corpus minus
  the `LLP_ERR_TIMEOUT` cases of `timing.json` in that configuration;
  lite-specific vectors, if ever needed, go through the generator in
  `llp-spec`.

**Rejected.**
- Dropping byte stuffing, a shorter magic, CRC8 or a header without `LEN`:
  each changes the wire, forces a major bump, breaks v4 nodes on the same
  bus, and re-incurs the ADR-009 migration cost for a flash gain the
  profile achieves without touching a single wire byte.
- A separate parser source (`llp_v4_lite.h`) as the default plan: a profile
  is a configuration of the same protocol, and the header already carries
  compile-time switches (`LLP4_CRC_TABLE`, `LLP4_ENABLE_STATS`). The split
  remains a documented fallback if `#ifdef` density ever hurts readability
  (decided after measurement).
