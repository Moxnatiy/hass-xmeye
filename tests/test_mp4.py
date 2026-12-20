"""Recordings downloaded from the panel: repackaging and naming.

PyAV is Home Assistant's, not ours, so the MP4 tests run only where it is
installed; the NAL clean-up and the file name are checked everywhere.
"""

from __future__ import annotations

import importlib.util
import io
from datetime import datetime
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "xmeye_mp4", Path(__file__).parents[1] / "custom_components" / "xmeye" / "mp4.py"
)
mp4 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mp4)

START4 = b"\x00\x00\x00\x01"


def test_empty_units_and_padding_are_dropped() -> None:
    # What the recorder sends: two SEI, padding, an empty unit, then a slice.
    payload = (
        START4 + b"\x4e\x01\xaa"
        + b"\x00\x00\x01" + b"\x4e\x01\xbb\x00\x00"
        + START4
        + START4 + b"\x26\x01\xcc\x80"
    )
    assert mp4.clean_nals(payload) == (
        START4 + b"\x4e\x01\xaa" + START4 + b"\x4e\x01\xbb" + START4 + b"\x26\x01\xcc\x80"
    )


def test_a_frame_with_nothing_in_it_comes_out_empty() -> None:
    assert mp4.clean_nals(START4 + START4 + b"\x00\x00") == b""


def test_the_file_is_named_for_the_camera_and_the_hours() -> None:
    name = mp4.download_name(
        "Front gate", datetime(2026, 12, 20, 10, 0, 5), datetime(2026, 12, 20, 10, 15, 0), "mp4"
    )
    assert name == "Front gate 2026-12-20 10.00-10.15.mp4"


def test_a_camera_name_cannot_reach_outside_the_file_name() -> None:
    begin, end = datetime(2026, 1, 2, 3, 4), datetime(2026, 1, 2, 3, 5)
    assert mp4.download_name('../Двір: "ліво"', begin, end, "mp4") == (
        "Двір ліво 2026-01-02 03.04-03.05.mp4"
    )
    assert mp4.download_name("/", begin, end, "h264").startswith("Camera ")


def test_without_pyav_the_bare_stream_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_av(*_args: object, **_kwargs: object) -> None:
        raise ImportError("no av")

    monkeypatch.setattr(mp4.Mp4Writer, "__init__", no_av)
    writer = mp4.writer_for("h265")
    assert isinstance(writer, mp4.RawWriter)
    assert writer.extension == "h265"
    assert writer.add(START4 + START4 + b"\x26\x01\xcc", True, 0) == START4 + b"\x26\x01\xcc"


SAMPLE = Path(__file__).parents[1] / ".local" / "media_out" / "check.h265"


def test_a_recording_becomes_an_mp4_every_frame_decodes() -> None:
    av = pytest.importorskip("av")
    if not SAMPLE.exists():
        pytest.skip("no recorded sample on this machine")
    units = av.CodecContext.create("hevc", "r").parse(SAMPLE.read_bytes())

    writer = mp4.writer_for("h265")
    assert isinstance(writer, mp4.Mp4Writer)
    out = bytearray()
    # A delta frame first: nothing can be written before a keyframe.
    assert writer.add(bytes(units[2]), False, 0) == b""
    for i, unit in enumerate(units):
        # The recorder's clock stalls between keyframes; the writer must cope.
        out += writer.add(bytes(unit), unit.is_keyframe, 1_766_000_000_000 + (i // 25) * 1000)
    out += writer.close()

    with av.open(io.BytesIO(bytes(out))) as container:
        stream = container.streams.video[0]
        assert stream.codec_context.name == "hevc"
        assert stream.codec_tag == "hvc1"
        decoded = sum(1 for _ in container.decode(stream))
    assert decoded == len(units)
