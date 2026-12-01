"""
check_tcp_drive.py — Step B4: TCP drives the car, closed loop, over AVTP and CAN.

Runs the REAL CARLA_client_module.py headless (--sync --avtp with the TCP
camera rig). In this process, the same pieces as the vehicle controls module:
AvtpReceiver on veth-r → DecisionEngine (decoders + TCP model) with the ego
state from CAN and the route from navigation (map fetched from CARLA), and
KeyboardSenderControl sending the final control on CAN. Y is pressed once
(simulated) and TCP drives for --seconds. Checks:

  * TCP runs at close to its rate and stays engaged (no errors, no takeover)
  * the car drives a minimum distance along the route
  * it stays close to the planned route (within about a lane)
  * no collision reported on CAN

Options: --goal <spawn index> (drive there; TCP must hand back control at the
goal), --tcp-profile <name> (data/models/tcp_profiles/), --keep-traffic-lights
(lights cycle; default all green), --traffic <n> (autopilot cars, approximate).
Prints how long the car stood still while braking and why (red light, vehicle
ahead, nothing obvious) and which TCP branch asked for the brake.

Saves drive.csv (time, speed, command, controls, both branches' brakes, traffic
light, vehicle ahead, distance to route),
tcp_input_<t>.png (the stitched image TCP saw) and route.png.
Needs TCP_CODE_DIR and TCP_CKPT, and CARLA at Epic quality (TCP does not drive
on the Low-quality render): CARLA_QUALITY=Epic tools/verify/run_isolated.sh ...
"""
from __future__ import annotations

import csv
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
from autonomy.models.tcp import TCPModel, preprocess_cameras
from autonomy.navigation.map_source import fetch_map
from autonomy.navigation.navigator import Navigator
from autonomy.navigation.route_planner import RoutePlanner
from avtp_network.receiver import AvtpReceiver
from can_network.network import CAN_Network
from decision_engine import DecisionEngine
from sensors.camera_rig import load_rig
from tools.verify.check_can_state import find_hero
from tools.verify.check_navigation import save_plot
from tools.verify.common import Report, base_parser, connect, place_hero

DBC = "data/carla.dbc"
RIG = "data/camera_rigs/tcp.json"


def vehicle_ahead(world, hero, max_dist=30.0, half_width=2.5):
    """Distance (m) to the nearest vehicle in the hero's lane corridor ahead, or None."""
    tf = hero.get_transform()
    fwd, right, loc = tf.get_forward_vector(), tf.get_right_vector(), tf.location
    best = None
    for v in world.get_actors().filter("vehicle.*"):
        if v.id == hero.id:
            continue
        d = v.get_location() - loc
        ahead = d.x * fwd.x + d.y * fwd.y
        side = d.x * right.x + d.y * right.y
        if 0 < ahead < max_dist and abs(side) < half_width and (best is None or ahead < best):
            best = ahead
    return best


def stop_reason(row):
    """Why the car is standing still while TCP brakes (for the stop summary)."""
    if row["light"] in ("Red", "Yellow"):
        return "red/yellow light"
    if row["vehicle_ahead_m"] != "":
        return "vehicle ahead"
    return "nothing obvious"


