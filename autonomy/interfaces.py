"""
interfaces.py — The contract between the decision engine and driving models
============================================================================

Every driving model takes the same input and produces the same output, so
models can be swapped by name (``--model``):

    Observation ──► DrivingModel.step() ──► DriveCommand (throttle, steer, brake)

* ``Observation.cameras``  latest decoded frame of each camera the model asks
  for (from AVTP, ``autonomy.inputs.video``)
* ``Observation.ego``      vehicle state read from CAN (``autonomy.inputs.can_state``)
* ``Observation.route``    where to go (``autonomy.navigation``), when the model
  needs a route

A model declares what it needs in its ``ModelSpec``; the decision engine checks
that the camera rig provides those cameras and only calls ``step`` when every
required input is available.
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from autonomy.inputs.can_state import EgoState
from autonomy.inputs.video import Frame


@dataclass(frozen=True)
class RouteInfo:
    """Navigation input for the model (filled in by autonomy.navigation)."""
    target_point: tuple[float, float]      # next route point in the ego frame (m): x forward, y right
    command: int                           # RoadOption value: 1 left, 2 right, 3 straight, 4 lane follow, 5/6 lane change
    target_world: tuple[float, float] | None = None   # same point in world coordinates (m)
    distance_to_goal: float | None = None
    arrived: bool = False                  # goal reached: the engine disengages the model


@dataclass(frozen=True)
class Observation:
    cameras: dict[str, Frame]
    ego: EgoState
    route: RouteInfo | None = None
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True)
class DriveCommand:
    throttle: float = 0.0   # 0..1
    steer: float = 0.0      # -1 (left) .. 1 (right)
    brake: float = 0.0      # 0..1

    def clipped(self) -> "DriveCommand":
        clip = lambda v, lo, hi: min(max(float(v), lo), hi)
        return DriveCommand(clip(self.throttle, 0.0, 1.0), clip(self.steer, -1.0, 1.0), clip(self.brake, 0.0, 1.0))


@dataclass(frozen=True)
class ModelSpec:
    cameras: tuple[str, ...] = ()     # camera names (from the camera rig) the model needs
    rate_hz: float = 20.0             # how often step() is called while the model drives
    needs_ego: bool = True            # needs GNSS / compass / speed from CAN
    needs_route: bool = False         # needs Observation.route
    command_timeout: float = 0.2      # s; older commands are not used (the driver's control is sent)


class DrivingModel(ABC):
    """Base class of all driving models."""

    name: str = "model"
    spec: ModelSpec = ModelSpec()

    def reset(self) -> None:
        """Called every time the model is engaged (e.g. clear temporal state)."""

    @abstractmethod
    def step(self, obs: Observation) -> DriveCommand | None:
        """Return the next command, or None if no decision can be made."""

    def close(self) -> None:
        """Release resources (GPU memory, files) when the engine stops."""
