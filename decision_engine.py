"""
decision_engine.py — Camera → [Decision Engine] → Vehicle Controls
=================================================================

Sits between the vehicle's inputs and the CAN vehicle controls:

    CARLA cameras ──AVTP──► AvtpReceiver ──on_ts_data(camera, data)──► StreamDecoder per camera ─┐
    CARLA sensors ──CAN───► CanStateListener (ego_source) ─────────────────────────────────────────┤
                                                              Observation ──► DrivingModel.step() ─┤
    keyboard ──► KeyboardSenderControl ──apply(driver_control)──► final control ──► CAN bus ◄──────┘

Driving model (optional, ``--model``): runs in its own thread at the model's
rate while it is **engaged** (key Y in the vehicle controls window), building
an ``Observation`` from the latest decoded frames, the ego state from CAN and
the route.

Arbitration in ``apply(driver_control)``:

* model OFF (or no model)                → the driver's control, unchanged
* model ON and a fresh command (<200 ms) → throttle, steer and brake from the
  model, forward gear; lights, hand brake etc. stay with the driver
* model ON but no fresh command          → the driver's control (fallback)
* driver presses brake or hand brake     → the model is DISENGAGED (driver
  takeover) and the driver's control is used; press Y to engage again

Threading: ``on_ts_data`` runs in the AVTP receiver thread, decoding in one
thread per camera, the model in its own thread, and ``apply`` in the vehicle
controls (pygame) main loop; shared state is guarded by locks.
"""
from __future__ import annotations

import threading
import time
from typing import Callable

from autonomy.inputs.can_state import EgoState
from autonomy.inputs.video import Frame, StreamDecoder
from autonomy.interfaces import DriveCommand, DrivingModel, Observation

CONTROL_FIELDS = ("throttle", "steer", "brake", "hand_brake", "reverse", "manual_gear_shift", "gear")


