#!/bin/bash

CARLA_FOLDER_NAME="${CARLA_FOLDER_NAME:-carla-0-9-15}"
CONDA_ENV_NAME="${CONDA_ENV_NAME:-n4s_env}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DBC_PATH="${DBC_PATH:-data/carla.dbc}"
VCAN_INTERFACE="${VCAN_INTERFACE:-vcan0}"
MAP="${MAP:-}"
AVTP="${AVTP:-0}"
CAMERA_RIG="${CAMERA_RIG:-}"
VIDEO_STREAM="${VIDEO_STREAM:-}"
MODEL="${MODEL:-}"
MODEL_CONFIG="${MODEL_CONFIG:-}"
TCP="${TCP:-0}"
SYNC="${SYNC:-0}"
CARLA_QUALITY="${CARLA_QUALITY:-}"
AVTP_DIR="${SCRIPT_DIR}/avtp_network"
LOGS_DIR="${SCRIPT_DIR}/traffic_logs"

usage() {
    cat <<EOF
Usage: $0 [-h|--help] [--dbc <path>] [--vcan <name>] [--map <name>] [--avtp] [--camera-rig <file>] [--video-stream <camera>]
          [--model <name> [--model-config <json>]] [--sync] [--tcp]

Start the "Yes, CARLA CAN" simulation environment.

What this script does:
  1. Launches the CARLA simulator in headless, low-quality mode
  2. Creates the virtual CAN bus (${VCAN_INTERFACE:-vcan0}) using the Linux kernel vcan module
  3. Creates a second virtual CAN bus (vcan1) for the attacker and bridges them via can-gw
     so that candump labels attacker frames as 'R' and normal frames as 'T'
  4. Waits 5 seconds for CARLA to initialise
  5. Starts the CARLA client module (spawns the vehicle and sensors)
  6. Starts the vehicle controls module (translates vehicle state into CAN frames).
     With --avtp it also receives the camera stream (live ffplay window) and
     feeds it to the decision engine.

Every run writes its logs to traffic_logs/run_<YYYYmmdd_HHMMSS>/:
  can.log        candump of the main CAN bus (always)
  avtp.pcap      AVTP frames captured on the virtual switch (--avtp only)
  avtp_<camera>.ts  received video of each camera of the rig (--avtp only)
  tcpdump.log    tcpdump messages (--avtp only)

Options:
  -h, --help      Show this help message and exit
  --dbc <path>    Path to the DBC file defining the virtual CAN network schema
                  (default: data/carla.dbc)
  --vcan <name>   Name of the virtual CAN interface to create (default: vcan0)
  --map <name>    CARLA map to load in the client (e.g. Town01, Town10HD).
                  If omitted, the client uses the map currently loaded by CARLA.
  --avtp          Enable the AVTP camera stream (virtual Ethernet network + hood
                  camera sent over IEEE 1722). Disabled by default.
  --camera-rig <file>
                  Camera rig JSON streamed over AVTP, one stream per camera
                  (default: data/camera_rigs/hood.json). Requires --avtp.
                  e.g. data/camera_rigs/tcp.json for TCP's 3 front cameras.
  --video-stream <camera>
                  Camera shown in the live ffplay window (default: the first
                  camera of the rig). Requires --avtp.
  --sync          Run CARLA in synchronous mode (fixed 0.05 s steps, paced at
                  real time).
  --tcp           Drive with the TCP model (Bench2DriveZoo). Same as
                  --avtp --camera-rig data/camera_rigs/tcp.json --sync --model tcp.
                  Needs TCP_CODE_DIR and TCP_CKPT (see autonomy/README.md).
                  Press Y in the vehicle controls window to let TCP drive.
  --tcp-profile <name>
                  TCP braking/speed profile from data/models/tcp_profiles/:
                  b2d (default), less-braking, faster, flow, fast-flow.
                  CARLA runs at Epic quality: TCP was trained on Epic images
                  and does not drive on the Low-quality render.
  --model <name>  Driving model run by the decision engine in the vehicle
                  controls module (e.g. cruise). Press Y in the vehicle
                  controls window to engage it; braking disengages it.
  --model-config <json>
                  Model configuration (JSON object or file), e.g.
                  '{"target_speed": 8}'

Environment variables:
  CARLA_FOLDER_NAME     Directory where CARLA is installed (default: carla-0-9-15)
  CONDA_ENV_NAME        Conda environment to use (default: n4s_env)
  DBC_PATH              DBC file path, overridden by --dbc if provided
  VCAN_INTERFACE        Virtual CAN interface name, overridden by --vcan if provided (default: vcan0)
  MAP                   CARLA map name, overridden by --map if provided
  AVTP                  Set to 1 to enable the AVTP camera stream (same as --avtp)
  CAMERA_RIG            Camera rig file, overridden by --camera-rig if provided
  VIDEO_STREAM          Camera shown in ffplay, overridden by --video-stream if provided
  MODEL, MODEL_CONFIG   Driving model and its config, overridden by --model / --model-config
  CARLA_QUALITY         CARLA rendering quality: Low (default) or Epic (default with --tcp)
  TCP_CODE_DIR          Bench2DriveZoo checkout, branch tcp/admlp (required by --tcp)
  TCP_CKPT              Path to tcp_b2d.ckpt (required by --tcp)
  TCP_PROFILE           TCP profile name, overridden by --tcp-profile (default: b2d)
  TCP_TUNING            A TCP tuning JSON file of your own (instead of a profile)
  VK_ICD_FILENAMES      Force a specific Vulkan ICD file (skips auto-detection)
EOF
}

