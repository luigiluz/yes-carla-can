"""
check_navigation.py — Step B3: map fetch, route planning and route input on a real map.

Runs the REAL CARLA_client_module.py headless (--sync, vcan0). Then, like the
vehicle controls module:

  * map_source.fetch_map() downloads the map and its geo-reference
  * the car's position comes only from GNSS on CAN (CanStateListener + geo)
  * route_planner plans a route (>= 100 m) to a random goal from there
  * route_input turns route + ego state into the model's RouteInfo

The hero is then moved along the planned route (teleported every few metres,
the client keeps ticking and sending GNSS/compass on CAN). Checks:

  * GNSS from CAN converted to map coordinates matches the car's position
  * the route is valid: starts at the car, >= 100 m, points connected
  * along the route the target point is ahead of the car, every command of
    the route is announced in order, and the distance to the goal shrinks

Saves route.png (route, goal and the path driven). Run through run_isolated.sh.
"""
from __future__ import annotations

import math
import os
import signal
import subprocess
import sys
import time

import carla

from autonomy.inputs.can_state import CanStateListener
from autonomy.navigation.geo import gps_to_world
from autonomy.navigation.map_source import fetch_map
from autonomy.navigation.route_input import RouteInput
from autonomy.navigation.route_planner import RoutePlanner
from tools.verify.check_can_state import find_hero
from tools.verify.common import Report, base_parser, connect

DBC = "data/carla.dbc"


