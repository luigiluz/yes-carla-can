"""
check_modules_startup.py — Both real modules start and stop with the given flags.

Starts CARLA_client_module.py and vehicle_controls_module.py as separate
processes (headless, pygame dummy driver), exactly as 1_up_environment.sh
would, waits --seconds, and checks that:

  * both processes are still running (no crash at startup or in the loop)
  * the vehicle controls module received video and CAN state (from its log)
  * SIGTERM shuts both down cleanly (exit code, AVTP reception summary)

Default: the --tcp configuration (needs TCP_CODE_DIR, TCP_CKPT). Use
--model cruise / --no-avtp for lighter configurations.
Run through tools/verify/run_isolated.sh.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

from tools.verify.common import Report, base_parser, connect

RIG = "data/camera_rigs/tcp.json"


def stop(proc, timeout=25):
    proc.send_signal(signal.SIGTERM)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        return None


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--vcan", default="vcan0")
    parser.add_argument("--seconds", type=float, default=25.0)
    parser.add_argument("--model", default="tcp")
    parser.add_argument("--no-avtp", action="store_true")
    args = parser.parse_args()
    report = Report(args.out, f"check_modules_startup (model {args.model})")
    avtp = not args.no_avtp

    client_cmd = [sys.executable, "CARLA_client_module.py", "--sync", "--vcan", args.vcan,
                  "--filter", "vehicle.lincoln.mkz_2020", "--host", args.host, "--port", str(args.port)]
    vc_cmd = [sys.executable, "vehicle_controls_module.py", "--vcan", args.vcan,
              "--carla-host", args.host, "--carla-port", str(args.port), "--no-video-window",
              "--model", args.model]
    if avtp:
        client_cmd += ["--avtp", "--camera-rig", RIG]
        vc_cmd += ["--avtp", "--avtp-interface", "veth-r", "--camera-rig", RIG, "--log-dir", args.out]
    if args.model == "tcp":
        vc_cmd += ["--model-config", json.dumps({"code_dir": os.environ.get("TCP_CODE_DIR", ""),
                                                 "ckpt": os.environ.get("TCP_CKPT", "")})]

    client_log = os.path.join(args.out, "client_module.log")
    vc_log = os.path.join(args.out, "vehicle_controls.log")
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    client = subprocess.Popen(client_cmd, stdout=open(client_log, "w"), stderr=subprocess.STDOUT, env=env)
    connect(args.host, args.port)
    time.sleep(8)                                    # let the client spawn the car and sensors
    vc = subprocess.Popen(vc_cmd, stdout=open(vc_log, "w"), stderr=subprocess.STDOUT, env=env)
    time.sleep(args.seconds)

    report.check(client.poll() is None, "CARLA client module still running", f"exit code {client.poll()}")
    report.check(vc.poll() is None, "vehicle controls module still running", f"exit code {vc.poll()}")
    vc_rc = stop(vc)
    client_rc = stop(client)
    vc_text = open(vc_log).read()
    report.check("Traceback" not in vc_text, "no Python traceback in the vehicle controls log")
    if args.model:
        report.check("press Y to engage" in vc_text, f"driving model '{args.model}' loaded",
                     next((l for l in vc_text.splitlines() if "[TCP] loaded" in l or "driving model" in l), ""))
    if avtp:
        report.check("Reception Summary" in vc_text and "Streams          : 3" in vc_text,
                     "AVTP receiver got the 3 camera streams and printed its summary on SIGTERM")
        sizes = {c: os.path.getsize(os.path.join(args.out, f"avtp_{c}.ts"))
                 for c in ("front", "left", "right") if os.path.exists(os.path.join(args.out, f"avtp_{c}.ts"))}
        report.check(len(sizes) == 3 and min(sizes.values()) > 100_000, "a .ts file per camera in the log dir",
                     ", ".join(f"{c} {s // 1024} KB" for c, s in sizes.items()))
    report.check(vc_rc == 0, "vehicle controls module exited cleanly on SIGTERM", f"exit code {vc_rc}")
    report.check(client_rc == 0, "client module exited cleanly on SIGTERM", f"exit code {client_rc}")
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