# Allow overriding the DBC file via --dbc argument
while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --dbc) DBC_PATH="$2"; shift 2 ;;
        --vcan) VCAN_INTERFACE="$2"; shift 2 ;;
        --map) MAP="$2"; shift 2 ;;
        --avtp) AVTP=1; shift ;;
        --camera-rig) CAMERA_RIG="$2"; shift 2 ;;
        --video-stream) VIDEO_STREAM="$2"; shift 2 ;;
        --model) MODEL="$2"; shift 2 ;;
        --model-config) MODEL_CONFIG="$2"; shift 2 ;;
        --tcp-profile) TCP_PROFILE="$2"; shift 2 ;;
        --sync) SYNC=1; shift ;;
        --tcp) TCP=1; shift ;;
        *) echo "Unknown argument: $1"; usage; exit 1 ;;
    esac
done

if [[ "${TCP}" -eq 1 ]]; then
    # TCP needs its 3 front cameras over AVTP, 20 Hz steps and its checkpoint.
    AVTP=1
    SYNC=1
    MODEL=tcp
    CARLA_QUALITY="${CARLA_QUALITY:-Epic}"
    CAMERA_RIG="${CAMERA_RIG:-${SCRIPT_DIR}/data/camera_rigs/tcp.json}"
fi

if [[ "${MODEL}" == "tcp" && -z "${MODEL_CONFIG}" ]]; then
    # --tcp or --model tcp: check the downloads before starting anything
    TCP_CODE_DIR="${TCP_CODE_DIR:-}"
    TCP_CKPT="${TCP_CKPT:-}"
    if [[ ! -f "${TCP_CODE_DIR}/TCP/model.py" ]]; then
        echo "Error: --tcp needs the Bench2DriveZoo code (branch tcp/admlp). Set TCP_CODE_DIR, e.g.:"
        echo "  git clone -b tcp/admlp https://github.com/Thinklab-SJTU/Bench2DriveZoo.git"
        echo "  export TCP_CODE_DIR=\$PWD/Bench2DriveZoo"
        echo "See autonomy/README.md."
        exit 1
    fi
    if [[ ! -f "${TCP_CKPT}" ]]; then
        echo "Error: --tcp needs the checkpoint tcp_b2d.ckpt. Download it from"
        echo "  https://huggingface.co/rethinklab/Bench2DriveZoo"
        echo "and set TCP_CKPT=/path/to/tcp_b2d.ckpt. See autonomy/README.md."
        exit 1
    fi
    TCP_CODE_DIR="$(cd "${TCP_CODE_DIR}" && pwd)"
    TCP_CKPT="$(cd "$(dirname "${TCP_CKPT}")" && pwd)/$(basename "${TCP_CKPT}")"
    # Braking/speed tuning: TCP_TUNING (a JSON file) or a profile of data/models/tcp_profiles/
    TCP_TUNING="${TCP_TUNING:-${TCP_PROFILE:-b2d}}"
    if [[ ! -f "${TCP_TUNING}" && ! -f "${SCRIPT_DIR}/data/models/tcp_profiles/${TCP_TUNING}.json" ]]; then
        echo "Error: TCP profile '${TCP_TUNING}' not found. Profiles: $(cd "${SCRIPT_DIR}/data/models/tcp_profiles" && ls *.json | sed 's/\.json//' | tr '\n' ' ')"
        exit 1
    fi
    [[ -f "${TCP_TUNING}" ]] && TCP_TUNING="$(cd "$(dirname "${TCP_TUNING}")" && pwd)/$(basename "${TCP_TUNING}")"
    MODEL_CONFIG="${MODEL_CONFIG:-{\"code_dir\": \"${TCP_CODE_DIR}\", \"ckpt\": \"${TCP_CKPT}\", \"tuning\": \"${TCP_TUNING}\"}}"
