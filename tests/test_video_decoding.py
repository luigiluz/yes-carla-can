"""End-to-end: encoder -> AVTP packets -> receiver demux -> decision engine decoders."""
import numpy as np
import pytest

from avtp_network.avtp import fragment_mpegts_stream
from avtp_network.receiver import AvtpReceiver
from autonomy.inputs.video import TsDemuxer
from decision_engine import DecisionEngine
from sensors.camera import MPEGTSStreamEncoder
from sensors.camera_rig import CameraSpec

SRC_MAC = "02:00:00:00:00:01"
W, H = 320, 192
RIG = [
    CameraSpec(name="front", stream_id=0x11, width=W, height=H, fov=70, fps=20),
    CameraSpec(name="left", stream_id=0x12, width=W, height=H, fov=70, fps=20),
    CameraSpec(name="right", stream_id=0x13, width=W, height=H, fov=70, fps=20),
]
COLORS = {"front": (200, 40, 40), "left": (40, 200, 40), "right": (40, 40, 200)}  # RGB


def make_frame(rgb, i):
    """BGRA image as CARLA delivers it: a solid colour plus a moving gradient bar."""
    img = np.zeros((H, W, 4), np.uint8)
    img[:, :, 0], img[:, :, 1], img[:, :, 2] = rgb[2], rgb[1], rgb[0]
    x = (i * 8) % (W - 40)
    img[:, x:x + 40, :3] = np.linspace(0, 255, H, dtype=np.uint8)[:, None, None]
    return img


def psnr(a, b):
    mse = np.mean((a.astype(np.float64) - b.astype(np.float64)) ** 2)
    return float("inf") if mse == 0 else 10 * np.log10(255.0 ** 2 / mse)


def test_three_streams_decode_back_to_the_sent_images():
    engine = DecisionEngine(cameras=[c.name for c in RIG])
    rx = AvtpReceiver(video_window=False, cameras=RIG, on_ts_data=engine.on_ts_data)
    encoders = {c.name: MPEGTSStreamEncoder(width=W, height=H, fps=20) for c in RIG}
    seq = {c.name: 0 for c in RIG}
    sent = {c.name: [] for c in RIG}

    n_frames = 15
    for i in range(n_frames):
        for cam in RIG:                       # interleave the cameras like the real sender
            bgra = make_frame(COLORS[cam.name], i)
            sent[cam.name].append(bgra[:, :, :3][:, :, ::-1].copy())
            ts = encoders[cam.name].encode_frame_to_ts_blocks(bgra)
            if not ts:
                continue
            pkts = fragment_mpegts_stream(ts, cam.stream_id, seq_counter=seq[cam.name], src_mac=SRC_MAC)
            seq[cam.name] = (seq[cam.name] + len(pkts)) & 0xFF
            for p in pkts:
                rx.handle_packet(p)
    engine.stop()                              # drains the queues, then stops the threads
    for enc in encoders.values():
        enc.close()

    stats = engine.stats["cameras"]
    for cam in RIG:
        assert rx.stats["streams"][cam.name]["packets_lost"] == 0
        frame = engine.latest_frame(cam.name)
        assert frame is not None, f"{cam.name}: nothing decoded"
        assert frame.image.shape == (H, W, 3)
        assert stats[cam.name]["frames_decoded"] >= n_frames - 2
        assert stats[cam.name]["decode_errors"] == 0
        # The latest decoded frame matches one of the last images sent (lossy codec).
        best = max(psnr(frame.image, img) for img in sent[cam.name][-3:])
        assert best > 30, f"{cam.name}: PSNR {best:.1f} dB"
        # And the right camera's colour came out (no stream mix-up).
        mean = frame.image[:, :, :3].reshape(-1, 3).mean(axis=0)
        assert int(np.argmax(mean)) == int(np.argmax(COLORS[cam.name]))


def test_demuxer_ignores_non_video_and_partial_packets():
    demux = TsDemuxer()
    assert demux.feed(b"\x47" + b"\x00" * 100) == b""    # partial packet is buffered
    assert demux.feed(b"\x00" * 87) == b""                # completes a PAT-like packet (PID 0)
    assert demux.video_pid is None


@pytest.mark.parametrize("split", [1, 7, 188, 500])
def test_demuxer_handles_arbitrary_chunking(split):
    enc = MPEGTSStreamEncoder(width=W, height=H, fps=20)
    ts = b"".join(enc.encode_frame_to_ts_blocks(make_frame((10, 20, 30), i)) for i in range(5))
    enc.close()
    ts = b"".join(ts[i + 4:i + 192] for i in range(0, len(ts), 192))   # strip SPH headers
    whole = TsDemuxer().feed(ts)
    d = TsDemuxer()
    chunked = b"".join(d.feed(ts[i:i + split]) for i in range(0, len(ts), split))
    assert whole and chunked == whole
    assert whole.startswith(b"\x00\x00\x00\x01") or whole.startswith(b"\x00\x00\x01")
