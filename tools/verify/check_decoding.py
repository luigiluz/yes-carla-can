"""
check_decoding.py — Step A3: the decision engine decodes every camera stream.

Streams the rig from a private CARLA server on veth-s, receives it on veth-r
with AvtpReceiver and decodes it in the DecisionEngine, ticking at 20 Hz of
wall-clock time (like a real-time run). Checks per camera:

  * frames are decoded at about the camera's rate, with no decode errors
  * the latest decoded frame matches one of the latest images CARLA produced
    for that camera (PSNR >= --min-psnr; H.264 "ultrafast" gives ~24-32 dB on
    CARLA scenes), and matches it clearly better (by --min-margin dB) than the
    images of any other camera, so a stream mix-up is caught

Saves <out>/decoded_<camera>.png and, for 3-camera rigs, decoded_stitched.png
(left | front | right).
Run through tools/verify/run_isolated.sh.
"""
from __future__ import annotations

import contextlib
import os
import sys
import time
from collections import deque

import numpy as np
from PIL import Image

from avtp_network.receiver import AvtpReceiver
from decision_engine import DecisionEngine
from sensors.camera import RGBCameraSensor
from sensors.camera_rig import DEFAULT_RIG, load_rig
from tools.verify.common import FIXED_DELTA, Report, SyncWorld, base_parser, connect


def psnr(a: np.ndarray, b: np.ndarray) -> float:
    mse = np.mean((a.astype(np.float64) - b.astype(np.float64)) ** 2)
    return float("inf") if mse == 0 else 10 * np.log10(255.0 ** 2 / mse)


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--rig", default=DEFAULT_RIG)
    parser.add_argument("--seconds", type=float, default=6.0)
    parser.add_argument("--min-psnr", type=float, default=20.0)
    parser.add_argument("--min-margin", type=float, default=8.0,
                        help="dB by which a frame must match its own camera better than any other")
    args = parser.parse_args()

    rig = load_rig(args.rig)
    report = Report(args.out, f"check_decoding ({os.path.basename(args.rig)})")
    client = connect(args.host, args.port)

    engine = DecisionEngine(cameras=[c.name for c in rig])
    receiver = AvtpReceiver("veth-r", video_window=False, on_ts_data=engine.on_ts_data, cameras=rig)
    recent = {c.name: deque(maxlen=6) for c in rig}     # last raw CARLA images per camera
    with SyncWorld(client) as sim:
        receiver.start()
        cameras = [RGBCameraSensor(sim.ego, spec, interface="veth-s") for spec in rig]
        sim.actors.extend(c.sensor for c in cameras)
        sim.ego.set_autopilot(False)
        with open(os.path.join(args.out, "run.log"), "w") as log, contextlib.redirect_stdout(log):
            next_tick = time.time()
            for _ in range(round(args.seconds / FIXED_DELTA)):
                sim.tick()
                for cam in cameras:
                    if cam.array is not None and (not recent[cam.name] or recent[cam.name][-1] is not cam.array):
                        recent[cam.name].append(cam.array)
                next_tick += FIXED_DELTA                 # real-time pacing: 20 ticks per second
                time.sleep(max(0.0, next_tick - time.time()))
            fps_live = {c.name: engine.stats["cameras"][c.name].get("fps", 0) for c in rig}
            time.sleep(0.5)
            for cam in cameras:
                cam.destroy()
            sim.actors.clear()
            receiver.stop()
            engine.stop()

    stats = engine.stats["cameras"]
    report.data = {"engine": stats, "fps_while_streaming": fps_live}
    decoded = {}
    for cam in cameras:
        s = stats[cam.name]
        expected_fps = min(cam.spec.fps, 1.0 / FIXED_DELTA)
        report.check(abs(fps_live[cam.name] - expected_fps) <= 0.15 * expected_fps,
                     f"{cam.name}: decoded at the camera's rate",
                     f"{fps_live[cam.name]:.1f} fps (expected ~{expected_fps:.0f})")
        report.check(s["frames_decoded"] >= cam.frames_sent - 3 and s["decode_errors"] == 0,
                     f"{cam.name}: every frame decoded",
                     f"{s['frames_decoded']} decoded / {cam.frames_sent} sent, errors {s['decode_errors']}")
        frame = engine.latest_frame(cam.name)
        if frame is None:
            report.check(False, f"{cam.name}: decoded image matches CARLA", "no frame decoded")
            continue
        best = max((psnr(frame.image, raw) for raw in recent[cam.name]), default=0.0)
        others = [psnr(frame.image, raw) for other in cameras if other.name != cam.name
                  and other.spec.width == cam.spec.width and other.spec.height == cam.spec.height
                  for raw in recent[other.name]]
        other_best = max(others, default=0.0)
        report.check(frame.image.shape == (cam.spec.height, cam.spec.width, 3) and best >= args.min_psnr,
                     f"{cam.name}: decoded image matches CARLA",
                     f"shape {frame.image.shape}, best PSNR {best:.1f} dB over the last {len(recent[cam.name])} images")
        if others:
            report.check(best - other_best >= args.min_margin,
                         f"{cam.name}: decoded image is this camera, not another",
                         f"{best:.1f} dB vs {other_best:.1f} dB for the best other camera")
        decoded[cam.name] = frame.image
        Image.fromarray(frame.image).save(os.path.join(args.out, f"decoded_{cam.name}.png"))

    if {"left", "front", "right"} <= set(decoded):
        Image.fromarray(np.hstack([decoded["left"], decoded["front"], decoded["right"]])).save(
            os.path.join(args.out, "decoded_stitched.png"))

    sys.exit(report.finish())


if __name__ == "__main__":
    main()
