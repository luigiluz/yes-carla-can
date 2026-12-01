"""
video.py — Decode the AVTP camera streams into RGB frames
=========================================================

The AVTP receiver hands over raw MPEG-TS bytes per camera. ``StreamDecoder``
turns them back into images for the decision engine:

    MPEG-TS packets ──► TsDemuxer (video PES → H.264 Annex B elementary stream)
                    ──► PyAV h264 parser + decoder ──► latest RGB frame

Decoding runs in a worker thread per camera, so the AVTP receive loop only
appends bytes to a queue and never waits for the decoder.
"""
from __future__ import annotations

import queue
import threading
import time
from collections import deque
from dataclasses import dataclass

import av
import numpy as np

TS_PACKET_SIZE = 188


class TsDemuxer:
    """
    Minimal MPEG-TS demuxer: extracts the payload of the first PID that
    carries a video PES (stream_id 0xE0-0xEF) and strips the PES headers,
    giving the H.264 elementary stream.
    """

    def __init__(self):
        self.video_pid: int | None = None
        self._remainder = b""
        self._pes_header_left = 0   # PES header bytes still to skip (split over packets)

    def feed(self, data: bytes) -> bytes:
        data = self._remainder + data
        usable = len(data) - len(data) % TS_PACKET_SIZE
        self._remainder = data[usable:]
        out = bytearray()
        for i in range(0, usable, TS_PACKET_SIZE):
            out += self._packet(data[i:i + TS_PACKET_SIZE])
        return bytes(out)

    def _packet(self, pkt: bytes) -> bytes:
        if pkt[0] != 0x47:
            return b""
        pusi = bool(pkt[1] & 0x40)
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        afc = (pkt[3] >> 4) & 0x3
        if afc in (0, 2):                       # no payload
            return b""
        start = 4 + (1 + pkt[4] if afc == 3 else 0)
        payload = pkt[start:]
        if not payload:
            return b""

        if pusi and payload[:3] == b"\x00\x00\x01" and len(payload) >= 9 and 0xE0 <= payload[3] <= 0xEF:
            if self.video_pid is None:
                self.video_pid = pid
            if pid != self.video_pid:
                return b""
            self._pes_header_left = 9 + payload[8]
        elif pid != self.video_pid:
            return b""

        if self._pes_header_left:
            skip = min(self._pes_header_left, len(payload))
            self._pes_header_left -= skip
            payload = payload[skip:]
        return payload


@dataclass
class Frame:
    image: np.ndarray        # (H, W, 3) uint8 RGB
    timestamp: float         # time.time() when the frame was decoded
    index: int               # number of frames decoded so far on this stream


class StreamDecoder:
    """Decodes one camera's MPEG-TS stream in a background thread."""

    FPS_WINDOW = 2.0   # seconds over which the decoded frame rate is measured

    def __init__(self, name: str):
        self.name = name
        self.frames_decoded = 0
        self.decode_errors = 0
        self._latest: Frame | None = None
        self._times: deque[float] = deque()
        self._queue: queue.Queue[bytes | None] = queue.Queue()
        self._demux = TsDemuxer()
        self._codec = av.CodecContext.create("h264", "r")
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    # ── Input (receiver thread) ──────────────────────────────────────────────

    def push(self, ts_data: bytes) -> None:
        self._queue.put(ts_data)

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name=f"decoder-{self.name}", daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout: float = 2.0):
        if self._thread is not None:
            self._queue.put(None)
            self._thread.join(timeout=timeout)
            self._thread = None

    def _run(self):
        while True:
            data = self._queue.get()
            if data is None:
                return
            # Drain whatever else is queued so a slow decoder catches up in one go.
            chunks = [data]
            try:
                while True:
                    more = self._queue.get_nowait()
                    if more is None:
                        self._decode(b"".join(chunks))
                        return
                    chunks.append(more)
            except queue.Empty:
                pass
            self._decode(b"".join(chunks))

    def _decode(self, ts_data: bytes):
        es = self._demux.feed(ts_data)
        if not es:
            return
        try:
            for packet in self._codec.parse(es):
                for frame in self._codec.decode(packet):
                    self._publish(frame.to_ndarray(format="rgb24"))
        except av.error.FFmpegError:
            self.decode_errors += 1   # e.g. data lost before the next keyframe

    def _publish(self, image: np.ndarray):
        now = time.time()
        with self._lock:
            self.frames_decoded += 1
            self._latest = Frame(image=image, timestamp=now, index=self.frames_decoded)
            self._times.append(now)
            while self._times and now - self._times[0] > self.FPS_WINDOW:
                self._times.popleft()

    # ── Output ───────────────────────────────────────────────────────────────

    def latest(self) -> Frame | None:
        with self._lock:
            return self._latest

    @property
    def fps(self) -> float:
        with self._lock:
            if len(self._times) < 2:
                return 0.0
            span = time.time() - self._times[0]
            return (len(self._times) - 1) / span if span > 0 else 0.0

    @property
    def stats(self) -> dict:
        return {"frames_decoded": self.frames_decoded, "fps": round(self.fps, 1),
                "decode_errors": self.decode_errors}
