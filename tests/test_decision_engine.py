"""Tests for the decision engine stub (camera -> decision engine -> vehicle controls)."""
from decision_engine import DecisionEngine


def test_apply_is_pass_through():
    engine = DecisionEngine()
    control = object()
    assert engine.apply(control) is control


def test_on_ts_data_updates_stats_per_camera():
    engine = DecisionEngine(decode_video=False)
    engine.on_ts_data("front", b"\x47" * 188)
    engine.on_ts_data("front", b"\x47" * 376)
    engine.on_ts_data("left", b"\x47" * 188)
    stats = engine.stats
    assert stats["chunks_received"] == 3
    assert stats["bytes_received"] == 752
    assert stats["last_data_time"] is not None
    assert stats["cameras"] == {
        "front": {"chunks_received": 2, "bytes_received": 564},
        "left": {"chunks_received": 1, "bytes_received": 188},
    }
