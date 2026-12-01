"""
navigator.py — Glue between map, planner and route input for the decision engine
================================================================================

    MapInfo (map_source) ──► RoutePlanner (route_planner) ──► RouteInput (route_input)
                                         ▲ replan                    │
                                         └──── Navigator.route_info(ego) ──► RouteInfo

``Navigator.route_info`` is the ``route_source`` of the DecisionEngine. It
plans a route from the car's GNSS position to a random goal, and plans a new
one when the goal is reached or the car is far from the route.
"""
from __future__ import annotations

import threading

from autonomy.inputs.can_state import EgoState
from autonomy.interfaces import RouteInfo
from autonomy.navigation.geo import gps_to_world
from autonomy.navigation.map_source import MapInfo
from autonomy.navigation.route_input import RouteInput
from autonomy.navigation.route_planner import RoutePlanner


class Navigator:
    def __init__(self, map_info: MapInfo, planner: RoutePlanner | None = None,
                 goal_reached: float = 5.0, off_route: float = 15.0):
        self.map_info = map_info
        self.planner = planner or RoutePlanner(map_info.map)
        self.goal_reached = goal_reached
        self.off_route = off_route
        self.route_input: RouteInput | None = None
        self.routes_planned = 0
        self.last_event = "no route yet"
        self._lock = threading.Lock()

    def _plan(self, pos, reason):
        route = self.planner.plan(pos)
        if route is None:
            self.last_event = f"no route found from ({pos[0]:.0f}, {pos[1]:.0f})"
            self.route_input = None
            return
        self.route_input = RouteInput(route, self.map_info.lat_ref, self.map_info.lon_ref)
        self.routes_planned += 1
        self.last_event = f"{reason}: {route.length:.0f} m route, {len(route)} points"
        print(f"[Navigation] {self.last_event}")

    def route_info(self, ego: EgoState) -> RouteInfo | None:
        if ego.lat is None or ego.compass is None:
            return None
        with self._lock:
            pos = gps_to_world(ego.lat, ego.lon, self.map_info.lat_ref, self.map_info.lon_ref)
            if self.route_input is not None:
                info = self.route_input.update(ego)
                if info.distance_to_goal < self.goal_reached:
                    self._plan(pos, "goal reached, new route")
                elif self.route_input.distance_to_route(pos) > self.off_route:
                    self._plan(pos, "off route, replanned")
                else:
                    return info
            else:
                self._plan(pos, "new route")
            return self.route_input.update(ego) if self.route_input is not None else None

    def reset(self):
        """Forget the route (a new one is planned on the next call)."""
        with self._lock:
            self.route_input = None