class EventCounter:
    """Counts COLLISION and LANE_INVASION frames on CAN."""

    def __init__(self, channel, db):
        self.bus = can.Bus(interface="socketcan", channel=channel)
        self.ids = {db.get_message_by_name(n).frame_id: n for n in ("COLLISION", "LANE_INVASION")}
        self.counts = defaultdict(int)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        while not self._stop.is_set():
            msg = self.bus.recv(timeout=0.2)
            if msg is not None and msg.arbitration_id in self.ids:
                self.counts[self.ids[msg.arbitration_id]] += 1

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=1)
        self.bus.shutdown()


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--vcan", default="vcan0")
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--min-distance", type=float, default=30.0)
    parser.add_argument("--seed", type=int, default=3)
    parser.add_argument("--tcp-profile", default="b2d", help="TCP tuning profile (data/models/tcp_profiles/) or file")
    parser.add_argument("--goal", type=int, default=None,
                        help="spawn-point index to drive to (as if clicked on the mini-map); the check then "
                             "expects TCP to reach it and hand back control")
    parser.add_argument("--traffic", type=int, default=0,
                        help="spawn this many autopilot vehicles (approximate: they run on a second, "
                             "asynchronous Traffic Manager and may drive into the hero car)")
    parser.add_argument("--keep-traffic-lights", action="store_true",
                        help="leave traffic lights cycling (default: all green, so the check measures "
                             "route following, not waiting at red lights)")
    args = parser.parse_args()
    report = Report(args.out, f"check_tcp_drive (profile {args.tcp_profile})")
    rig = load_rig(RIG)

    proc = subprocess.Popen(
        [sys.executable, "CARLA_client_module.py", "--sync", "--avtp", "--camera-rig", RIG,
         "--vcan", args.vcan, "--filter", "vehicle.lincoln.mkz_2020",
         "--host", args.host, "--port", str(args.port)],
        stdout=open(os.path.join(args.out, "client_module.log"), "w"), stderr=subprocess.STDOUT,
    )
    parts = []
    try:
        world = connect(args.host, args.port).get_world()
        hero = find_hero(world)
        report.check(hero is not None, "client module spawned the hero vehicle")
        if hero is None:
            return report.finish()
        place_hero(world, hero, length=120.0)
        if not args.keep_traffic_lights:
            import carla
            for light in world.get_actors().filter("traffic.traffic_light"):
                light.set_state(carla.TrafficLightState.Green)
            world.freeze_all_traffic_lights(True)

        if args.traffic:
            import carla, random
            # The client module (which ticks the world) already runs the synchronous
            # Traffic Manager on port 8000; this process gets its own, asynchronous one.
            tm = connect(args.host, args.port).get_trafficmanager(8001)
            tm.set_synchronous_mode(False)
            bps = world.get_blueprint_library().filter("vehicle.*")
            bps = [b for b in bps if int(b.get_attribute("number_of_wheels")) == 4]
            spawned = 0
            for sp in random.Random(args.seed).sample(world.get_map().get_spawn_points(), args.traffic * 2):
                v = world.try_spawn_actor(random.Random(spawned).choice(bps), sp)
                if v is not None:
                    v.set_autopilot(True, 8001)
                    spawned += 1
                if spawned >= args.traffic:
                    break
            print(f"[check] spawned {spawned} autopilot vehicles")

        # ── the vehicle controls side ──
        pygame.init()
        pygame.display.set_mode((1, 1))
        pressed = defaultdict(bool)
        pygame.key.get_pressed = lambda: pressed

        listener = CanStateListener(DBC, channel=args.vcan).start()
        parts.append(listener)
        events = EventCounter(args.vcan, listener.db)
        parts.append(events)
        map_info = fetch_map(args.host, args.port)
        navigator = Navigator(map_info, planner=RoutePlanner(map_info.map, seed=args.seed))
        if args.goal is not None:
            sp = map_info.map.get_spawn_points()[args.goal].location
            navigator.set_goal((sp.x, sp.y))
        model = TCPModel(tuning=args.tcp_profile)              # TCP_CODE_DIR / TCP_CKPT
        engine = DecisionEngine(cameras=[c.name for c in rig], model=model,
                                ego_source=listener.snapshot, route_source=navigator.route_info,
                                on_engage=navigator.reset)
        parts.append(engine)
        receiver = AvtpReceiver("veth-r", output_dir=None, video_window=False,
                                on_ts_data=engine.on_ts_data, cameras=rig)
        receiver.start()
        parts.append(receiver)
        can_net = CAN_Network(dbc_path=DBC, channel=args.vcan)
        controller = vcm.KeyboardSenderControl(can_net, decision_engine=engine)
        clock = pygame.time.Clock()

        # wait for video from all cameras
        deadline = time.time() + 30
        while time.time() < deadline and any(engine.latest_frame(c.name) is None for c in rig):
            clock.tick(60)
            controller.parse_events(clock, can_net)
        report.check(all(engine.latest_frame(c.name) is not None for c in rig),
                     "video of all 3 cameras decoded before engaging")

        pygame.event.post(pygame.event.Event(pygame.KEYUP, key=pygame.K_y, mod=0))
        rows, last_loc, travelled, dist_route, path = [], hero.get_location(), 0.0, [], []
        t_start = time.time()
        next_sample, next_image = t_start, t_start + 10.0
        steps0 = None
        while time.time() - t_start < args.seconds and not navigator.arrived:
            clock.tick(60)
            controller.parse_events(clock, can_net)
            now = time.time()
            if steps0 is None and engine.model_status["steps"] > 0:
                steps0, t_steps0 = engine.model_status["steps"], now
            if now >= next_sample:
                next_sample += 0.5
                loc = hero.get_location()
                travelled += math.hypot(loc.x - last_loc.x, loc.y - last_loc.y)
                last_loc = loc
                path.append((loc.x, loc.y))
                st = engine.model_status
                v = hero.get_velocity()
                d = navigator.route_input.distance_to_route((loc.x, loc.y)) if navigator.route_input else float("nan")
                if navigator.route_input:
                    dist_route.append(d)
                cmd, route = st["command"], st["route"]
                rows.append({"t": round(now - t_start, 1), "speed": round(math.hypot(v.x, v.y), 2),
                             "engaged": st["engaged"], "route_cmd": route.command if route else "",
                             "throttle": round(cmd.throttle, 3) if cmd else "", "steer": round(cmd.steer, 3) if cmd else "",
                             "brake": round(cmd.brake, 2) if cmd else "", "dist_to_route": round(d, 2),
                             "step_ms": st["step_ms"],
                             "brake_ctrl": round(model.last.get("brake_ctrl", float("nan")), 3),
                             "brake_traj": round(model.last.get("brake_traj", float("nan")), 3),
                             "light": str(hero.get_traffic_light_state()) if hero.is_at_traffic_light() else "",
                             "vehicle_ahead_m": "" if (va := vehicle_ahead(world, hero)) is None else round(va, 1)})
            if now >= next_image:
                next_image += 20.0
                frames = [engine.latest_frame(n) for n in ("left", "front", "right")]
                if all(frames):
                    from PIL import Image
                    Image.fromarray(preprocess_cameras(*(f.image for f in frames))).save(
                        os.path.join(args.out, f"tcp_input_{int(now - t_start):02d}s.png"))
        elapsed = time.time() - t_start
        st = engine.model_status
        rate = (st["steps"] - steps0) / (time.time() - t_steps0) if steps0 is not None else 0.0

        with open(os.path.join(args.out, "drive.csv"), "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        if navigator.route_input is not None and len(path) > 1:
            save_plot(os.path.join(args.out, "route.png"), navigator.route_input.route, path)

        if args.goal is not None:
            report.check(navigator.arrived and not st["engaged"] and "goal reached" in st["status"],
                         "TCP reached the chosen goal and handed back control",
                         f"{st['status']} after {time.time() - t_start:.0f} s, {navigator.last_event}")
        else:
            report.check(st["engaged"], "TCP stayed engaged (no model error, no takeover)", st["status"])
        report.check(rate >= 15.0, "TCP ran at close to its 20 Hz rate",
                     f"{rate:.1f} steps/s, {st['step_ms']:.0f} ms per step")
        report.check(travelled >= args.min_distance, "the car drove along the route",
                     f"{travelled:.0f} m in {elapsed:.0f} s, mean {travelled / elapsed:.1f} m/s (profile {args.tcp_profile})")
        if dist_route:
            mean_d = sum(dist_route) / len(dist_route)
            # Integration check, not a driving-quality score: TCP weaves a little and may
            # drift about one lane after a turn, so "on the route" means within ~a lane.
            report.check(mean_d < 3.0 and max(dist_route) < 6.0, "the car stayed on the planned route (within ~a lane)",
                         f"mean {mean_d:.2f} m, max {max(dist_route):.2f} m from the route centre line")
        report.check(events.counts["COLLISION"] == 0, "no collision reported on CAN",
                     f"{events.counts['COLLISION']} collision frames, {events.counts['LANE_INVASION']} lane-invasion frames")
        # Stops: standing still (< 0.1 m/s) with TCP braking, grouped by what is in front
        stopped = [r for r in rows if r["engaged"] and r["speed"] < 0.1 and r["brake"] != "" and r["brake"] > 0.5]
        reasons = defaultdict(float)
        for r in stopped:
            reasons[stop_reason(r)] += 0.5
        branch = defaultdict(float)
        for r in stopped:
            branch["ctrl" if r["brake_ctrl"] > 0 and r["brake_traj"] <= 0 else
                   "traj" if r["brake_traj"] > 0 and r["brake_ctrl"] <= 0 else "both"] += 0.5
        print(f"[check] standing still and braking: {len(stopped) * 0.5:.0f} s — by reason "
              f"{dict(reasons)}, by TCP branch asking for the brake {dict(branch)}")
        report.data = {"stopped_braking_s": len(stopped) * 0.5, "stop_reasons_s": dict(reasons),
                       "stop_branch_s": dict(branch), "elapsed_s": round(elapsed, 1),
                       "mean_speed": round(travelled / elapsed, 2), "goal_reached": navigator.arrived,"travelled_m": round(travelled, 1), "steps_per_s": round(rate, 1),
                       "collisions": events.counts["COLLISION"], "lane_invasions": events.counts["LANE_INVASION"],
                       "routes_planned": navigator.routes_planned, "navigation": navigator.last_event}
    finally:
        for part in reversed(parts):
            try:
                part.stop()
            except Exception:
                pass
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
