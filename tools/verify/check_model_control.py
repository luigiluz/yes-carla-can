"""
check_model_control.py — Step B2: a driving model drives the car over CAN.

Runs the REAL CARLA_client_module.py headless (--sync, vcan0) and, in this
process, the real vehicle controls pieces: KeyboardSenderControl (pygame with
the dummy video driver), DecisionEngine with the "cruise" model and the
CanStateListener. Keys are simulated: Y is posted as a pygame event and the
brake key by patching pygame.key.get_pressed. Checks:

  1. model OFF: nothing pressed, the car stays still
  2. Y engages the model: the car reaches the cruise speed, and the THROTTLE
     frames on CAN carry the model's throttle (no key pressed)
  3. S (brake) disengages the model: the car slows down, THROTTLE on CAN
     goes back to 0 and the model stays OFF after the key is released

Run through tools/verify/run_isolated.sh (needs vcan0 in the namespace).
"""
from __future__ import annotations

import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict

import can
import pygame

import vehicle_controls_module as vcm
from autonomy.inputs.can_state import CanStateListener
from autonomy.registry import create_model
from can_network.dbc import REQUIRED_SIGNALS
from can_network.network import CAN_Network
from decision_engine import DecisionEngine
from tools.verify.check_can_state import find_hero
from tools.verify.common import Report, base_parser, connect, place_hero

DBC = "data/carla.dbc"


class ThrottleSniffer:
    """Decodes THROTTLE frames seen on the bus (what the CARLA client receives)."""

    def __init__(self, channel, db):
        self.bus = can.Bus(interface="socketcan", channel=channel)
        self.frame_id = db.get_message_by_name("THROTTLE").frame_id
        self.db = db
        self.values = []      # (time, throttle 0..1)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        while not self._stop.is_set():
            msg = self.bus.recv(timeout=0.2)
            if msg is not None and msg.arbitration_id == self.frame_id:
                raw = self.db.decode_message(msg.arbitration_id, msg.data)[REQUIRED_SIGNALS["THROTTLE"]]
                self.values.append((time.time(), raw / 255.0))

    def between(self, t0, t1):
        return [v for t, v in self.values if t0 <= t < t1]

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=1)
        self.bus.shutdown()


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--vcan", default="vcan0")
    parser.add_argument("--target-speed", type=float, default=6.0)
    args = parser.parse_args()
    report = Report(args.out, "check_model_control")

    client_log = open(os.path.join(args.out, "client_module.log"), "w")
    proc = subprocess.Popen(
        [sys.executable, "CARLA_client_module.py", "--sync", "--vcan", args.vcan,
         "--filter", "vehicle.lincoln.mkz_2020",
         "--host", args.host, "--port", str(args.port)],
        stdout=client_log, stderr=subprocess.STDOUT,
    )
    listener = sniffer = engine = None
    pressed = defaultdict(bool)
    try:
        world = connect(args.host, args.port).get_world()
        hero = find_hero(world)
        report.check(hero is not None, "client module spawned the hero vehicle")
        if hero is None:
            return report.finish()

        place_hero(world, hero, length=150.0)

        def speed():
            v = hero.get_velocity()
            return math.sqrt(v.x ** 2 + v.y ** 2 + v.z ** 2)

        pygame.init()
        pygame.display.set_mode((1, 1))
        pygame.key.get_pressed = lambda: pressed          # simulated keyboard

        can_net = CAN_Network(dbc_path=DBC, channel=args.vcan)
        listener = CanStateListener(DBC, channel=args.vcan).start()
        sniffer = ThrottleSniffer(args.vcan, listener.db)
        engine = DecisionEngine(decode_video=False, ego_source=listener.snapshot,
                                model=create_model("cruise", {"target_speed": args.target_speed}))
        controller = vcm.KeyboardSenderControl(can_net, decision_engine=engine)
        clock = pygame.time.Clock()

        speeds = []     # (time, speed)

        def run(seconds):
            end = time.time() + seconds
            while time.time() < end:
                clock.tick(60)
                controller.parse_events(clock, can_net)
                speeds.append((time.time(), speed()))

        def press_y():
            pygame.event.post(pygame.event.Event(pygame.KEYUP, key=pygame.K_y, mod=0))

        # 1. Model OFF
        t0 = time.time()
        run(3.0)
        report.check(speed() < 0.5 and not engine.engaged, "model OFF: the car stays still",
                     f"speed {speed():.2f} m/s")

        # 2. Engage with Y
        press_y()
        t1 = time.time()
        run(15.0)
        t2 = time.time()
        last = [v for t, v in speeds if t >= t2 - 3.0]
        v_cruise = sum(last) / len(last)
        c = hero.get_control()
        applied = dict(throttle=c.throttle, steer=c.steer, brake=c.brake, hand_brake=c.hand_brake,
                       reverse=c.reverse, manual_gear_shift=c.manual_gear_shift, gear=c.gear)
        print(f"  applied control while engaged: {applied}")
        report.check(engine.engaged, "Y engaged the model", engine.model_status["status"])
        report.check(abs(v_cruise - args.target_speed) < 1.0, "the model drives the car to its cruise speed",
                     f"{v_cruise:.2f} m/s average over the last 3 s (target {args.target_speed})")
        thr_on = sniffer.between(t1 + 1.0, t2)
        report.check(bool(thr_on) and max(thr_on) > 0.05,
                     "THROTTLE frames on CAN carry the model's throttle (no key pressed)",
                     f"{len(thr_on)} frames, max {max(thr_on, default=0):.2f}")
        thr_off = sniffer.between(t0 + 0.5, t1)
        report.check(bool(thr_off) and max(thr_off) == 0.0, "THROTTLE on CAN was 0 while the model was OFF",
                     f"{len(thr_off)} frames, max {max(thr_off, default=0):.2f}")

        # 3. Driver brake disengages
        pressed[pygame.K_s] = True
        t3 = time.time()
        run(2.0)
        pressed[pygame.K_s] = False
        run(3.0)
        t4 = time.time()
        report.check(not engine.engaged and "driver brake" in engine.model_status["status"],
                     "brake (S) disengaged the model", engine.model_status["status"])
        report.check(speed() < v_cruise - 2.0, "the car slowed down after the takeover",
                     f"{v_cruise:.2f} → {speed():.2f} m/s")
        thr_after = sniffer.between(t3 + 0.3, t4)
        report.check(bool(thr_after) and max(thr_after) == 0.0,
                     "THROTTLE on CAN back to the driver's 0 after the takeover",
                     f"{len(thr_after)} frames, max {max(thr_after, default=0):.2f}")
        report.data = {"cruise_speed": round(v_cruise, 2), "final_speed": round(speed(), 2),
                       "model_steps": engine.model_status["steps"]}
    finally:
        for part in (engine, listener, sniffer):
            if part is not None:
                part.stop()
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        client_log.close()
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
