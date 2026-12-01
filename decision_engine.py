"""
decision_engine.py — Camera → [Decision Engine] → Vehicle Controls
=================================================================

Sits between the AVTP camera streams and the CAN vehicle controls:

    CARLA cameras ──AVTP──► AvtpReceiver ──on_ts_data(camera, data)──► DecisionEngine
                                                                        │ StreamDecoder per camera
                                                                        │  → latest RGB frame
    keyboard ──► KeyboardSenderControl ──apply(control)─────────────────┘──► CAN bus

Each camera's MPEG-TS data is decoded into RGB frames in a background thread
(``autonomy.inputs.video.StreamDecoder``); ``latest_frame(camera)`` returns the
most recent one. ``apply`` is still a pass-through: the driving models that
use the frames are added on top of this.

Threading: ``on_ts_data`` is called from the AVTP receiver thread, decoding
runs in one thread per camera, and ``apply`` is called from the vehicle
controls (pygame) main loop, so shared state is guarded by locks.
"""
from __future__ import annotations

import threading
import time

from autonomy.inputs.video import Frame, StreamDecoder


class DecisionEngine:
    def __init__(self, cameras: list[str] | None = None, decode_video: bool = True):
        """
        ``cameras``: names of the rig's cameras, in rig order (decoders for
        other streams are created when their data first arrives).
        ``decode_video``: set False to only count the incoming data.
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
        known = [c for c in self._camera_order]
        return known + sorted(set(self._chunks_received) - set(known))

    # ── Output: vehicle control (main loop) ──────────────────────────────────

    def apply(self, control):
        """
        Return the control to send over CAN, given the driver's ``control``
        (a ``carla.VehicleControl``). Currently a pass-through.
        """
        return control

    # ── Lifecycle / introspection ────────────────────────────────────────────

    def stop(self):
        """Stop the decoder threads."""
        with self._lock:
            self._stopped = True
            decoders = list(self._decoders.values())
        for decoder in decoders:
            decoder.stop()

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
