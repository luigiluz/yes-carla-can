"""Tests for the AVTP receiver packet handling (no network, no ffplay)."""
from avtp_network.avtp import fragment_mpegts_stream, parse_stream_id
from avtp_network.receiver import AvtpReceiver, ReceiverState
from sensors.camera_rig import CameraSpec

SRC_MAC = "02:00:00:00:00:01"
STREAM_ID = 0xAABBCCDDEEFF0001


def _ts_stream(n_blocks: int) -> bytes:
    """Build n 192-byte blocks: 4-byte SPH + 188-byte TS packet (sync 0x47, counter in payload)."""
    blocks = []
    for i in range(n_blocks):
        ts = bytes([0x47, 0x01, 0x00, 0x10]) + bytes([i & 0xFF]) * 184
        blocks.append(b"\x00\x00\x00\x00" + ts)
    return b"".join(blocks)


def _expected_ts(stream: bytes) -> bytes:
    """MPEG-TS bytes as the receiver should extract them (SPH headers stripped)."""
    return b"".join(stream[i + 4 : i + 192] for i in range(0, len(stream), 192))


def test_ts_payload_round_trips_and_reaches_callback(tmp_path):
    stream = _ts_stream(8)  # 4 packets of 2 blocks
    packets = fragment_mpegts_stream(stream, STREAM_ID, seq_counter=250, src_mac=SRC_MAC)
    assert len(packets) == 4

    received = []
    out = tmp_path / "avtp_hood.ts"
    state = ReceiverState(output_path=out, video_window=False, on_ts_data=received.append)
    for pkt in packets:
        state.handle_packet(pkt)
    state.close()

    assert b"".join(received) == _expected_ts(stream)
    assert out.read_bytes() == _expected_ts(stream)
    assert state.packets_received == 4
    assert state.packets_lost == 0  # sequence wraps 250..253 without loss


def test_sequence_gap_counts_lost_packets():
    packets = fragment_mpegts_stream(_ts_stream(8), STREAM_ID, seq_counter=0, src_mac=SRC_MAC)
    state = ReceiverState(video_window=False)
    state.handle_packet(packets[0])
    state.handle_packet(packets[3])  # skip seq 1 and 2
    assert state.packets_lost == 2
    assert state.packets_received == 2


def test_short_or_invalid_packets_are_ignored():
    state = ReceiverState(video_window=False)
    state.handle_packet(b"\x00" * 100)
    state.handle_packet(b"\x00" * 300)  # long enough but no 0x47 sync byte
    assert state.packets_received == 0


# ── Multi-stream demux (AvtpReceiver without a socket) ───────────────────────

FRONT, LEFT = 0xAABBCCDDEEFF0011, 0xAABBCCDDEEFF0012
RIG = [
    CameraSpec(name="front", stream_id=FRONT, width=800, height=450, fov=70, fps=20),
    CameraSpec(name="left", stream_id=LEFT, width=800, height=450, fov=70, fps=20),
]


def _interleave(*packet_lists):
    out = []
    for group in zip(*packet_lists):
        out.extend(group)
    return out


def test_parse_stream_id():
    (pkt,) = fragment_mpegts_stream(_ts_stream(2), FRONT, seq_counter=0, src_mac=SRC_MAC)
    assert parse_stream_id(pkt) == FRONT
    assert parse_stream_id(b"\x00" * 10) is None


def test_interleaved_streams_are_demultiplexed(tmp_path):
    front_stream, left_stream = _ts_stream(8), _ts_stream(12)[96 * 8:] * 2
    front = fragment_mpegts_stream(front_stream, FRONT, seq_counter=0, src_mac=SRC_MAC)
    left = fragment_mpegts_stream(left_stream[: len(front_stream)], LEFT, seq_counter=100, src_mac=SRC_MAC)

    received = {}
    rx = AvtpReceiver(output_dir=tmp_path, video_window=False, cameras=RIG,
                      on_ts_data=lambda name, data: received.setdefault(name, bytearray()).extend(data))
    for pkt in _interleave(front, left):
        rx.handle_packet(pkt)
    rx.close_streams()

    assert bytes(received["front"]) == _expected_ts(front_stream)
    assert bytes(received["left"]) == _expected_ts(left_stream[: len(front_stream)])
    assert (tmp_path / "avtp_front.ts").read_bytes() == _expected_ts(front_stream)
    assert (tmp_path / "avtp_left.ts").exists()
    stats = rx.stats
    assert list(stats["streams"]) == ["front", "left"]
    assert stats["packets_received"] == 8 and stats["packets_lost"] == 0


