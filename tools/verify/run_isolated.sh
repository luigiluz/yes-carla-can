#!/bin/bash
#
# run_isolated.sh — run a verification check against a private CARLA server
# =========================================================================
#
# Usage: tools/verify/run_isolated.sh <check_script.py> [check args...]
#
# Everything runs inside an unprivileged user + network namespace
# (`unshare -rn`), so no sudo is needed and nothing touches the host network:
#
#   * the AVTP topology is recreated in the namespace:
#       veth-s <-> veth-s-sw --- br0 --- veth-r-sw <-> veth-r
#     plus a virtual CAN bus vcan0
#   * a private CARLA server is started (headless) on port 2000 of the
#     namespace, so it never clashes with a CARLA started by 1_up_environment.sh
#   * the check script is run with --out <dir> --port 2000
#
# CARLA refuses to run as uid 0, so it is started in a nested user namespace
# that maps back to the invoking user. The CARLA client needs one non-loopback
# IPv4 address to resolve 127.0.0.1 (getaddrinfo with AI_ADDRCONFIG).
#
# Evidence (CARLA log, check output, PNGs, result.json) is written to
# traffic_logs/verify_<timestamp>_<check>/ unless VERIFY_OUT is set.
#
# Environment:
#   CONDA_ENV_NAME     conda env with the project's dependencies (default: n4s_env)
#   PYTHON             Python interpreter (default: that env's python)
#   CARLA_FOLDER_NAME  CARLA install folder in the repo (default: carla-0-9-15)
#   VERIFY_OUT         output folder
#   VERIFY_FORCE=1     run even if another CARLA server is already running
#   CARLA_QUALITY      CARLA rendering quality: Low (default) or Epic

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"

if [[ $# -lt 1 ]]; then
    sed -n '3,30p' "$0"; exit 2
fi

# ── Outer part: checks, then re-exec inside the namespace ────────────────────
if [[ "${_VERIFY_IN_NS:-0}" != 1 ]]; then
    CHECK="$1"
    [[ -f "$CHECK" ]] || { echo "Check script not found: $CHECK"; exit 2; }
    if [[ "${VERIFY_FORCE:-0}" != 1 ]] && pgrep -f "CarlaUE4-Linux-Shippin[g]" >/dev/null; then
        echo "Another CARLA server is running (GPU memory is limited)."
        echo "Stop it first, or set VERIFY_FORCE=1 to run anyway."
        exit 3
    fi
    CONDA_ENV_NAME="${CONDA_ENV_NAME:-n4s_env}"
    if [[ -z "${PYTHON:-}" ]]; then
        CONDA_BASE="$(conda info --base 2>/dev/null || echo "${HOME}/miniconda3")"
        PYTHON="${CONDA_BASE}/envs/${CONDA_ENV_NAME}/bin/python"
    fi
    [[ -x "$PYTHON" ]] || { echo "Python not found: $PYTHON"; exit 2; }
    NAME="$(basename "$CHECK" .py)"
    VERIFY_OUT="${VERIFY_OUT:-${REPO_DIR}/traffic_logs/verify_$(date +%Y%m%d_%H%M%S)_${NAME}}"
    mkdir -p "$VERIFY_OUT"
    export PYTHON VERIFY_OUT _VERIFY_IN_NS=1 _VERIFY_UID="$(id -u)" _VERIFY_GID="$(id -g)"
    exec unshare -rn bash "$0" "$@"
fi

# ── Inner part: running as namespace root ───────────────────────────────────
CHECK="$1"; shift
CARLA_SH="${REPO_DIR}/${CARLA_FOLDER_NAME:-carla-0-9-15}/CarlaUE4.sh"
CARLA_PORT=2000
CARLA_PID=""

cleanup() {
    if [[ -n "$CARLA_PID" ]]; then
        # Kill CARLA's process tree by PID (pkill -f would also match this shell).
        local pids="$CARLA_PID"
        for p in $(pgrep -P "$CARLA_PID"); do pids="$pids $p $(pgrep -P "$p")"; done
        kill $pids 2>/dev/null
        sleep 2
        kill -9 $pids 2>/dev/null
    fi
}
trap cleanup EXIT

sysctl -qw net.ipv6.conf.all.disable_ipv6=1 2>/dev/null   # keep captures AVTP-only
ip link set lo up
ip link add name addr0 type veth peer name addr1
ip addr add 10.254.0.1/24 dev addr0
ip link set addr0 up; ip link set addr1 up

ip link add name br0 type bridge
ip link set br0 up
for side in s r; do
    ip link add name "veth-${side}" type veth peer name "veth-${side}-sw"
    ip link set "veth-${side}-sw" master br0
    ip link set "veth-${side}-sw" up
    ip link set "veth-${side}" up
done
# Virtual CAN bus (needs the vcan kernel module, which the host normally has).
if ip link add dev vcan0 type vcan 2>/dev/null && ip link set vcan0 up; then
    VCAN_NOTE=", vcan0"
else
    VCAN_NOTE=" (no vcan0: vcan kernel module not loaded)"
fi
echo "[verify] namespace ready: veth-s -- br0 -- veth-r${VCAN_NOTE}"

# Python checks and any client module they start run headless.
export SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy
unset DISPLAY WAYLAND_DISPLAY

if [[ -z "${VK_ICD_FILENAMES:-}" ]]; then
    for icd in /usr/share/vulkan/icd.d/nvidia_icd.json /etc/vulkan/icd.d/nvidia_icd.json; do
        [[ -f "$icd" ]] && { export VK_ICD_FILENAMES="$icd"; break; }
    done
fi

T0=$(date +%s)
unshare --user --map-user="${_VERIFY_UID}" --map-group="${_VERIFY_GID}" \
    "$CARLA_SH" -RenderOffScreen -nosound -quality-level="${CARLA_QUALITY:-Low}" -carla-rpc-port=$CARLA_PORT \
    > "${VERIFY_OUT}/carla.log" 2>&1 &
CARLA_PID=$!

until ss -ltn | grep -q ":${CARLA_PORT} "; do
    if ! kill -0 "$CARLA_PID" 2>/dev/null; then
        echo "[verify] CARLA exited during startup (see ${VERIFY_OUT}/carla.log)"; exit 4
    fi
    if (( $(date +%s) - T0 > 120 )); then echo "[verify] CARLA did not start in 120 s"; exit 4; fi
    sleep 1
done
echo "[verify] CARLA quality ${CARLA_QUALITY:-Low}, listening after $(( $(date +%s) - T0 )) s"

cd "$REPO_DIR"
export PYTHONPATH="${REPO_DIR}:${PYTHONPATH:-}"
"$PYTHON" "$CHECK" --port "$CARLA_PORT" --out "$VERIFY_OUT" "$@" 2>&1 | tee "${VERIFY_OUT}/check.log"
RC=${PIPESTATUS[0]}
echo "[verify] evidence in ${VERIFY_OUT}"
exit "$RC"