fi

if [[ -n "${VIDEO_STREAM}" && "${AVTP}" -ne 1 ]]; then
    echo "Error: --video-stream requires --avtp"; exit 1
fi
if [[ -n "${CAMERA_RIG}" ]]; then
    if [[ "${AVTP}" -ne 1 ]]; then
        echo "Error: --camera-rig requires --avtp"; exit 1
    fi
    if [[ ! -f "${CAMERA_RIG}" ]]; then
        echo "Error: camera rig file not found: ${CAMERA_RIG}"; exit 1
    fi
    CAMERA_RIG="$(cd "$(dirname "${CAMERA_RIG}")" && pwd)/$(basename "${CAMERA_RIG}")"
fi

# Exporta o diretório do projeto para o PYTHONPATH (preservado pelo sudo -E)---- para evitar problemas com importaco de modulos
export PYTHONPATH="${SCRIPT_DIR}:${PYTHONPATH:-}"

# Resolve Conda Python binary dynamically (no hardcoded user paths)
if [[ -n "${CONDA_PREFIX}" && "${CONDA_DEFAULT_ENV}" == "${CONDA_ENV_NAME}" ]]; then
    PYTHON_EXEC="${CONDA_PREFIX}/bin/python"
else
    # Fallback search via conda environment list
    PYTHON_EXEC=$(conda env list 2>/dev/null | grep -E "^${CONDA_ENV_NAME}[[:space:]]" | awk '{print $NF"/bin/python"}')
fi

# Fallback to system python if Conda is not active or environment not found
if [[ -z "${PYTHON_EXEC}" || ! -f "${PYTHON_EXEC}" ]]; then
    PYTHON_EXEC=$(which python)
fi

echo "Using Python binary: ${PYTHON_EXEC}"



# On hybrid Intel/NVIDIA systems, Vulkan may default to the Intel GPU and cause
# crashes. Force the NVIDIA ICD if available; otherwise fall back to the default.
# Skip auto-detection if the user already set VK_ICD_FILENAMES explicitly.
if [[ -n "${VK_ICD_FILENAMES}" ]]; then
    echo "VK_ICD_FILENAMES already set to '${VK_ICD_FILENAMES}'. Skipping auto-detection."
else
    NVIDIA_ICD=$(find /usr/share/vulkan/icd.d /etc/vulkan/icd.d 2>/dev/null -name "nvidia_icd*.json" | head -1)
    if [[ -n "${NVIDIA_ICD}" ]]; then
        echo "NVIDIA Vulkan ICD detected (${NVIDIA_ICD}). Forcing VK_ICD_FILENAMES to use NVIDIA GPU."
        export VK_ICD_FILENAMES="${NVIDIA_ICD}"
    else
        echo "No NVIDIA Vulkan ICD found. Using system default GPU."
    fi
fi

# Start CARLA simulator in the background
echo "Starting CARLA simulator..."
echo "CARLA rendering quality: ${CARLA_QUALITY:-Low}"
./${CARLA_FOLDER_NAME}/CarlaUE4.sh -RenderOffScreen -quality-level="${CARLA_QUALITY:-Low}" -nosound 2>/dev/null &

# Per-run log folder (CAN + AVTP logs of the same run live together)
RUN_DIR="${LOGS_DIR}/run_$(date +%Y%m%d_%H%M%S)"
mkdir -p "${RUN_DIR}"
echo "${RUN_DIR}" > "${LOGS_DIR}/.current_run"
echo "Logs for this run: ${RUN_DIR}"

