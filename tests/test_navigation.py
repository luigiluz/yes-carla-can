"""Navigation: geo conversion, downsampling, route input and replanning (no CARLA needed)."""
import math
import os
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from autonomy.inputs.can_state import EgoState
from autonomy.navigation.geo import gps_to_world, to_ego_frame, world_to_gps
from autonomy.navigation.map_source import MapInfo, parse_georeference
from autonomy.navigation.navigator import Navigator
from autonomy.navigation.route_input import RouteInput
from autonomy.navigation.route_planner import Route, downsample

LAT0, LON0 = 42.0, 2.0
LANEFOLLOW, LEFT, RIGHT, STRAIGHT = 4, 1, 2, 3


def ego_at(x, y, compass):
    lat, lon = world_to_gps(x, y, LAT0, LON0)
    return EgoState(lat=lat, lon=lon, compass=compass, speed=5.0)


def l_shaped_route():
    """East along y=0 for 100 m, junction (RIGHT) at x=100..110, then south (+y) 100 m."""
    dense = [(float(x), 0.0, LANEFOLLOW) for x in range(0, 100)]
    dense += [(100.0 + i, float(i), RIGHT) for i in range(0, 10)]
    dense += [(110.0, 10.0 + y, LANEFOLLOW) for y in range(0, 100)]
    pts = downsample(dense, 50.0)
    return Route(points=pts, goal=pts[-1][:2], length=220.0)


# ── geo ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("x, y", [(0, 0), (120.5, -33.2), (-2500.0, 1800.0)])
def test_gps_world_round_trip(x, y):
    lat, lon = world_to_gps(x, y, LAT0, LON0)
    assert gps_to_world(lat, lon, LAT0, LON0) == pytest.approx((x, y), abs=1e-3)


def test_carla_axes():
    lat_n, _ = world_to_gps(0, -100, LAT0, LON0)       # CARLA -y is north
    _, lon_e = world_to_gps(100, 0, LAT0, LON0)        # CARLA +x is east
    assert lat_n > LAT0 and lon_e > LON0


@pytest.mark.parametrize("compass, dx, dy, expected", [
    (0.0, 0, -10, (10, 0)),      # facing north, point north -> ahead
    (0.0, 10, 0, (0, 10)),       # facing north, point east  -> right
    (90.0, 10, 0, (10, 0)),      # facing east,  point east  -> ahead
    (90.0, 0, 10, (0, 10)),      # facing east,  point south -> right
    (180.0, 0, 10, (10, 0)),     # facing south, point south -> ahead
])
def test_ego_frame_is_forward_right(compass, dx, dy, expected):
    assert to_ego_frame(dx, dy, compass) == pytest.approx(expected, abs=1e-9)


def test_parse_georeference():
    xodr = '<header><geoReference><![CDATA[+proj=tmerc +lat_0=49.0 +lon_0=8.25 +k=1]]></geoReference></header>'
    assert parse_georeference(xodr) == (49.0, 8.25)
    assert parse_georeference("<header/>") == (42.0, 2.0)


# ── downsampling ─────────────────────────────────────────────────────────────

def test_downsample_keeps_start_command_changes_distance_samples_and_goal():
    pts = l_shaped_route().points
    cmds = [c for _, _, c in pts]
    assert pts[0] == (0.0, 0.0, LANEFOLLOW) and pts[-1] == (110.0, 109.0, LANEFOLLOW)
    assert (100.0, 0.0, RIGHT) in pts                 # entering the junction
    assert (110.0, 10.0, LANEFOLLOW) in pts           # leaving it
    gaps = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])]
    assert max(gaps) <= 52.0
    assert cmds.count(RIGHT) == 1


# ── route input ──────────────────────────────────────────────────────────────

def test_route_input_follows_the_route_through_a_turn():
    ri = RouteInput(l_shaped_route(), LAT0, LON0)
    info = ri.update(ego_at(1.0, 0.0, 90.0))          # start, facing east
    assert info.target_point[0] > 0 and abs(info.target_point[1]) < 0.5      # ahead
    assert info.distance_to_goal == pytest.approx(math.hypot(109, 109), abs=0.5)

    commands = []
    for x in range(2, 100):                           # drive east to the junction
        commands.append(ri.update(ego_at(float(x), 0.0, 90.0)).command)
    assert RIGHT in commands                          # the turn is announced before the junction
    info = ri.update(ego_at(99.0, 0.0, 90.0))
    assert info.target_point[1] > 0                   # the next point is to the right

    for y in range(12, 105):                          # drive south after the turn
        info = ri.update(ego_at(110.0, float(y), 180.0))
    assert info.command == LANEFOLLOW and info.target_point[0] > 0


def test_route_input_needs_gnss_and_compass():
    ri = RouteInput(l_shaped_route(), LAT0, LON0)
    assert ri.update(EgoState(speed=1.0)) is None


