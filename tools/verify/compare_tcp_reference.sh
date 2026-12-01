#!/bin/bash
# Compare our TCP adapter with Bench2DriveZoo's original agent on identical inputs.
#
# Usage: tools/verify/compare_tcp_reference.sh <folder with decoded_left/front/right.png>
#   (e.g. the evidence folder of check_decoding.py --rig data/camera_rigs/tcp.json)
#
# Environment: TCP_CODE_DIR, TCP_CKPT (required); OURS_PYTHON (default: n4s_env),
# REFERENCE_PYTHON (default: b2d_tcp env, which has Bench2Drive's leaderboard deps).
set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
IMAGES="${1:?usage: $0 <folder with decoded_left/front/right.png>}"
CONDA_BASE="$(conda info --base 2>/dev/null || echo "${HOME}/miniconda3")"
OURS_PYTHON="${OURS_PYTHON:-${CONDA_BASE}/envs/n4s_env/bin/python}"
REFERENCE_PYTHON="${REFERENCE_PYTHON:-${CONDA_BASE}/envs/b2d_tcp/bin/python}"
OUT="$(mktemp -d)"
cd "$REPO_DIR"
export PYTHONPATH="${REPO_DIR}:${PYTHONPATH:-}"
"$OURS_PYTHON" tools/verify/compare_tcp_reference.py --side ours --images "$IMAGES" --out "$OUT/ours.json" 2>&1 | grep -E "^\[" || exit 1
"$REFERENCE_PYTHON" tools/verify/compare_tcp_reference.py --side reference --images "$IMAGES" --out "$OUT/reference.json" 2>&1 | grep -E "^\[" || exit 1
"$OURS_PYTHON" - "$OUT/ours.json" "$OUT/reference.json" <<'PY'
import json, sys
ours, ref = (json.load(open(p)) for p in sys.argv[1:3])
diffs = [max(abs(o[k] - r[k]) for k in ("throttle", "steer", "brake")) for o, r in zip(ours, ref)]
ok = len(ours) == len(ref) and max(diffs) < 1e-3
print(f"{len(diffs)} steps, largest control difference {max(diffs):.2e}")
print("compare_tcp_reference: " + ("PASSED (identical to the original agent)" if ok else "FAILED"))
sys.exit(0 if ok else 1)
PY