if [[ "${AVTP}" -eq 1 ]]; then
    echo "Setting up AVTP virtual network..."
    sudo bash "${AVTP_DIR}/setup.sh" --capture --capture-dir "${RUN_DIR}"

    # Mover a ponta veth-s para o Host (permite ao CARLA rodar no Host com acesso ao AVTP L2)
    echo "Exposing AVTP sender interface to Host..."
    sudo ip netns exec sender ip link set veth-s netns 1
    sleep 1
    sudo ip link set dev veth-s up

    # Mover também a ponta veth-r para o Host: o receiver roda no Host e
    # enxerga ao mesmo tempo o vcan0 e o veth-r (a bridge br0 continua no ns switch)
    echo "Exposing AVTP receiver interface to Host..."
    sudo ip netns exec receiver ip link set veth-r netns 1
    sleep 1
    sudo ip link set dev veth-r up
else
    echo "AVTP disabled (use --avtp to enable the camera stream)."
fi



# Set up virtual CAN bus
echo "Setting up virtual CAN bus..."
sudo modprobe vcan
sudo modprobe can-gw
sudo ip link add dev "${VCAN_INTERFACE}" type vcan 2>/dev/null || true
sudo ip link set up "${VCAN_INTERFACE}" 2>/dev/null || true

# Set up attacker CAN bus and bridge it to the main bus via can-gw.
# Frames sent on vcan1 are forwarded to vcan0 and marked 'R' (received) by candump,
# while frames sent directly on vcan0 are marked 'T' (transmitted).
echo "Setting up attacker CAN bus and can-gw bridge..."
sudo ip link add dev vcan1 type vcan
sudo ip link set up vcan1
sudo cangw -A -s vcan1 -d "${VCAN_INTERFACE}" -e 2>/dev/null || true
sudo cangw -A -s "${VCAN_INTERFACE}" -d vcan1 -e 2>/dev/null || true

# Record the main CAN bus for the whole run
echo "Recording CAN traffic on ${VCAN_INTERFACE} -> ${RUN_DIR}/can.log"
candump -x "${VCAN_INTERFACE}" -f "${RUN_DIR}/can.log" &
echo $! > "${LOGS_DIR}/.candump.pid"



# Give CARLA a moment to initialise before connecting clients
echo "Waiting for CARLA to start..."
sleep 5

CLIENT_ARGS=(--vcan "${VCAN_INTERFACE}")
if [[ "${SYNC}" -eq 1 ]]; then
    CLIENT_ARGS+=(--sync)
fi
if [[ -n "${MAP}" ]]; then
    echo "Requesting CARLA map: ${MAP}"
    CLIENT_ARGS+=(--map "${MAP}")
fi
if [[ "${AVTP}" -eq 1 ]]; then
    CLIENT_ARGS+=(--avtp)
    if [[ -n "${CAMERA_RIG}" ]]; then
        echo "Camera rig: ${CAMERA_RIG}"
        CLIENT_ARGS+=(--camera-rig "${CAMERA_RIG}")
    fi
fi


# Executar os módulos Python no Host
echo "Starting CARLA client module..."
sudo -E "${PYTHON_EXEC}" "${SCRIPT_DIR}/CARLA_client_module.py" "${CLIENT_ARGS[@]}" &

# Vehicle controls also hosts the AVTP receiver (camera -> decision engine -> CAN)
VC_ARGS=(--dbc "${DBC_PATH}" --vcan "${VCAN_INTERFACE}")
if [[ "${AVTP}" -eq 1 ]]; then
    VC_ARGS+=(--avtp --avtp-interface veth-r --log-dir "${RUN_DIR}")
    if [[ -n "${CAMERA_RIG}" ]]; then
        VC_ARGS+=(--camera-rig "${CAMERA_RIG}")
    fi
    if [[ -n "${VIDEO_STREAM}" ]]; then
        VC_ARGS+=(--video-stream "${VIDEO_STREAM}")
    fi
    echo "AVTP receiver runs inside the vehicle controls module (one file per camera: ${RUN_DIR}/avtp_<camera>.ts)."
    echo "If the ffplay window does not open, allow root X access with: xhost +local:root"
fi

echo "Starting vehicle controls module..."
if [[ -n "${MODEL}" ]]; then
    VC_ARGS+=(--model "${MODEL}")
    [[ -n "${MODEL_CONFIG}" ]] && VC_ARGS+=(--model-config "${MODEL_CONFIG}")
    echo "Driving model: ${MODEL} (press Y in the vehicle controls window to engage it)"
fi
sudo -E "${PYTHON_EXEC}" "${SCRIPT_DIR}/vehicle_controls_module.py" "${VC_ARGS[@]}" &

echo "Environment is completely up!"
echo "Logs for this run: ${RUN_DIR}"