def test_distance_to_route():
    ri = RouteInput(l_shaped_route(), LAT0, LON0)
    assert ri.distance_to_route((30.0, 0.0)) == pytest.approx(0.0, abs=1e-6)
    assert ri.distance_to_route((30.0, 12.0)) == pytest.approx(12.0, abs=1e-6)


TCP_CODE_DIR = os.environ.get("TCP_CODE_DIR", os.path.expanduser("~/workspace/Bench2DriveZoo"))


@pytest.mark.skipif(not os.path.isfile(os.path.join(TCP_CODE_DIR, "team_code", "planner.py")),
                    reason="Bench2DriveZoo (tcp/admlp) not available")
def test_same_targets_as_bench2drivezoo_route_planner():
    sys.path.insert(0, TCP_CODE_DIR)
    try:
        from team_code.planner import RoutePlanner as B2DRoutePlanner
    finally:
        sys.path.remove(TCP_CODE_DIR)
    route = l_shaped_route()
    theirs = B2DRoutePlanner(4.0, 50.0)
    theirs.set_route([(SimpleNamespace(location=SimpleNamespace(x=x, y=y)), SimpleNamespace(value=c))
                      for x, y, c in route.points], gps=False)
    ours = RouteInput(route, LAT0, LON0)
    path = [(float(x), 0.0, 90.0) for x in range(0, 100)] + [(110.0, float(y), 180.0) for y in range(10, 105)]
    for x, y, compass in path:
        ego = ego_at(x, y, compass)
        pos = ours.position(ego)
        their_point, their_cmd = theirs.run_step(np.array(pos))
        info = ours.update(ego)
        assert info.target_world == pytest.approx(tuple(their_point), abs=1e-6)
        assert info.command == their_cmd.value


# ── navigator (replanning) ───────────────────────────────────────────────────

class FakePlanner:
    def __init__(self):
        self.calls, self.goals = [], []

    def plan(self, start, goal=None):
        self.calls.append(start)
        self.goals.append(goal)
        return l_shaped_route()


def test_navigator_plans_and_replans():
    planner = FakePlanner()
    nav = Navigator(MapInfo(map=None, town="test", lat_ref=LAT0, lon_ref=LON0), planner=planner)
    assert nav.route_info(EgoState(speed=0.0)) is None           # no GNSS yet
    info = nav.route_info(ego_at(0.0, 0.0, 90.0))
    assert info is not None and len(planner.calls) == 1
    nav.route_info(ego_at(5.0, 0.0, 90.0))
    assert len(planner.calls) == 1                                # on route: no replanning
    nav.route_info(ego_at(5.0, 40.0, 90.0))                       # 40 m off the route
    assert len(planner.calls) == 2 and "off route" in nav.last_event
    assert planner.goals[-1] == l_shaped_route().goal             # replanned to the same goal
    info = nav.route_info(ego_at(110.0, 108.0, 180.0))            # at the goal
    assert info.arrived and nav.arrived and "goal reached" in nav.last_event
    assert len(planner.calls) == 2                                # stops there: no new route


def test_navigator_replans_on_reset_and_to_the_chosen_goal():
    planner = FakePlanner()
    nav = Navigator(MapInfo(map=None, town="test", lat_ref=LAT0, lon_ref=LON0), planner=planner)
    nav.route_info(ego_at(0.0, 0.0, 90.0))
    assert planner.goals == [None]                                # no goal chosen: random
    nav.reset()                                                   # Y pressed
    nav.route_info(ego_at(5.0, 0.0, 90.0))
    assert len(planner.calls) == 2 and planner.calls[-1] == pytest.approx((5.0, 0.0), abs=1e-3)
    nav.set_goal((110.0, 60.0))                                   # click on the map
    nav.preview(ego_at(5.0, 0.0, 90.0))
    nav.preview(ego_at(5.0, 0.0, 90.0))
    assert planner.goals[-1] == (110.0, 60.0) and len(planner.calls) == 3   # planned once
    nav.route_info(ego_at(6.0, 0.0, 90.0))                        # engaged: plans from here
    assert len(planner.calls) == 4 and planner.goals[-1] == (110.0, 60.0)
    nav.clear_goal()
    assert nav.goal is None


def test_route_input_drops_points_passed_beside_the_route():
    """Driven past a route point more than 4 m away (takeover, lane drift): the target stays ahead."""
    route = l_shaped_route()
    ri = RouteInput(route, LAT0, LON0)
    for x in range(0, 81, 2):                                     # 5 m beside the first road
        info = ri.update(ego_at(float(x), 5.0, 90.0))
        assert info.target_point[0] > -0.5, f"target behind the car at x={x}: {info.target_point}"
    assert info.target_world == (100.0, 0.0)                     # the junction entry, ahead


def test_route_input_drop_passed_never_skips_the_segment_the_car_is_on():
    ri = RouteInput(l_shaped_route(), LAT0, LON0)
    info = ri.update(ego_at(10.0, 0.0, 90.0))
    assert info.target_world == (52.0, 0.0)
