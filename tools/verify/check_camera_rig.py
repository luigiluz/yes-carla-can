"""
check_camera_rig.py — Step A1: the camera rig is streamed over AVTP correctly.

Spawns an ego vehicle in a private CARLA server, attaches one RGBCameraSensor
per rig camera sending on veth-s, sniffs veth-r (through the bridge) and checks:

  * every camera is mounted where the rig says (relative to the vehicle)
  * each camera produces images at its configured rate (capped by the 20 Hz tick)
  * every rig stream ID appears on the wire, and no other
  * each stream's AVTP sequence numbers have no gaps, and every packet sent arrives

Saves the last image of each camera as <out>/<name>.png.
Run through tools/verify/run_isolated.sh.
"""
from __future__ import annotations

import contextlib
import math
import os
import sys
import time

import numpy as np
from PIL import Image

from sensors.camera import RGBCameraSensor
from sensors.camera_rig import DEFAULT_RIG, load_rig
from tools.verify.common import FIXED_DELTA, AvtpSniffer, Report, SyncWorld, base_parser, connect


def relative_pose(vehicle, sensor):
    """Sensor location (x, y, z) and yaw relative to the vehicle frame."""
    v_tf = vehicle.get_transform()
    s_tf = sensor.get_transform()
    inv = np.array(v_tf.get_inverse_matrix())
    loc = inv @ np.array([s_tf.location.x, s_tf.location.y, s_tf.location.z, 1.0])
    yaw = (s_tf.rotation.yaw - v_tf.rotation.yaw + 180.0) % 360.0 - 180.0
    return loc[:3], yaw


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--rig", default=DEFAULT_RIG)
    parser.add_argument("--seconds", type=float, default=5.0, help="simulated seconds to stream")
    parser.add_argument("--tx", default="veth-s")
    parser.add_argument("--rx", default="veth-r")
    args = parser.parse_args()

    rig = load_rig(args.rig)
    report = Report(args.out, f"check_camera_rig ({os.path.basename(args.rig)})")
    print(f"Rig {args.rig}: {[c.name for c in rig]}")

    client = connect(args.host, args.port)
    ticks = round(args.seconds / FIXED_DELTA)
    with SyncWorld(client) as sim:
        sniffer = AvtpSniffer(args.rx).start()
        cameras = [RGBCameraSensor(sim.ego, spec, interface=args.tx) for spec in rig]
        sim.actors.extend(c.sensor for c in cameras)
        sim.tick(2)
        start_frames = {c.name: c.frames_sent for c in cameras}

        tx_log = os.path.join(args.out, "camera_tx.log")
        t0 = time.time()
        with open(tx_log, "w") as log, contextlib.redirect_stdout(log):
            sim.tick(ticks)
            time.sleep(1.0)          # let callbacks finish and packets arrive
        wall = time.time() - t0
        sniffer.stop()

        for cam in cameras:
            spec = cam.spec
            loc, yaw = relative_pose(sim.ego, cam.sensor)
            if spec.mount == "hood":
                report.check(loc[0] > 0 and abs(loc[1]) < 0.05 and abs(yaw) < 1.0,
                             f"{cam.name}: mounted on the hood, facing forward",
                             f"x={loc[0]:.2f} y={loc[1]:.2f} z={loc[2]:.2f} yaw={yaw:.1f}")
            else:
                err = math.dist(loc, (spec.x, spec.y, spec.z))
                report.check(err < 0.05 and abs(yaw - spec.yaw) < 1.0,
                             f"{cam.name}: pose matches the rig",
                             f"x={loc[0]:.2f} y={loc[1]:.2f} z={loc[2]:.2f} yaw={yaw:.1f} "
                             f"(rig {spec.x}, {spec.y}, {spec.z}, {spec.yaw})")

            attrs = cam.sensor.attributes
            report.check(
                (int(attrs["image_size_x"]), int(attrs["image_size_y"])) == (spec.width, spec.height)
                and abs(float(attrs["fov"]) - spec.fov) < 1e-3,
                f"{cam.name}: resolution and fov", f"{attrs['image_size_x']}x{attrs['image_size_y']} fov {attrs['fov']}")

            frames = cam.frames_sent - start_frames[cam.name]
            expected = min(spec.fps, 1.0 / FIXED_DELTA) * args.seconds
            report.check(abs(frames - expected) <= max(2, 0.1 * expected),
                         f"{cam.name}: frame rate", f"{frames} images in {args.seconds:.1f} s simulated (expected ~{expected:.0f})")

            got = sniffer.packets.get(spec.stream_id, 0)
            report.check(got > 0 and got == cam.pkts_sent and sniffer.gaps.get(spec.stream_id, 0) == 0,
                         f"{cam.name}: AVTP stream {spec.stream_id_hex} complete on {args.rx}",
                         f"sent {cam.pkts_sent}, received {got}, sequence gaps {sniffer.gaps.get(spec.stream_id, 0)}")

            if cam.array is not None:
                Image.fromarray(np.ascontiguousarray(cam.array)).save(os.path.join(args.out, f"{cam.name}.png"))

        unexpected = set(sniffer.packets) - {c.stream_id for c in rig}
        report.check(not unexpected, "no unexpected stream IDs",
                     ", ".join(f"0x{s:016X}" for s in unexpected) or "none")
        report.data = {
            "simulated_seconds": args.seconds, "wall_seconds": round(wall, 2),
            "packets_per_stream": {f"0x{k:016X}": v for k, v in sniffer.packets.items()},
            "frames_per_camera": {c.name: c.frames_sent - start_frames[c.name] for c in cameras},
        }
        for cam in cameras:
            cam.destroy()
        sim.actors.clear()

    sys.exit(report.finish())


if __name__ == "__main__":
    main()
