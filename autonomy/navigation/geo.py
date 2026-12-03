"""
geo.py — GNSS (lat/lon) <-> CARLA map coordinates
================================================

CARLA's GNSS sensor converts map coordinates to lat/lon with a Mercator
projection around the map's geo-reference (``lat_ref``, ``lon_ref`` from the
OpenDRIVE ``<geoReference>``). ``gps_to_world`` is its exact inverse, so the
decision engine can locate the car on the map from the GNSS message on CAN.

CARLA axes: x east, y south (left-handed), metres.
"""
from __future__ import annotations

import math

EARTH_RADIUS_EQUA = 6378137.0


def gps_to_world(lat: float, lon: float, lat_ref: float, lon_ref: float) -> tuple[float, float]:
    scale = math.cos(math.radians(lat_ref))
    mx = scale * math.radians(lon) * EARTH_RADIUS_EQUA
    my = scale * EARTH_RADIUS_EQUA * math.log(math.tan(math.radians(90.0 + lat) / 2.0))
    x = mx - scale * math.radians(lon_ref) * EARTH_RADIUS_EQUA
    y = scale * EARTH_RADIUS_EQUA * math.log(math.tan(math.radians(90.0 + lat_ref) / 2.0)) - my
    return x, y


def world_to_gps(x: float, y: float, lat_ref: float, lon_ref: float) -> tuple[float, float]:
    """Inverse of gps_to_world (what CARLA's GNSS sensor computes)."""
    scale = math.cos(math.radians(lat_ref))
    mx = scale * math.radians(lon_ref) * EARTH_RADIUS_EQUA + x
    my = scale * EARTH_RADIUS_EQUA * math.log(math.tan(math.radians(90.0 + lat_ref) / 2.0)) - y
    lon = math.degrees(mx / (EARTH_RADIUS_EQUA * scale))
    lat = 2.0 * math.degrees(math.atan(math.exp(my / (EARTH_RADIUS_EQUA * scale)))) - 90.0
    return lat, lon


def to_ego_frame(dx: float, dy: float, compass_deg: float) -> tuple[float, float]:
    """
    Rotate a world offset (dx, dy) into the ego frame given the compass
    heading (deg, 0 = north = -y, clockwise). Returns (forward, right) in
    metres; this is the target-point convention of TCP and the Bench2Drive agents.
    """
    theta = math.radians(compass_deg) - math.pi / 2
    return (math.cos(theta) * dx + math.sin(theta) * dy,
            -math.sin(theta) * dx + math.cos(theta) * dy)
