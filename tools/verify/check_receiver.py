"""
check_receiver.py — Step A2: the receiver splits the camera streams correctly.

Streams the rig from a private CARLA server on veth-s and receives it with the
real AvtpReceiver on veth-r (through the bridge), ticking at 20 Hz of wall-clock
time like a real run (--fast ticks as fast as possible, a stress test), then
checks per camera:

  * every packet sent was received, with no loss reported
  * avtp_<camera>.ts was written and ffprobe sees one H.264 video stream with
    the rig's resolution and as many frames as the camera produced
  * the decision engine callback got every camera's data

Run through tools/verify/run_isolated.sh.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time

from avtp_network.receiver import AvtpReceiver, stream_filename
from decision_engine import DecisionEngine
from sensors.camera import RGBCameraSensor
from sensors.camera_rig import DEFAULT_RIG, load_rig
from tools.verify.common import FIXED_DELTA, Report, SyncWorld, base_parser, connect


def ffprobe(path: str) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v",
         "-show_entries", "stream=codec_name,width,height,nb_read_frames", "-of", "json", path],
        capture_output=True, text=True, timeout=60,
    )
    streams = json.loads(out.stdout or "{}").get("streams", [])
    return streams[0] if len(streams) == 1 else {"error": out.stderr.strip() or f"{len(streams)} video streams"}


def kernel_drops() -> dict:
    """RX drop counters of the namespace's interfaces and the per-CPU backlog."""
    drops = {}
    for dev in ("veth-s-sw", "veth-r-sw", "veth-r", "br0"):
        try:
            with open(f"/sys/class/net/{dev}/statistics/rx_dropped") as f:
                drops[dev] = int(f.read())
        except OSError:
            pass
    with open("/proc/net/softnet_stat") as f:
        drops["softnet_backlog"] = sum(int(line.split()[1], 16) for line in f)
    return drops


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--rig", default=DEFAULT_RIG)
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--fast", action="store_true", help="do not pace the ticks to real time")
    args = parser.parse_args()

    rig = load_rig(args.rig)
    report = Report(args.out, f"check_receiver ({os.path.basename(args.rig)})")
    client = connect(args.host, args.port)

    engine = DecisionEngine()
    receiver = AvtpReceiver("veth-r", output_dir=args.out, video_window=False,
                            on_ts_data=engine.on_ts_data, cameras=rig)
    with SyncWorld(client) as sim:
        receiver.start()
        cameras = [RGBCameraSensor(sim.ego, spec, interface="veth-s") for spec in rig]
        sim.actors.extend(c.sensor for c in cameras)
        with open(os.path.join(args.out, "run.log"), "w") as log, contextlib.redirect_stdout(log):
            next_tick = time.time()
            for _ in range(round(args.seconds / FIXED_DELTA)):
                sim.tick()
                if not args.fast:
                    next_tick += FIXED_DELTA
                    time.sleep(max(0.0, next_tick - time.time()))
            time.sleep(1.0)
            for cam in cameras:
                cam.destroy()          # flushes nothing more; stop sending before closing files
            sim.actors.clear()
            time.sleep(0.5)
            receiver.stop()

    stats = receiver.stats
    report.data = {"receiver": stats, "engine": engine.stats, "kernel_drops": kernel_drops()}
    print(f"  kernel drops: {report.data['kernel_drops']}")
    report.check(set(stats["streams"]) == {c.name for c in rig}, "one stream per rig camera",
                 ", ".join(stats["streams"]))
    for cam in cameras:
        s = stats["streams"].get(cam.name, {"packets_received": 0, "packets_lost": 0})
        report.check(s["packets_received"] == cam.pkts_sent and s["packets_lost"] == 0,
                     f"{cam.name}: all packets received, no loss",
                     f"sent {cam.pkts_sent}, received {s['packets_received']}, lost {s['packets_lost']}")

        path = os.path.join(args.out, stream_filename(cam.name))
        info = ffprobe(path) if os.path.exists(path) else {"error": "file missing"}
        report.data.setdefault("ffprobe", {})[cam.name] = info
        ok = (info.get("codec_name") == "h264"
              and (info.get("width"), info.get("height")) == (cam.spec.width, cam.spec.height))
        report.check(ok, f"{cam.name}: {stream_filename(cam.name)} is {cam.spec.width}x{cam.spec.height} H.264",
                     json.dumps(info))
        frames = int(info.get("nb_read_frames", 0) or 0)
        # The encoder may hold back its last frame(s) until it is flushed.
        report.check(cam.frames_sent - 3 <= frames <= cam.frames_sent,
                     f"{cam.name}: decodable frames in the file",
                     f"{frames} decoded / {cam.frames_sent} encoded")

        chunks = engine.stats["cameras"].get(cam.name, {}).get("chunks_received", 0)
        report.check(chunks == s["packets_received"],
                     f"{cam.name}: decision engine got the stream", f"{chunks} chunks")

    sys.exit(report.finish())


if __name__ == "__main__":
    main()
