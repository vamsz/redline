"""Batched ROS 2 flattening gives exactly what the per-message walk (_ros_flat) gives: names in first-seen order,
units, times and values, on real bags (MCAP and SQLite3)."""
import pathlib
from pathlib import Path

import numpy as np
import pytest

from app import parsers

REAL = pathlib.Path(__file__).resolve().parents[2] / "testdata" / "real"


def _per_message(path: str):
    from rosbags.highlevel import AnyReader

    acc, quats = parsers._Acc(), set()
    with AnyReader([Path(path)]) as r:
        conns = [c for c in r.connections if c.msgtype not in parsers.ROS_BLOBS and c.msgtype in r.typestore.fielddefs]
        for c, t, raw in r.messages(connections=conns):
            m = r.deserialize(raw, c.msgtype)
            s = getattr(getattr(m, "header", None), "stamp", None)
            parsers._ros_flat(m, c.topic, s.sec * 1_000_000_000 + s.nanosec if s is not None and s.sec > 0 else t,
                              acc, quats)
    return list(acc.channels()), quats


@pytest.mark.parametrize("name", ["nuway_shuttle_120s.mcap", "nuway_shuttle_120s.db3"])
def test_batched_ros2_equals_per_message_walk(name):
    ref, ref_quats = _per_message(str(REAL / name))
    got = list(parsers.parse_ros2(str(REAL / name)))
    euler = [c for c in got if c.name.rsplit(".", 1)[-1] in ("roll_deg", "pitch_deg", "yaw_deg")
             and c.name.rsplit(".", 1)[0] in ref_quats]
    got = got[:len(got) - len(euler)]
    assert [(c.name, c.unit) for c in got] == [(c.name, c.unit) for c in ref]
    for a, b in zip(got, ref, strict=True):
        assert np.array_equal(a.t_ns, b.t_ns) and np.array_equal(a.v, b.v, equal_nan=True), a.name
