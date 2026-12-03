"""
map_source.py — FETCH the road map from CARLA (and nothing else)
===============================================================

The decision engine gets everything about the vehicle from the in-vehicle
networks (cameras over AVTP, ego state over CAN). The road map is the one
thing it fetches from the simulator, like the HD map of a navigation unit:

    CARLA server ──(read-only client)──► MapInfo(map, town, lat_ref, lon_ref)

Nothing is changed in the simulation: no ticks, no actors, no settings.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import carla

# CARLA's default geo-reference when the OpenDRIVE file has none
DEFAULT_LAT_REF, DEFAULT_LON_REF = 42.0, 2.0


@dataclass(frozen=True)
class MapInfo:
    map: carla.Map
    town: str
    lat_ref: float
    lon_ref: float


def parse_georeference(xodr: str) -> tuple[float, float]:
    """lat_0 / lon_0 of the OpenDRIVE <geoReference> (CARLA's defaults when absent)."""
    match = re.search(r"<geoReference>(.*?)</geoReference>", xodr, re.DOTALL)
    if match:
        lat = re.search(r"\+lat_0=([-\d.eE+]+)", match.group(1))
        lon = re.search(r"\+lon_0=([-\d.eE+]+)", match.group(1))
        if lat and lon:
            return float(lat.group(1)), float(lon.group(1))
    return DEFAULT_LAT_REF, DEFAULT_LON_REF


def fetch_map(host: str = "127.0.0.1", port: int = 2000, timeout: float = 20.0) -> MapInfo:
    """Connect to CARLA and download the current map and its geo-reference."""
    client = carla.Client(host, port)
    client.set_timeout(timeout)
    carla_map = client.get_world().get_map()
    lat_ref, lon_ref = parse_georeference(carla_map.to_opendrive())
    return MapInfo(map=carla_map, town=carla_map.name.split("/")[-1], lat_ref=lat_ref, lon_ref=lon_ref)