def wait_for_fresh_ego(listener, after, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        ego = listener.snapshot()
        if ego.complete and min(ego.updated.get(m, 0) for m in ("GNSS", "IMU_COMPASS")) > after:
            return ego
        time.sleep(0.02)
    return listener.snapshot()


def save_plot(path, route, driven):
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return
    xs = [p[0] for p in route.dense] + [p[0] for p in driven]
    ys = [p[1] for p in route.dense] + [p[1] for p in driven]
    lo_x, lo_y, span = min(xs), min(ys), max(max(xs) - min(xs), max(ys) - min(ys), 1.0)
    size, pad = 600, 20
    to_px = lambda x, y: (pad + (x - lo_x) / span * (size - 2 * pad), pad + (y - lo_y) / span * (size - 2 * pad))
    img = Image.new("RGB", (size, size), "white")
    d = ImageDraw.Draw(img)
    d.line([to_px(x, y) for x, y, _ in route.dense], fill=(180, 180, 180), width=5)
    d.line([to_px(x, y) for x, y in driven], fill=(30, 120, 220), width=2)
    colors = {1: "orange", 2: "purple", 3: "green", 4: "black", 5: "cyan", 6: "cyan"}
    for x, y, c in route.points:
        px, py = to_px(x, y)
        d.ellipse((px - 4, py - 4, px + 4, py + 4), fill=colors.get(c, "black"))
    gx, gy = to_px(*route.goal)
    d.rectangle((gx - 6, gy - 6, gx + 6, gy + 6), outline="red", width=3)
    img.save(path)


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--vcan", default="vcan0")
    parser.add_argument("--step", type=float, default=3.0, help="metres between teleports")
    parser.add_argument("--max-length", type=float, default=400.0, help="metres of route to drive")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    report = Report(args.out, "check_navigation")

    proc = subprocess.Popen(
        [sys.executable, "CARLA_client_module.py", "--sync", "--vcan", args.vcan,
         "--filter", "vehicle.lincoln.mkz_2020", "--host", args.host, "--port", str(args.port)],
        stdout=open(os.path.join(args.out, "client_module.log"), "w"), stderr=subprocess.STDOUT,
    )
    listener = None
    try:
        world = connect(args.host, args.port).get_world()
        hero = find_hero(world)
        report.check(hero is not None, "client module spawned the hero vehicle")
        if hero is None:
            return report.finish()
        listener = CanStateListener(DBC, channel=args.vcan).start()

        # 1. FETCH
        t0 = time.time()
        map_info = fetch_map(args.host, args.port)
        report.check(map_info.map is not None, "map fetched from CARLA",
                     f"{map_info.town}, geo-reference ({map_info.lat_ref}, {map_info.lon_ref}), {time.time() - t0:.1f} s")

        # Position from GNSS on CAN only
        ego = wait_for_fresh_ego(listener, time.time())
        pos = gps_to_world(ego.lat, ego.lon, map_info.lat_ref, map_info.lon_ref)
        true = hero.get_location()
        err = math.hypot(pos[0] - true.x, pos[1] - true.y)
        report.check(err < 2.0, "GNSS from CAN → map position matches the car",
                     f"error {err:.2f} m (GNSS sensor sits ~1 m ahead of the car origin)")

        # 2. PLAN
        planner = RoutePlanner(map_info.map, seed=args.seed)
        t0 = time.time()
        route = planner.plan(pos)
        report.check(route is not None, "route planned to a random goal",
                     f"{route.length:.0f} m, {len(route)} points, {time.time() - t0:.2f} s" if route else "none")
        if route is None:
            return report.finish()
        gaps = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(route.points, route.points[1:])]
        start_gap = math.hypot(route.points[0][0] - pos[0], route.points[0][1] - pos[1])
        report.check(route.length >= 100 and start_gap < 5.0 and max(gaps) <= 55.0,
                     "route starts at the car, >= 100 m, points connected",
                     f"start {start_gap:.1f} m from the car, largest gap {max(gaps):.1f} m")

        # 3. MODEL INPUT along the route
        ri = RouteInput(route, map_info.lat_ref, map_info.lon_ref)
        driven, infos, last_xy, walked = [], [], None, 0.0
        for x, y, _ in route.dense:
            if last_xy is not None:
                step = math.hypot(x - last_xy[0], y - last_xy[1])
                if walked and step < args.step:
                    continue
                walked += step
            if walked > args.max_length:
                break
            last_xy = (x, y)
            wp = map_info.map.get_waypoint(carla.Location(x=x, y=y))
            tf = wp.transform
            tf.location.z += 0.3
            hero.set_target_velocity(carla.Vector3D(0, 0, 0))
            hero.set_transform(tf)
            ego = wait_for_fresh_ego(listener, time.time() + 0.06)
            info = ri.update(ego)
            if info is not None:
                infos.append(info)
                driven.append(ri.position(ego))
        report.data["steps"] = len(infos)

        ahead = [i for i in infos if i.distance_to_goal > 10]
        ok_ahead = sum(1 for i in ahead if i.target_point[0] > -1.0)
        report.check(len(ahead) > 10 and ok_ahead >= 0.95 * len(ahead), "target point is ahead of the car",
                     f"{ok_ahead}/{len(ahead)} steps with target in front")
        expected = [c for _, _, c in route.points[1:]]
        seen = []
        for i in infos:
            if not seen or seen[-1] != i.command:
                seen.append(i.command)
        # commands of the walked part of the route must appear, in order
        it = iter(seen)
        walked_cmds = []
        for c in expected:
            if not walked_cmds or walked_cmds[-1] != c:
                walked_cmds.append(c)
        prefix = walked_cmds[: len(seen)]
        in_order = all(any(s == c for s in it) for c in prefix)
        report.check(in_order and len(seen) >= 1, "route commands announced in order",
                     f"seen {seen}, route {walked_cmds}")
        d0, d1 = infos[0].distance_to_goal, infos[-1].distance_to_goal
        whole_route = walked >= route.length - 2 * args.step
        report.check(d1 < 10.0 if whole_route else d1 < d0,
                     "the route leads to the goal" if whole_route else "closer to the goal after driving",
                     f"straight-line distance {d0:.0f} m → {d1:.0f} m after {walked:.0f} m of route")
        save_plot(os.path.join(args.out, "route.png"), route, driven)
        report.data.update(route_length=round(route.length), points=len(route), commands_seen=seen)
    finally:
        if listener:
            listener.stop()
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