def test_each_stream_has_its_own_sequence_numbers():
    # Interleaving two streams would look like huge gaps with a single counter.
    front = fragment_mpegts_stream(_ts_stream(8), FRONT, seq_counter=254, src_mac=SRC_MAC)
    left = fragment_mpegts_stream(_ts_stream(8), LEFT, seq_counter=7, src_mac=SRC_MAC)
    rx = AvtpReceiver(video_window=False, cameras=RIG)
    for pkt in _interleave(front, left):
        rx.handle_packet(pkt)
    assert rx.stats["packets_lost"] == 0


def test_gap_in_one_stream_counts_loss_only_there():
    front = fragment_mpegts_stream(_ts_stream(8), FRONT, seq_counter=0, src_mac=SRC_MAC)
    left = fragment_mpegts_stream(_ts_stream(8), LEFT, seq_counter=0, src_mac=SRC_MAC)
    rx = AvtpReceiver(video_window=False, cameras=RIG)
    for pkt in [front[0], left[0], left[1], front[3], left[2], left[3]]:
        rx.handle_packet(pkt)
    streams = rx.stats["streams"]
    assert streams["front"]["packets_lost"] == 2
    assert streams["left"]["packets_lost"] == 0


def test_unknown_stream_is_kept_under_its_hex_id(tmp_path):
    other = 0x0102030405060708
    rx = AvtpReceiver(output_dir=tmp_path, video_window=False, cameras=RIG)
    for pkt in fragment_mpegts_stream(_ts_stream(4), other, seq_counter=0, src_mac=SRC_MAC):
        rx.handle_packet(pkt)
    rx.close_streams()
    assert "0102030405060708" in rx.stats["streams"]
    assert (tmp_path / "avtp_0102030405060708.ts").stat().st_size == 4 * 188


def test_only_the_selected_stream_gets_the_video_window(monkeypatch):
    opened = []
    monkeypatch.setattr(ReceiverState, "_start_ffplay", lambda self: opened.append(self.name))
    front = fragment_mpegts_stream(_ts_stream(2), FRONT, seq_counter=0, src_mac=SRC_MAC)
    left = fragment_mpegts_stream(_ts_stream(2), LEFT, seq_counter=0, src_mac=SRC_MAC)
    rx = AvtpReceiver(video_window=True, cameras=RIG, video_stream="left")
    for pkt in front + left:
        rx.handle_packet(pkt)
    assert opened == ["left"]


def test_video_window_defaults_to_first_camera(monkeypatch):
    opened = []
    monkeypatch.setattr(ReceiverState, "_start_ffplay", lambda self: opened.append(self.name))
    rx = AvtpReceiver(video_window=True, cameras=RIG)
    for pkt in fragment_mpegts_stream(_ts_stream(2), LEFT, seq_counter=0, src_mac=SRC_MAC) + \
            fragment_mpegts_stream(_ts_stream(2), FRONT, seq_counter=0, src_mac=SRC_MAC):
        rx.handle_packet(pkt)
    assert opened == ["front"]


def test_invalid_video_stream_is_rejected():
    import pytest
    with pytest.raises(ValueError, match="not in the camera rig"):
        AvtpReceiver(video_window=False, cameras=RIG, video_stream="rear")


def test_default_rig_is_the_hood_camera():
    rx = AvtpReceiver(video_window=False)
    assert [c.name for c in rx.cameras] == ["hood"]
    assert rx.stream_name(0xAABBCCDDEEFF0001) == "hood"
