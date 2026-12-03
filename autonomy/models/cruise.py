"""
cruise.py — Minimal reference model: hold a target speed, drive straight.

It only needs the vehicle speed from CAN (no camera, no route), so it shows
the whole model → decision engine → CAN → CARLA path working, and is the
template for real models.

A PI speed controller (the integral term removes the steady-state error that
drag causes with a pure proportional controller).

Config (``--model-config``): ``{"target_speed": 6.0, "gain": 0.5, "ki": 0.05}`` (m/s).
"""
from __future__ import annotations

from autonomy.interfaces import DriveCommand, DrivingModel, ModelSpec, Observation
from autonomy.registry import register


class CruiseModel(DrivingModel):
    name = "cruise"
    spec = ModelSpec(cameras=(), rate_hz=20.0, needs_ego=True, needs_route=False)

    def __init__(self, target_speed: float = 6.0, gain: float = 0.5, ki: float = 0.05):
        self.target_speed = float(target_speed)
        self.gain = float(gain)
        self.ki = float(ki)
        self._integral = 0.0
        self._last_t = None

    def reset(self) -> None:
        self._integral, self._last_t = 0.0, None

    def step(self, obs: Observation) -> DriveCommand | None:
        if obs.ego.speed is None:
            return None
        error = self.target_speed - obs.ego.speed
        dt = 0.0 if self._last_t is None else min(obs.timestamp - self._last_t, 0.5)
        self._last_t = obs.timestamp
        # Anti-windup: integrate only within a band around the target, keep it bounded.
        if abs(error) < 1.0:
            self._integral = min(max(self._integral + error * dt, -5.0), 5.0)
        u = self.gain * error + self.ki * self._integral
        if u >= 0:
            return DriveCommand(throttle=u, steer=0.0, brake=0.0).clipped()
        return DriveCommand(throttle=0.0, steer=0.0, brake=min(1.0, -u * 0.5)).clipped()


@register("cruise")
def _factory(config: dict) -> CruiseModel:
    return CruiseModel(**config)
