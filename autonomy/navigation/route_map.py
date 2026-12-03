"""
route_map.py — SHOW the route in the vehicle controls window (display only)
==========================================================================

    road points (map_source) + Navigator.route_input + ego (GNSS/compass) ──► pygame panel

A top-down mini-map, north up (CARLA x east → right, y south → down):

* grey   — roads of the map (lane centres)
* blue   — the planned route; dots are the points the model is given
* yellow — the current target point (what the model steers towards)
* red    — the goal
* green  — the car, from GNSS position and compass heading

Left-click on the panel chooses the goal (``to_world`` gives the map point),
right-click goes back to random goals; see ``Navigator.set_goal``.

It is drawn only in the vehicle controls window: nothing is written to the
simulator, so the cameras (and the model's input) never see it.
"""
from __future__ import annotations

import math

import pygame

from autonomy.navigation.geo import gps_to_world

BG = (15, 15, 15)
ROAD = (70, 70, 70)
ROUTE = (0, 140, 255)
POINT = (0, 200, 255)
TARGET = (255, 220, 0)
GOAL = (255, 50, 50)
CAR = (80, 255, 80)
TEXT = (200, 200, 200)


def road_points(carla_map, spacing: float = 2.0) -> list[tuple[float, float]]:
    """Lane-centre points of the whole map (computed once)."""
    return [(w.transform.location.x, w.transform.location.y) for w in carla_map.generate_waypoints(spacing)]


class RouteMap:
    def __init__(self, roads: list[tuple[float, float]], lat_ref: float, lon_ref: float,
                 margin: float = 20.0, idle_radius: float = 120.0):
        self.roads = roads
        self.lat_ref, self.lon_ref = lat_ref, lon_ref
        self.margin = margin
        self.idle_radius = idle_radius
        self._road_box = (min(p[0] for p in roads), min(p[1] for p in roads),
                          max(p[0] for p in roads), max(p[1] for p in roads)) if roads else None
        self._cache_key = None
        self._background = None
        self._view = None                       # (min_x, min_y, scale, offset_x, offset_y)

    # ── view ────────────────────────────────────────────────────────────────
    def _bounds(self, route, car):
        # The whole map, so any point can be clicked as the goal and the view
        # does not move (the background is drawn once per route).
        boxes = [self._road_box] if self._road_box else []
        if route is not None:
            pts = route.dense or route.points
            boxes.append((min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)))
        if boxes:
            m = self.margin
            return (min(b[0] for b in boxes) - m, min(b[1] for b in boxes) - m,
                    max(b[2] for b in boxes) + m, max(b[3] for b in boxes) + m)
        # No map (tests): a fixed window around the car, moved in steps
        step = self.idle_radius / 2
        cx, cy = (round(car[0] / step) * step, round(car[1] / step) * step) if car else (0.0, 0.0)
        r = self.idle_radius
        return cx - r, cy - r, cx + r, cy + r

    def to_screen(self, x, y):
        min_x, min_y, scale, ox, oy = self._view
        return int(ox + (x - min_x) * scale), int(oy + (y - min_y) * scale)

    def to_world(self, sx, sy) -> tuple[float, float] | None:
        """Map point under panel pixel (sx, sy) (None before the first draw)."""
        if self._view is None:
            return None
        min_x, min_y, scale, ox, oy = self._view
        return min_x + (sx - ox) / scale, min_y + (sy - oy) / scale

    def _render_background(self, size, bounds, route):
        w, h = size
        min_x, min_y, max_x, max_y = bounds
        scale = min(w / max(max_x - min_x, 1.0), h / max(max_y - min_y, 1.0))
        ox = (w - (max_x - min_x) * scale) / 2
        oy = (h - (max_y - min_y) * scale) / 2
        self._view = (min_x, min_y, scale, ox, oy)
        surf = pygame.Surface(size)
        surf.fill(BG)
        r = max(1, int(scale * 1.5))
        for x, y in self.roads:
            if min_x <= x <= max_x and min_y <= y <= max_y:
                pygame.draw.circle(surf, ROAD, self.to_screen(x, y), r)
        if route is not None:
            line = [self.to_screen(x, y) for x, y, _ in (route.dense or route.points)]
            if len(line) > 1:
                pygame.draw.lines(surf, ROUTE, False, line, max(2, int(scale * 1.2)))
        self._background = surf

    # ── draw ────────────────────────────────────────────────────────────────
    def draw(self, screen, rect: pygame.Rect, route_input=None, ego=None, route_info=None,
             goal=None, note=None):
        """Draw the panel into ``rect`` of ``screen`` (``goal``: chosen goal; ``note``: caption override)."""
        car = None
        if ego is not None and ego.lat is not None and ego.lon is not None:
            car = gps_to_world(ego.lat, ego.lon, self.lat_ref, self.lon_ref)
        route = route_input.route if route_input is not None else None
        bounds = self._bounds(route, car)
        key = (rect.size, id(route), bounds)
        if key != self._cache_key:
            self._render_background(rect.size, bounds, route)
            self._cache_key = key
        panel = self._background.copy()

        if route_input is not None:
            for x, y, _ in route_input.upcoming:
                pygame.draw.circle(panel, POINT, self.to_screen(x, y), 4)
            pygame.draw.circle(panel, GOAL, self.to_screen(*route.goal), 8)
        if goal is not None and (route is None or tuple(route.goal) != tuple(goal)):
            pygame.draw.circle(panel, GOAL, self.to_screen(*goal), 8, 2)
        if route_info is not None and route_info.target_world is not None:
            pygame.draw.circle(panel, TARGET, self.to_screen(*route_info.target_world), 6)
        if car is not None:
            self._draw_car(panel, car, ego.compass)

        font = pygame.font.SysFont(None, max(14, rect.height // 14))
        if note:
            caption = note
        elif route is None:
            caption = ("Goal set: Y to drive" if goal is not None else "Click: goal, Y: drive") \
                if car is not None else "Waiting for GNSS"
        else:
            to_goal = f", goal {route_info.distance_to_goal:.0f} m" if route_info and route_info.distance_to_goal is not None else ""
            caption = f"Route {route.length:.0f} m{to_goal}"
        panel.blit(font.render(caption, True, TEXT), (6, 4))
        screen.blit(panel, rect.topleft)
        pygame.draw.rect(screen, ROAD, rect, 1)

    def _draw_car(self, surf, car, compass):
        cx, cy = self.to_screen(*car)
        if compass is None:
            pygame.draw.circle(surf, CAR, (cx, cy), 6)
            return
        theta = math.radians(compass) - math.pi / 2          # 0 = north (-y), clockwise
        fx, fy = math.cos(theta), math.sin(theta)            # forward in screen axes (y down)
        size = 10
        tip = (cx + fx * size, cy + fy * size)
        left = (cx - fx * size * 0.6 + fy * size * 0.6, cy - fy * size * 0.6 - fx * size * 0.6)
        right = (cx - fx * size * 0.6 - fy * size * 0.6, cy - fy * size * 0.6 + fx * size * 0.6)
        pygame.draw.polygon(surf, CAR, [tip, left, right])
