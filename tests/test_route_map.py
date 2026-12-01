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


def test_to_world_inverts_to_screen(screen):
    route = l_shaped_route()
    view = rm.RouteMap([(float(x), 0.0) for x in range(0, 110, 2)], LAT0, LON0)
    ri = RouteInput(route, LAT0, LON0)
    view.draw(screen, pygame.Rect(0, 0, 300, 300), route_input=ri, ego=ego_at(0.0, 0.0, 90.0))
    for p in [(0.0, 0.0), (110.0, 109.0), (55.0, 30.0)]:
        back = view.to_world(*view.to_screen(*p))
        assert back == pytest.approx(p, abs=1.0)                 # within a pixel


def test_mouse_click_reaches_the_click_handler(screen):
    from types import SimpleNamespace
    import vehicle_controls_module as vcm
    clicks = []
    can_net = SimpleNamespace(cycle_times={})
    from tests.test_model_arbitration import Control
    controller = vcm.KeyboardSenderControl(can_net, on_click=lambda pos, button: clicks.append((pos, button)))
    controller._control = Control()                              # carla is mocked in the tests
    pygame.event.clear()
    pygame.event.post(pygame.event.Event(pygame.MOUSEBUTTONUP, pos=(250, 120), button=1))
    controller.parse_events(pygame.time.Clock(), can_net)
    assert clicks == [((250, 120), 1)]


def test_chosen_goal_drawn_before_a_route_exists(screen):
    view = rm.RouteMap([(0.0, 0.0), (200.0, 200.0)], LAT0, LON0)
    rect = pygame.Rect(0, 0, 300, 300)
    view.draw(screen, rect, ego=ego_at(10.0, 10.0, 0.0), goal=(150.0, 150.0))
    sx, sy = view.to_screen(150.0, 150.0)
    ring = [tuple(screen.get_at((sx + dx, sy)))[:3] for dx in range(-9, 10)]
    assert rm.GOAL in ring
