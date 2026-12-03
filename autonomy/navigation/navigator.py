"""
navigator.py — Glue between map, planner and route input for the decision engine
================================================================================

    MapInfo (map_source) ──► RoutePlanner (route_planner) ──► RouteInput (route_input)
                                         ▲ replan                    │
                                         └──── Navigator.route_info(ego) ──► RouteInfo

``Navigator.route_info`` is the ``route_source`` of the DecisionEngine.

How the route is chosen:

* the goal is the one set with ``set_goal`` (a click on the route mini-map),
  or else a random one at least 100 m away;
* ``reset()`` (called on every engage) plans a new route from where the car
  is now, so a takeover never leaves the model on an old route;
* when the car is far from the route, a new route to the **same** goal is
  planned;
* at the goal, ``RouteInfo.arrived`` is returned (the engine disengages the
  model) and the goal is cleared.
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
        self.goal: tuple[float, float] | None = None     # chosen goal (None: random)
        self.arrived = False
        self.routes_planned = 0
        self.last_event = "no route yet"
        self._replan_pending = False
        self._previewed_goal = None
        self._lock = threading.RLock()

    # ── goal (main loop: mini-map clicks) ────────────────────────────────────
    def snap_to_lane(self, xy) -> tuple[float, float]:
        """Nearest point on a driving lane (as given when there is no map, e.g. in tests)."""
        if self.map_info.map is None:
            return float(xy[0]), float(xy[1])
        import carla
        wp = self.map_info.map.get_waypoint(carla.Location(x=float(xy[0]), y=float(xy[1])),
                                            project_to_road=True, lane_type=carla.LaneType.Driving)
        loc = wp.transform.location
        return loc.x, loc.y

    def set_goal(self, xy) -> tuple[float, float]:
        """Drive to ``xy`` (snapped to the nearest lane); a new route is planned on the next call."""
        with self._lock:
            self.goal = self.snap_to_lane(xy)
            self.arrived = False
            self._replan_pending = True
            self.last_event = f"goal set at ({self.goal[0]:.0f}, {self.goal[1]:.0f})"
        print(f"[Navigation] {self.last_event}")
        return self.goal

    def clear_goal(self):
        """Back to random goals (the current route is kept until the next replan)."""
        with self._lock:
            self.goal = None
            self.last_event = "goal cleared (random goals)"
        print(f"[Navigation] {self.last_event}")

    def reset(self):
        """Plan a new route from the car's position on the next call (on every engage)."""
        with self._lock:
            self.arrived = False
            self._replan_pending = True

    # ── route (model thread) ─────────────────────────────────────────────────
    def _plan(self, pos, reason, goal=None):
        route = self.planner.plan(pos, goal)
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
            if self._replan_pending or self.route_input is None:
                self._replan_pending = False
                self._plan(pos, "new route" if self.goal is None else "route to the chosen goal", self.goal)
            else:
                info = self.route_input.update(ego)
                if info.distance_to_goal < self.goal_reached:
                    self.arrived = True
                    self.goal = None
                    self.route_input = None
                    self.last_event = "goal reached"
                    print(f"[Navigation] {self.last_event}")
                    return RouteInfo(target_point=info.target_point, command=info.command,
                                     target_world=info.target_world,
                                     distance_to_goal=info.distance_to_goal, arrived=True)
                if self.route_input.distance_to_route(pos) > self.off_route:
                    self._plan(pos, "off route, replanned to the same goal", self.route_input.route.goal)
                else:
                    return info
            return self.route_input.update(ego) if self.route_input is not None else None

    def preview(self, ego: EgoState | None) -> None:
        """While the model is off: show the route to a newly chosen goal (planned once per goal)."""
        if ego is None or ego.lat is None:
            return
        with self._lock:
            if self.goal is None or not self._replan_pending or self._previewed_goal == self.goal:
                return
            self._previewed_goal = self.goal
            pos = gps_to_world(ego.lat, ego.lon, self.map_info.lat_ref, self.map_info.lon_ref)
            self._plan(pos, "route to the chosen goal (preview)", self.goal)
            # stays pending: Y plans again from wherever the car is then
