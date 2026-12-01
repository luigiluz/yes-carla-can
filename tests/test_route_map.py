"""Route mini-map: draws route, target, goal and car at the right places (headless pygame)."""
import os

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")

import pygame
import pytest

from autonomy.navigation import route_map as rm
from autonomy.navigation.route_input import RouteInput
from tests.test_navigation import LAT0, LON0, ego_at, l_shaped_route


@pytest.fixture(scope="module")
def screen():
    pygame.init()
    yield pygame.display.set_mode((500, 300))
    pygame.quit()


def colour_near(screen, rect, view, xy, colour, radius=2):
    """True if ``colour`` is drawn within ``radius`` px of world point ``xy``."""
    sx, sy = view.to_screen(*xy)
    for dx in range(-radius, radius + 1):
        for dy in range(-radius, radius + 1):
            if tuple(screen.get_at((rect.left + sx + dx, rect.top + sy + dy)))[:3] == colour:
                return True
    return False


def test_route_target_goal_and_car(screen):
    route = l_shaped_route()
    roads = [(float(x), 0.0) for x in range(0, 110, 2)]
    view = rm.RouteMap(roads, LAT0, LON0)
    ri = RouteInput(route, LAT0, LON0)
    ego = ego_at(20.0, 0.0, 90.0)                      # heading east along the first road
    info = ri.update(ego)
    rect = pygame.Rect(200, 0, 300, 300)
    view.draw(screen, rect, route_input=ri, ego=ego, route_info=info)

    assert colour_near(screen, rect, view, route.goal, rm.GOAL)
    assert colour_near(screen, rect, view, info.target_world, rm.TARGET)
    assert colour_near(screen, rect, view, (20.0, 0.0), rm.CAR)
    # the car's nose points east: green ahead of the car, not behind it
    assert colour_near(screen, rect, view, (20.0 + 8 / view._view[2], 0.0), rm.CAR, radius=1)
    assert not colour_near(screen, rect, view, (20.0 - 12 / view._view[2], 0.0), rm.CAR, radius=1)
    # north up: the southbound leg (larger y) is drawn below the start
    assert view.to_screen(110.0, 100.0)[1] > view.to_screen(0.0, 0.0)[1]
    # the panel stays inside its rect; the left part of the window is untouched
    assert tuple(screen.get_at((10, 150)))[:3] == (0, 0, 0)


def test_no_route_yet_shows_car(screen):
    view = rm.RouteMap([], LAT0, LON0)
    rect = pygame.Rect(0, 0, 300, 300)
    view.draw(screen, rect, ego=ego_at(5.0, 5.0, 0.0))
    assert colour_near(screen, rect, view, (5.0, 5.0), rm.CAR)
    view.draw(screen, rect, ego=None)                    # no GNSS yet: no crash
