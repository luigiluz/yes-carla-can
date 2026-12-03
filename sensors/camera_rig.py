"""
camera_rig.py — Camera rig definitions shared by the AVTP sender and receiver
===========================================================================

A camera rig is a JSON file listing the cameras streamed over AVTP. Each camera
becomes one AVTP stream with its own stream ID:

    {
      "cameras": [
        {"name": "front", "stream_id": "0xAABBCCDDEEFF0011",
         "x": 0.80, "y": 0.0, "z": 1.60, "roll": 0, "pitch": 0, "yaw": 0,
         "width": 800, "height": 450, "fov": 70, "fps": 20}
      ]
    }

Instead of ``x``/``y``/``z`` a camera may use ``"mount": "hood"``, which places
it just in front of the hood based on the vehicle's bounding box (the original
single camera). Rotation fields default to 0.

The CARLA client uses the rig to spawn the cameras; the receiver uses it to map
each stream ID back to a camera name.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass

DEFAULT_RIG = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "data", "camera_rigs", "hood.json",
)

MOUNTS = ("hood",)
_REQUIRED = ("name", "stream_id", "width", "height", "fov", "fps")


@dataclass(frozen=True)
class CameraSpec:
    name: str
    stream_id: int
    width: int
    height: int
    fov: float
    fps: float
    mount: str | None = None      # "hood", or None when x/y/z are given
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    roll: float = 0.0
    pitch: float = 0.0
    yaw: float = 0.0

    @property
    def stream_id_hex(self) -> str:
        return f"0x{self.stream_id:016X}"


def _parse_camera(entry: dict, index: int) -> CameraSpec:
    where = f"camera #{index}"
    if not isinstance(entry, dict):
        raise ValueError(f"{where}: expected an object, got {type(entry).__name__}")
    missing = [k for k in _REQUIRED if k not in entry]
    if missing:
        raise ValueError(f"{where}: missing field(s) {missing}")
    where = f"camera '{entry['name']}'"

    stream_id = entry["stream_id"]
    try:
        stream_id = int(stream_id, 16) if isinstance(stream_id, str) else int(stream_id)
    except ValueError:
        raise ValueError(f"{where}: invalid stream_id {entry['stream_id']!r}") from None
    if not 0 <= stream_id < 2 ** 64:
        raise ValueError(f"{where}: stream_id must fit in 64 bits")

    mount = entry.get("mount")
    has_xyz = all(k in entry for k in ("x", "y", "z"))
    if mount is not None and mount not in MOUNTS:
        raise ValueError(f"{where}: unknown mount {mount!r} (known: {list(MOUNTS)})")
    if mount is None and not has_xyz:
        raise ValueError(f"{where}: give either x/y/z or \"mount\": \"hood\"")
    if mount is not None and any(k in entry for k in ("x", "y", "z")):
        raise ValueError(f"{where}: use either x/y/z or mount, not both")

    spec = CameraSpec(
        name=str(entry["name"]),
        stream_id=stream_id,
        width=int(entry["width"]),
        height=int(entry["height"]),
        fov=float(entry["fov"]),
        fps=float(entry["fps"]),
        mount=mount,
        x=float(entry.get("x", 0.0)),
        y=float(entry.get("y", 0.0)),
        z=float(entry.get("z", 0.0)),
        roll=float(entry.get("roll", 0.0)),
        pitch=float(entry.get("pitch", 0.0)),
        yaw=float(entry.get("yaw", 0.0)),
    )
    if spec.width <= 0 or spec.height <= 0 or spec.width % 2 or spec.height % 2:
        raise ValueError(f"{where}: width/height must be positive and even (H.264 yuv420p)")
    if spec.fps <= 0:
        raise ValueError(f"{where}: fps must be positive")
    if not 0 < spec.fov < 180:
        raise ValueError(f"{where}: fov must be between 0 and 180")
    return spec


def load_rig(path: str | None = None) -> list[CameraSpec]:
    """Load and validate a camera rig file; returns the cameras in file order."""
    path = path or DEFAULT_RIG
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    cameras = data.get("cameras") if isinstance(data, dict) else None
    if not cameras:
        raise ValueError(f"{path}: expected a non-empty \"cameras\" list")

    specs = [_parse_camera(entry, i) for i, entry in enumerate(cameras)]
    names = [s.name for s in specs]
    ids = [s.stream_id for s in specs]
    if len(set(names)) != len(names):
        raise ValueError(f"{path}: duplicate camera names {names}")
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path}: duplicate stream IDs")
    return specs