class DecisionEngine:
    COMMAND_TIMEOUT = 0.2   # s; default for models whose spec has no command_timeout

    def __init__(self, cameras: list[str] | None = None, decode_video: bool = True,
                 model: DrivingModel | None = None,
                 ego_source: Callable[[], EgoState] | None = None,
                 route_source: Callable[[EgoState], object] | None = None,
                 on_engage: Callable[[], None] | None = None):
        """
        ``cameras``: names of the rig's cameras, in rig order (decoders for
        other streams are created when their data first arrives).
        ``decode_video``: set False to only count the incoming video data.
        ``model``: optional driving model; ``ego_source`` returns the latest
        EgoState (e.g. ``CanStateListener.snapshot``); ``route_source(ego)``
        returns the RouteInfo for models that need a route; ``on_engage()`` is
        called on every engage (e.g. ``Navigator.reset``: a new route from where
        the car is now).
        """
        self._lock = threading.Lock()
        self._decode_video = decode_video
        self._camera_order = list(cameras or [])
        self._decoders: dict[str, StreamDecoder] = {}
        self._bytes_received: dict[str, int] = {}
        self._chunks_received: dict[str, int] = {}
        self._last_data_time: float | None = None
        self._stopped = False
        if decode_video:
            for name in self._camera_order:
                self._decoders[name] = StreamDecoder(name).start()

        self.model = model
        self._ego_source = ego_source
        self._route_source = route_source
        self._on_engage = on_engage
        self._engaged = False
        self._status = "no model" if model is None else "OFF"
        self._command: DriveCommand | None = None
        self._command_time = 0.0
        self._waiting_for: str | None = None
        self._route = None                      # last RouteInfo given to the model
        self._step_ms = 0.0
        self._steps = 0
        self._reset_pending = True
        self._wake = threading.Event()
        self._model_thread: threading.Thread | None = None
        if model is not None:
            missing = [c for c in model.spec.cameras if c not in self._camera_order]
            if missing:
                raise ValueError(
                    f"model '{model.name}' needs camera(s) {missing}, but the camera rig has "
                    f"{self._camera_order or 'no cameras (start with --avtp and the right --camera-rig)'}")
            if model.spec.needs_ego and ego_source is None:
                raise ValueError(f"model '{model.name}' needs the ego state from CAN")
            if model.spec.needs_route and route_source is None:
                raise ValueError(f"model '{model.name}' needs a route source")
            self._model_thread = threading.Thread(target=self._model_loop, name="driving-model", daemon=True)
            self._model_thread.start()

    # ── Input: video streams (receiver thread) ───────────────────────────────

    def on_ts_data(self, camera: str, data: bytes) -> None:
        """Receive one chunk of MPEG-TS data of ``camera`` from the AVTP receiver."""
        with self._lock:
            self._bytes_received[camera] = self._bytes_received.get(camera, 0) + len(data)
            self._chunks_received[camera] = self._chunks_received.get(camera, 0) + 1
            self._last_data_time = time.time()
            decoder = self._decoders.get(camera)
            if decoder is None and self._decode_video and not self._stopped:
                decoder = self._decoders[camera] = StreamDecoder(camera).start()
        if decoder is not None:
            decoder.push(data)

    def latest_frame(self, camera: str) -> Frame | None:
        """Most recent decoded frame of ``camera`` (None until one is decoded)."""
        decoder = self._decoders.get(camera)
        return decoder.latest() if decoder else None

    @property
    def cameras(self) -> list[str]:
        known = list(self._camera_order)
        return known + sorted(set(self._chunks_received) - set(known))

    # ── Model engagement (main loop) ─────────────────────────────────────────

    @property
    def engaged(self) -> bool:
        return self._engaged

    def engage(self) -> bool:
        if self.model is None:
            return False
        with self._lock:
            if not self._engaged:
                self._command = None
                self._engaged = True
                self._status = "ON"
                self._reset_pending = True
        if self._on_engage is not None:
            self._on_engage()
        self._wake.set()
        print(f"[Decision engine] model '{self.model.name}' ENGAGED")
        return True

    def disengage(self, reason: str = "driver") -> None:
        with self._lock:
            if not self._engaged:
                return
            self._engaged = False
            self._command = None
            self._status = f"OFF ({reason})"
        print(f"[Decision engine] model '{self.model.name}' DISENGAGED: {reason}")

    def toggle(self) -> bool:
        """Y key: engage or disengage the model; returns the new state."""
        if self._engaged:
            self.disengage("Y pressed")
        else:
            self.engage()
        return self._engaged

    # ── Model thread ─────────────────────────────────────────────────────────

    def _observation(self) -> Observation | None:
        spec = self.model.spec
        frames = {}
        for name in spec.cameras:
            frame = self.latest_frame(name)
            if frame is None:
                self._waiting_for = f"camera {name}"
                return None
            frames[name] = frame
        ego = self._ego_source() if self._ego_source else EgoState()
        if spec.needs_ego and not ego.complete:
            self._waiting_for = "ego state on CAN"
            return None
        route = None
        if spec.needs_route:
            route = self._route_source(ego)
            self._route = route
            if route is None:
                self._waiting_for = "route"
                return None
            if route.arrived:
                self.disengage("goal reached")
                return None
        self._waiting_for = None
        return Observation(cameras=frames, ego=ego, route=route)

    def _model_loop(self):
        period = 1.0 / self.model.spec.rate_hz
        while not self._stopped:
            if not self._engaged:
                self._wake.wait(timeout=0.5)
                self._wake.clear()
                continue
            start = time.time()
            if self._reset_pending:
                self._reset_pending = False
                self.model.reset()
            command = None
            try:
                obs = self._observation()
                if obs is not None:
                    command = self.model.step(obs)
            except Exception as exc:     # a broken model must never take the controls down
                print(f"[Decision engine] model error: {exc!r}")
                self.disengage("model error")
                continue
            elapsed = time.time() - start
            with self._lock:
                if self._engaged and command is not None:
                    self._command = command.clipped()
                    self._command_time = time.time()
                    self._steps += 1
                    self._step_ms = 0.9 * self._step_ms + 0.1 * elapsed * 1000 if self._steps > 1 else elapsed * 1000
            time.sleep(max(0.0, period - elapsed))

    # ── Output: vehicle control (main loop) ──────────────────────────────────

    def apply(self, control):
        """
        Return the control to send over CAN, given the driver's ``control``
        (a ``carla.VehicleControl``). The driver's object is never modified.
        """
        if not self._engaged:
            return control
        if control.brake > 0 or control.hand_brake:
            self.disengage("driver brake")
            return control
        with self._lock:
            command, age = self._command, time.time() - self._command_time
        if command is None or age > getattr(self.model.spec, "command_timeout", self.COMMAND_TIMEOUT):
            return control                     # no fresh decision: driver's control
        out = type(control)()
        for name in CONTROL_FIELDS:
            setattr(out, name, getattr(control, name))
        out.throttle, out.steer, out.brake = command.throttle, command.steer, command.brake
        out.reverse = False
        if out.gear < 0:
            out.gear = 1
        return out

    # ── Lifecycle / introspection ────────────────────────────────────────────

    def stop(self):
        """Stop the model and decoder threads."""
        with self._lock:
            self._stopped = True
            self._engaged = False
            decoders = list(self._decoders.values())
        self._wake.set()
        if self._model_thread is not None:
            self._model_thread.join(timeout=2)
            self._model_thread = None
            self.model.close()
        for decoder in decoders:
            decoder.stop()

    @property
    def model_status(self) -> dict:
        with self._lock:
            age = time.time() - self._command_time if self._command else None
            return {
                "model": (self.model.name + (f" [{self.model.profile}]" if getattr(self.model, "profile", None) else ""))
                         if self.model else None,
                "engaged": self._engaged,
                "status": self._status,
                "waiting_for": self._waiting_for if self._engaged else None,
                "command": self._command,
                "command_age": age,
                "step_ms": round(self._step_ms, 1),
                "steps": self._steps,
                "route": self._route,
            }

    @property
    def stats(self) -> dict:
        with self._lock:
            cameras = {}
            for name in self.cameras:
                entry = {"chunks_received": self._chunks_received.get(name, 0),
                         "bytes_received": self._bytes_received.get(name, 0)}
                if name in self._decoders:
                    entry.update(self._decoders[name].stats)
                cameras[name] = entry
            return {
                "chunks_received": sum(self._chunks_received.values()),
                "bytes_received": sum(self._bytes_received.values()),
                "last_data_time": self._last_data_time,
                "cameras": cameras,
            }
