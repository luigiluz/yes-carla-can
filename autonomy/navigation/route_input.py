"""
route_input.py — Turn the route into the MODEL INPUT (and nothing else)
=======================================================================

    EgoState (GNSS + compass from CAN) + Route ──► RouteInfo(target_point, command)

Follows the route the way the Bench2Drive agents do (re-implemented here,
same rules as their ``RoutePlanner(4.0, 50.0)``):

* the car's position is the GNSS fix converted to map coordinates;
* route points are dropped once the car has come within ``min_distance``
  of a later point (looking at most ``max_distance`` metres ahead);
* in addition (not in the Bench2Drive agents), points the car has already
  driven past are dropped even when it passed them more than ``min_distance``
  away (driver takeover, lane drift): the remaining route then starts at the
  segment the car is on, so the target is never left behind the car;
* the target is the second remaining point, its command is the model's
  navigation command, and the point is given in the ego frame
  (forward, right) using the compass heading.
"""
from __future__ import annotations

import math
from collections import deque

from autonomy.inputs.can_state import EgoState
from autonomy.interfaces import RouteInfo
from autonomy.navigation.geo import gps_to_world, to_ego_frame
from autonomy.navigation.route_planner import Route


class RouteInput:
    def __init__(self, route: Route, lat_ref: float, lon_ref: float,
                 min_distance: float = 4.0, max_distance: float = 50.0):
        self.route = route
        self.lat_ref, self.lon_ref = lat_ref, lon_ref
        self.min_distance, self.max_distance = min_distance, max_distance
        self._points = deque(route.points)

    def position(self, ego: EgoState) -> tuple[float, float]:
        return gps_to_world(ego.lat, ego.lon, self.lat_ref, self.lon_ref)

    @staticmethod
    def _segment_distance(a, b, pos) -> float:
        """Distance from ``pos`` to the segment a-b (points as (x, y, ...))."""
        vx, vy = b[0] - a[0], b[1] - a[1]
        seg2 = vx * vx + vy * vy
        t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((pos[0] - a[0]) * vx + (pos[1] - a[1]) * vy) / seg2))
        return math.hypot(a[0] + t * vx - pos[0], a[1] + t * vy - pos[1])

    def _drop_passed(self, pos, segments: int = 3):
        """Drop the points before the nearest of the next ``segments`` segments."""
        pts = self._points
        best, best_i = math.inf, 0
        for i in range(min(segments, len(pts) - 1)):
            d = self._segment_distance(pts[i], pts[i + 1], pos)
            if d < best:
                best, best_i = d, i
        for _ in range(best_i):
            if len(pts) > 2:
                pts.popleft()

    def _advance(self, pos):
        pts = self._points
        if len(pts) < 2:
            return
        to_pop, farthest_in_range, travelled = 0, -math.inf, 0.0
        for i in range(1, len(pts)):
            if travelled > self.max_distance:
                break
            travelled += math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1])
            d = math.hypot(pts[i][0] - pos[0], pts[i][1] - pos[1])
            if farthest_in_range < d <= self.min_distance:
                farthest_in_range, to_pop = d, i
        for _ in range(to_pop):
            if len(pts) > 2:
                pts.popleft()
        self._drop_passed(pos)

    def update(self, ego: EgoState) -> RouteInfo | None:
        """RouteInfo for the current ego state (None without GNSS or compass)."""
        if ego.lat is None or ego.lon is None or ego.compass is None:
            return None
        pos = self.position(ego)
        self._advance(pos)
        x, y, command = self._points[1] if len(self._points) > 1 else self._points[0]
        forward, right = to_ego_frame(x - pos[0], y - pos[1], ego.compass)
        goal = self.route.goal
        return RouteInfo(target_point=(forward, right), command=int(command), target_world=(x, y),
                         distance_to_goal=math.hypot(goal[0] - pos[0], goal[1] - pos[1]))

    def distance_to_route(self, pos, segments: int = 10) -> float:
        """Distance (m) from ``pos`` to the next ``segments`` segments of the remaining route."""
        pts = list(self._points)[: segments + 1]
        if len(pts) == 1:
            return math.hypot(pts[0][0] - pos[0], pts[0][1] - pos[1])
        return min(self._segment_distance(a, b, pos) for a, b in zip(pts, pts[1:]))

    @property
    def upcoming(self) -> list:
        """Route points not yet passed, [(x, y, command)] (a copy; safe from other threads)."""
        return list(self._points)

    @property
    def remaining_points(self) -> int:
        return len(self._points)
