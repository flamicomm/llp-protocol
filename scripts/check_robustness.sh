#!/bin/sh
# Robustness checks for the v4 core:
#   1. property fuzzer (with ASan/UBSan when available), deterministic seeds:
#      once with the CRC table (default), once with the bitwise CRC
#      (LLP4_CRC_TABLE=0) and once with the lite profile (LLP4_PROFILE_LITE=1,
#      FUZZ_ITERS_LITE inputs), so every implementation is executed;
#   2. noise-channel report (full and lite) and its consistency with
#      docs/ROBUSTNESS.md.
#
# Used by CI; also:
#   sh scripts/check_robustness.sh

set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"

OUT_DIR=${TMPDIR:-/tmp}/llp_robustness
mkdir -p "$OUT_DIR"

FUZZ_ITERS=${FUZZ_ITERS:-100000}
FUZZ_SEED=${FUZZ_SEED:-1}

echo "== property fuzzer ($FUZZ_ITERS inputs, seed $FUZZ_SEED) =="
if cc -fsanitize=address,undefined -fno-sanitize-recover=all -O1 -g -std=c99 \
      -Wall -Wextra -I include tools/fuzz_v4.c -o "$OUT_DIR/fuzz_v4" 2>/dev/null; then
    echo "(AddressSanitizer + UBSan enabled)"
else
    echo "(sanitizers unavailable: plain build)"
    cc -O2 -std=c99 -Wall -Wextra -I include tools/fuzz_v4.c -o "$OUT_DIR/fuzz_v4"
fi
"$OUT_DIR/fuzz_v4" "$FUZZ_SEED" "$FUZZ_ITERS"

echo "== property fuzzer (bitwise CRC, LLP4_CRC_TABLE=0) =="
FUZZ_ITERS_BITS=${FUZZ_ITERS_BITS:-20000}
if cc -fsanitize=address,undefined -fno-sanitize-recover=all -O1 -g -std=c99 \
      -Wall -Wextra -DLLP4_CRC_TABLE=0 -I include tools/fuzz_v4.c \
      -o "$OUT_DIR/fuzz_v4_bits" 2>/dev/null; then
    echo "(AddressSanitizer + UBSan enabled)"
else
    echo "(sanitizers unavailable: plain build)"
    cc -O2 -std=c99 -Wall -Wextra -DLLP4_CRC_TABLE=0 -I include \
        tools/fuzz_v4.c -o "$OUT_DIR/fuzz_v4_bits"
fi
"$OUT_DIR/fuzz_v4_bits" "$FUZZ_SEED" "$FUZZ_ITERS_BITS"

echo "== property fuzzer (lite profile, LLP4_PROFILE_LITE=1 + bitwise CRC) =="
FUZZ_ITERS_LITE=${FUZZ_ITERS_LITE:-20000}
if cc -fsanitize=address,undefined -fno-sanitize-recover=all -O1 -g -std=c99 \
      -Wall -Wextra -DLLP4_CRC_TABLE=0 -DLLP4_PROFILE_LITE=1 -I include \
      tools/fuzz_v4.c -o "$OUT_DIR/fuzz_v4_lite" 2>/dev/null; then
    echo "(AddressSanitizer + UBSan enabled)"
else
    cc -O2 -std=c99 -Wall -Wextra -DLLP4_CRC_TABLE=0 -DLLP4_PROFILE_LITE=1 \
        -I include tools/fuzz_v4.c -o "$OUT_DIR/fuzz_v4_lite"
fi
"$OUT_DIR/fuzz_v4_lite" "$FUZZ_SEED" "$FUZZ_ITERS_LITE"

echo "== noise channel =="
cc -O2 -std=c99 -Wall -Wextra -I include tools/noise_report.c -o "$OUT_DIR/noise_report"
"$OUT_DIR/noise_report"
"$OUT_DIR/noise_report" --check-doc

echo "== noise channel (lite profile) =="
cc -O2 -std=c99 -Wall -Wextra -DLLP4_PROFILE_LITE=1 -I include \
    tools/noise_report.c -o "$OUT_DIR/noise_report_lite"
"$OUT_DIR/noise_report_lite"
"$OUT_DIR/noise_report_lite" --check-doc

if command -v clang >/dev/null 2>&1; then
    echo "== libFuzzer (clang) =="
    clang -DLLP4_FUZZ_MAIN -fsanitize=fuzzer,address -O1 -g -I include \
        tools/fuzz_v4.c -o "$OUT_DIR/fuzz_libfuzzer"
    "$OUT_DIR/fuzz_libfuzzer" -runs=20000 -max_len=512 -print_final_stats=1 2>&1 |
        tail -3
fi

echo "robustness OK"
