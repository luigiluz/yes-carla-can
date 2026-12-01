"""
check_can_state.py — Step B1: real-time sync stepping and ego state over CAN.

Runs the REAL CARLA_client_module.py headless (--sync, vcan0) against the
private CARLA server, then acts like the vehicle controls module: sends
THROTTLE on CAN and reads the ego state back with CanStateListener. Checks:

  * in --sync the client advances ~20 ticks per wall-clock second, so
    simulated time runs at real time
  * the car moves because of the THROTTLE frames sent on CAN (control path)
  * SPEED, GNSS and IMU_COMPASS decoded from CAN match CARLA's ground truth
  * SPEED is sent at its DBC cycle time (20 Hz)

Run through tools/verify/run_isolated.sh (needs vcan0 in the namespace).
"""
from __future__ import annotations

import math
import os
import signal
import statistics
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import can

from autonomy.inputs.can_state import CanStateListener
from can_network.network import CAN_Network
from tools.verify.common import Report, base_parser, connect, place_hero

DBC = "data/carla.dbc"


def angle_diff(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def find_hero(world, timeout=90.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for actor in world.get_actors().filter("vehicle.*"):
            if actor.attributes.get("role_name") == "hero":
                return actor
        time.sleep(1.0)
    return None


class FrameCounter:
    """Counts CAN frames per arbitration ID on a bus."""

    def __init__(self, channel):
        self.bus = can.Bus(interface="socketcan", channel=channel)
        self.counts = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        while not self._stop.is_set():
            msg = self.bus.recv(timeout=0.2)
            if msg is not None:
                self.counts[msg.arbitration_id] = self.counts.get(msg.arbitration_id, 0) + 1

    def snapshot(self):
        return dict(self.counts)

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=1)
        self.bus.shutdown()


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--vcan", default="vcan0")
    parser.add_argument("--seconds", type=float, default=10.0, help="wall-clock measurement window")
    args = parser.parse_args()
    report = Report(args.out, "check_can_state")

    client_log = open(os.path.join(args.out, "client_module.log"), "w")
    proc = subprocess.Popen(
        [sys.executable, "CARLA_client_module.py", "--sync", "--vcan", args.vcan,
         "--filter", "vehicle.lincoln.mkz_2020",
         "--host", args.host, "--port", str(args.port)],
        stdout=client_log, stderr=subprocess.STDOUT,
    )
    listener = counter = None
    try:
        carla_client = connect(args.host, args.port)
        world = carla_client.get_world()
        hero = find_hero(world)
        report.check(hero is not None, "client module spawned the hero vehicle")
        if hero is None:
            return report.finish()
        carla_map = world.get_map()
        place_hero(world, hero, length=200.0)

        listener = CanStateListener(DBC, channel=args.vcan).start()
        counter = FrameCounter(args.vcan)
        net = CAN_Network(dbc_path=DBC, channel=args.vcan)     # acts as vehicle controls
        throttle = SimpleNamespace(throttle=0.6)
        time.sleep(2.0)                                         # let the client settle

        samples = []
        frame0, sim0, wall0 = None, None, time.time()
        counts0 = counter.snapshot()
        while time.time() - wall0 < args.seconds:
            net.send_throttle_msg(throttle)                     # THROTTLE every 100 ms, as in the DBC
            snap = world.get_snapshot()
            if frame0 is None:
                frame0, sim0 = snap.frame, snap.timestamp.elapsed_seconds
            ego = listener.snapshot()
            v = hero.get_velocity()
            loc, rot = hero.get_location(), hero.get_transform().rotation
            geo = carla_map.transform_to_geolocation(loc)
            samples.append(dict(ego=ego, speed=math.sqrt(v.x ** 2 + v.y ** 2 + v.z ** 2),
                                compass=(rot.yaw + 90.0) % 360.0, lat=geo.latitude, lon=geo.longitude))
            time.sleep(0.1)
        wall = time.time() - wall0
        snap = world.get_snapshot()
        ticks, sim = snap.frame - frame0, snap.timestamp.elapsed_seconds - sim0
        counts = counter.snapshot()

        # 1. Real-time stepping
        report.check(abs(ticks / wall - 20.0) <= 2.0, "--sync advances ~20 ticks per second",
                     f"{ticks} ticks in {wall:.1f} s wall = {ticks / wall:.1f} Hz")
        report.check(abs(sim / wall - 1.0) <= 0.1, "simulated time runs at real time",
                     f"{sim:.1f} s simulated / {wall:.1f} s wall = {sim / wall:.2f}")

        # 2. Control path: THROTTLE on CAN moves the car
        final_speed = max(s["speed"] for s in samples)
        report.check(final_speed > 3.0, "car accelerates from THROTTLE frames sent on CAN",
                     f"top speed {final_speed:.1f} m/s in {wall:.0f} s")

        # 3. Ego state over CAN vs ground truth (skip samples before data arrived)
        valid = [s for s in samples if s["ego"].complete]
        report.check(len(valid) >= 0.8 * len(samples), "ego state received over CAN",
                     f"{len(valid)}/{len(samples)} samples complete")
        if valid:
            speed_err = statistics.median(abs(s["ego"].speed - s["speed"]) for s in valid)
            hdg_err = statistics.median(angle_diff(s["ego"].compass, s["compass"]) for s in valid)
            pos_err_m = statistics.median(
                math.hypot((s["ego"].lat - s["lat"]) * 111_320,
                           (s["ego"].lon - s["lon"]) * 111_320 * math.cos(math.radians(s["lat"])))
                for s in valid)
            report.check(speed_err < 0.3, "SPEED over CAN matches CARLA", f"median error {speed_err:.3f} m/s")
            report.check(hdg_err < 1.0, "IMU_COMPASS over CAN matches the vehicle heading", f"median error {hdg_err:.2f} deg")
            # The GNSS sensor sits 1 m ahead of the vehicle origin and data lags up to one tick.
            report.check(pos_err_m < 3.0, "GNSS over CAN matches the vehicle position", f"median error {pos_err_m:.2f} m")

        # 4. Message rates
        db = listener.db
        rates = {name: (counts.get(db.get_message_by_name(name).frame_id, 0)
                        - counts0.get(db.get_message_by_name(name).frame_id, 0)) / wall
                 for name in ("SPEED", "GNSS", "IMU_COMPASS")}
        report.check(abs(rates["SPEED"] - 20.0) <= 2.0, "SPEED sent at its 50 ms DBC cycle",
                     f"{rates['SPEED']:.1f} Hz")
        report.data = {"ticks": ticks, "wall_s": round(wall, 2), "sim_s": round(sim, 2),
                       "rates_hz": {k: round(v, 1) for k, v in rates.items()},
                       "final_speed": round(final_speed, 2)}
        print(f"  message rates: { {k: round(v, 1) for k, v in rates.items()} }")
    finally:
        if listener:
            listener.stop()
        if counter:
            counter.stop()
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        client_log.close()
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
