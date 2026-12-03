"""
route_planner.py — PLAN a route on the map (and nothing else)
============================================================

    plan(start_xy) ──► Route: sparse waypoints (x, y, command) to a random goal

Uses CARLA's ``GlobalRoutePlanner`` (PythonAPI ``agents`` package, MIT) on the
map from ``map_source``, then keeps the points a driving model needs, the same
way the CARLA leaderboard prepares routes for agents (``downsample_route``
with 50 m): the start, every change of road option (entering/leaving
junctions, lane changes), a point at least every ``sample_distance`` metres,
and the goal.

Commands are CARLA ``RoadOption`` values: 1 LEFT, 2 RIGHT, 3 STRAIGHT,
4 LANEFOLLOW, 5 CHANGELANELEFT, 6 CHANGELANERIGHT.
"""
from __future__ import annotations

import math
import os
import random
import sys
from dataclasses import dataclass, field

LANE_CHANGES = (5, 6)


def _import_global_route_planner():
    """The ``agents`` package ships with CARLA under PythonAPI/carla."""
    try:
        from agents.navigation.global_route_planner import GlobalRoutePlanner
    except ImportError:
        repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        carla_dir = os.environ.get("CARLA_FOLDER_NAME", "carla-0-9-15")
        sys.path.append(os.path.join(repo, carla_dir, "PythonAPI", "carla"))
        from agents.navigation.global_route_planner import GlobalRoutePlanner
    return GlobalRoutePlanner


@dataclass(frozen=True)
class Route:
    points: list            # [(x, y, command)] in world coordinates, start first
    goal: tuple             # (x, y)
    length: float           # metres along the dense route
    dense: list = field(default_factory=list, repr=False)   # [(x, y, command)] every ~resolution m

    def __len__(self):
        return len(self.points)


def downsample(dense: list, sample_distance: float = 50.0) -> list:
    """
    Keep the route points a model needs from a dense [(x, y, command)] list
    (same rules as the CARLA leaderboard's downsample_route).
    """
    keep, prev, dist = [], None, 0.0
    for i, (x, y, cmd) in enumerate(dense):
        if prev is None or cmd in LANE_CHANGES or (cmd != prev and prev not in LANE_CHANGES) \
                or dist > sample_distance or i == len(dense) - 1:
            keep.append((x, y, cmd))
            dist = 0.0
        else:
            px, py, _ = dense[i - 1]
            dist += math.hypot(x - px, y - py)
        prev = cmd
    return keep


class RoutePlanner:
    def __init__(self, carla_map, resolution: float = 1.0, min_goal_distance: float = 100.0,
                 sample_distance: float = 50.0, seed: int | None = None):
        self.map = carla_map
        self.min_goal_distance = min_goal_distance
        self.sample_distance = sample_distance
        self._grp = _import_global_route_planner()(carla_map, resolution)
        self._rng = random.Random(seed)

    def trace(self, start_xy, goal_xy) -> list:
        """Dense route [(x, y, command)] from start to goal, every ~resolution metres."""
        import carla
        start = carla.Location(x=start_xy[0], y=start_xy[1], z=0.0)
        goal = carla.Location(x=goal_xy[0], y=goal_xy[1], z=0.0)
        return [(wp.transform.location.x, wp.transform.location.y, int(option.value))
                for wp, option in self._grp.trace_route(start, goal)]

    def plan(self, start_xy, goal_xy=None, attempts: int = 20) -> Route | None:
        """Route from ``start_xy`` to ``goal_xy`` or to a random spawn point far enough away."""
        candidates = [goal_xy] if goal_xy is not None else [
            (sp.location.x, sp.location.y) for sp in self.map.get_spawn_points()
            if math.hypot(sp.location.x - start_xy[0], sp.location.y - start_xy[1]) >= self.min_goal_distance
        ]
        self._rng.shuffle(candidates)
        for goal in candidates[:attempts]:
            dense = self.trace(start_xy, goal)
            if len(dense) < 2:
                continue
            length = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(dense, dense[1:]))
            if goal_xy is None and length < self.min_goal_distance:
                continue
            return Route(points=downsample(dense, self.sample_distance), goal=dense[-1][:2],
                         length=length, dense=dense)
        return None
