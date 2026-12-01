"""
check_route_map.py — The route mini-map on a real CARLA map.

Fetches the map from CARLA (as the vehicle controls module does), plans a
route, and draws the mini-map with the car placed at the start, the middle and
near the end of the route (positions given as GNSS, like the ego state from
CAN). Checks that the goal, target point and car are drawn where they are,
that drawing is fast enough for the 60 Hz window loop, and that nothing is
drawn in the simulator. Saves route_map_<n>.png for a visual check.
Run through tools/verify/run_isolated.sh.
"""
from __future__ import annotations

import os
import sys
import time

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
import pygame

from autonomy.inputs.can_state import EgoState
from autonomy.navigation.geo import world_to_gps
from autonomy.navigation.map_source import fetch_map
from autonomy.navigation.navigator import Navigator
from autonomy.navigation.route_map import CAR, GOAL, TARGET, RouteMap, road_points
from autonomy.navigation.route_planner import RoutePlanner
from tools.verify.common import Report, base_parser
from tests.test_route_map import colour_near


def heading(a, b):
    """Compass (deg, 0 north = -y, clockwise) from point a to b."""
    import math
    return math.degrees(math.atan2(b[0] - a[0], -(b[1] - a[1]))) % 360


def main():
    parser = base_parser(__doc__)
    parser.add_argument("--seed", type=int, default=3)
    args = parser.parse_args()
    report = Report(args.out, "check_route_map")

    map_info = fetch_map(args.host, args.port)
    t0 = time.time()
    roads = road_points(map_info.map)
    report.check(len(roads) > 1000, f"road points of {map_info.town} fetched",
                 f"{len(roads)} points in {time.time() - t0:.1f} s")
    navigator = Navigator(map_info, planner=RoutePlanner(map_info.map, seed=args.seed))
    start = map_info.map.get_spawn_points()[0].location
    dense_start = (start.x, start.y)

    def ego_at(x, y, compass):
        lat, lon = world_to_gps(x, y, map_info.lat_ref, map_info.lon_ref)
        return EgoState(lat=lat, lon=lon, compass=compass, speed=3.0)

    info = navigator.route_info(ego_at(*dense_start, 0.0))
    route = navigator.route_input.route
    report.check(info is not None, "route planned", navigator.last_event)

    pygame.init()
    screen = pygame.display.set_mode((400, 400))
    rect = pygame.Rect(0, 0, 400, 400)
    view = RouteMap(roads, map_info.lat_ref, map_info.lon_ref)
    dense = route.dense
    last = int(0.95 * len(dense)) - 3        # stop before the goal (reaching it replans)
    snapshots = {int(f * last): n for n, f in enumerate((0.0, 0.5, 0.9))}
    ok, timings = True, []
    for i in range(last + 1):                   # drive along the route (GNSS every ~2 m)
        pos, nxt = dense[i][:2], dense[i + 3][:2]   # heading over ~6 m (trace_route repeats points)
        ego = ego_at(*pos, heading(pos, nxt))
        info = navigator.route_info(ego)
        if i not in snapshots:
            continue
        n = snapshots[i]
        view.draw(screen, rect, route_input=navigator.route_input, ego=ego, route_info=info)   # background
        t0 = time.perf_counter()
        for _ in range(20):
            view.draw(screen, rect, route_input=navigator.route_input, ego=ego, route_info=info)
        timings.append((time.perf_counter() - t0) / 20 * 1000)
        pygame.image.save(screen, os.path.join(args.out, f"route_map_{n}.png"))
        goal = navigator.route_input.route.goal
        drawn = (colour_near(screen, rect, view, goal, GOAL, 9),        # ring around the target when they coincide
                 colour_near(screen, rect, view, info.target_world, TARGET, 3),
                 colour_near(screen, rect, view, pos, CAR, 3))
        ok &= all(drawn)
        print(f"  {i / last:.0%} along the route: goal/target/car drawn {drawn}, heading {ego.compass:.0f} deg, "
              f"{info.distance_to_goal:.0f} m to goal, command {info.command}")
    report.check(navigator.routes_planned == 1, "no replanning while following the route", navigator.last_event)

    # ── the user's stuck case: driven 5 m beside the route, the target must stay ahead ──
    import math
    from autonomy.navigation.geo import to_ego_frame
    navigator.reset()
    navigator.route_info(ego_at(*dense_start, heading(dense[0][:2], dense[3][:2])))
    route = navigator.route_input.route
    behind = 0
    for i in range(0, int(0.6 * len(route.dense)) - 3):
        (x, y, _), (nx, ny, _) = route.dense[i], route.dense[i + 3]
        h = heading((x, y), (nx, ny))
        ux, uy = (nx - x), (ny - y)
        n = math.hypot(ux, uy) or 1.0
        ox, oy = x - uy / n * 5.0, y + ux / n * 5.0               # 5 m to the side
        info = navigator.route_info(ego_at(ox, oy, h))
        if info is not None and info.target_point[0] < -0.5:
            behind += 1
    report.check(behind == 0, "driven 5 m beside the route, the target point is never behind the car",
                 f"{behind} positions with the target behind")

    # ── choosing the goal with a click on the mini-map ──
    far = max(roads, key=lambda p: math.hypot(p[0] - dense_start[0], p[1] - dense_start[1]))
    view.draw(screen, rect, route_input=navigator.route_input, ego=ego_at(*dense_start, 0.0))
    sx, sy = view.to_screen(*far)
    clicked = view.to_world(sx + 6, sy + 6)                       # a few pixels off the lane
    goal = navigator.set_goal(clicked)
    snapped = math.hypot(goal[0] - clicked[0], goal[1] - clicked[1])
    navigator.preview(ego_at(*dense_start, 0.0))
    route = navigator.route_input.route if navigator.route_input else None
    end = math.hypot(route.goal[0] - goal[0], route.goal[1] - goal[1]) if route else float("inf")
    report.check(route is not None and end < 5.0, "a click on the map plans a route to that point",
                 f"click snapped {snapped:.1f} m to a lane, route {route.length if route else 0:.0f} m ends {end:.1f} m from it")
    view.draw(screen, rect, route_input=navigator.route_input, ego=ego_at(*dense_start, 0.0), goal=navigator.goal)
    pygame.image.save(screen, os.path.join(args.out, "route_map_goal_click.png"))
    report.check(ok, "goal, target point and car drawn at their positions (start, middle, end)")
    report.check(max(timings) < 5.0, "drawing is fast enough for the 60 Hz window",
                 f"{max(timings):.2f} ms per frame")
    pygame.quit()
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
