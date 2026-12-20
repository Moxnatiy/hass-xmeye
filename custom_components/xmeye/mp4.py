"""A recording repackaged as an MP4 file on its way to the browser.

The recorder hands a recording over as bare H.264 or H.265 — a stream only VLC
and ffmpeg open by name. Wrapping it in MP4 makes it a file any player opens,
and costs next to nothing: the frames are copied, never decoded or encoded.

The MP4 is fragmented, which is what lets it be sent while the recorder is still
reading the file out: an ordinary MP4 writes its index at the end and has to go
back to the start to point at it, and a download cannot be rewound.

PyAV, which does the packaging, comes with Home Assistant's own stream
integration. Should it be missing, the download is the bare stream after all,
named for what it is.
"""

from __future__ import annotations

import io
import re
from datetime import datetime
from fractions import Fraction
from typing import Any

#: Start codes, three bytes long; a four-byte one is a zero and a three-byte one.
_START = re.compile(b"\x00\x00\x01")

#: The demuxer's name for each codec the recorder sends.
_FORMATS = {"h264": "h264", "h265": "hevc"}

#: Frame times are handed over in milliseconds.
_TIME_BASE = Fraction(1, 1000)


#: Characters no file system takes in a name, or that a shell would trip on.
_UNSAFE_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def download_name(channel_name: str, begin: datetime, end: datetime, extension: str) -> str:
    """What a downloaded recording is called: the camera, the day, the hours.

    The recorder's own name — ``/idea0/2026-12-20/001/10.00.00-10.15.00[M][@1a3][0].h264``
    — says the same in a way nobody reads, and nothing in it names the camera.
    """
    camera = " ".join(_UNSAFE_NAME.sub(" ", channel_name).split()).strip(" .") or "Camera"
    return f"{camera} {begin:%Y-%m-%d %H.%M}-{end:%H.%M}.{extension}"


def clean_nals(payload: bytes) -> bytes:
    """The frame's NAL units, each behind a four-byte start code.

    The recorder pads between units with zero bytes, and now and then leaves a
    unit with nothing in it. A decoder reading the bare stream skips those; MP4
    stores each unit behind its length, and a unit of length zero makes every
    decoder give up on the frame — and on every frame that refers to it, which
    is the rest of the group of pictures.
    """
    starts = [m.start() for m in _START.finditer(payload)]
    out = bytearray()
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(payload)
        # A unit never ends in a zero byte (it ends in a stop bit), so trailing
        # zeros are padding or the first byte of the next four-byte start code.
        unit = payload[start + 3 : end].rstrip(b"\x00")
        if unit:
            out += b"\x00\x00\x00\x01" + unit
    return bytes(out)


class _Sink(io.RawIOBase):
    """Where the muxer writes, emptied after every frame."""

    def __init__(self) -> None:
        self.buffer = bytearray()

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        self.buffer += data
        return len(data)

    def take(self) -> bytes:
        data = bytes(self.buffer)
        self.buffer.clear()
        return data


class RawWriter:
    """The bare stream, for when MP4 cannot be written."""

    def __init__(self, codec: str) -> None:
        self.extension = "h265" if codec == "h265" else "h264"
        self.content_type = "application/octet-stream"

    def add(self, payload: bytes, keyframe: bool, ms: float) -> bytes:  # noqa: ARG002
        return clean_nals(payload)

    def close(self) -> bytes:
        return b""


class Mp4Writer:
    """Frames in, MP4 bytes out, one frame at a time.

    The first frame has to be a keyframe: its parameter sets describe the
    stream in the file's header, which is written before anything else.
    """

    extension = "mp4"
    content_type = "video/mp4"

    def __init__(self, codec: str) -> None:
        import av  # noqa: PLC0415 - optional, and heavy to import

        if codec not in _FORMATS:
            raise ValueError(f"No MP4 for {codec}")
        self._av = av
        self._format = _FORMATS[codec]
        self._sink = _Sink()
        self._out: Any = None
        self._template: Any = None
        self._stream: Any = None
        self._last = -1
        self._zero: float | None = None

    def _open(self, keyframe: bytes) -> None:
        # The demuxer reads the stream's description out of the keyframe's
        # parameter sets, and the output takes it over as it is. Describing the
        # stream by hand instead means asking for an encoder, which PyAV then
        # opens — an x265 instance for a file nothing is encoded into.
        self._template = self._av.open(io.BytesIO(keyframe), format=self._format)
        self._out = self._av.open(
            self._sink,
            mode="w",
            format="mp4",
            options={"movflags": "frag_keyframe+empty_moov+default_base_moof"},
        )
        self._stream = self._out.add_stream_from_template(self._template.streams.video[0])
        if self._format == "hevc":
            # What Apple's players look for; ffmpeg's default, hev1, they refuse.
            self._stream.codec_tag = "hvc1"

    def add(self, payload: bytes, keyframe: bool, ms: float) -> bytes:
        data = clean_nals(payload)
        if not data:
            return b""
        if self._out is None:
            if not keyframe:
                return b""
            self._open(data)
        # The file starts at zero whatever the time of day. MP4 needs every
        # frame later than the one before it, and the recorder's clock only
        # ticks in whole seconds on keyframes.
        if self._zero is None:
            self._zero = ms
        stamp = max(int(ms - self._zero), self._last + 1)
        self._last = stamp
        packet = self._av.Packet(data)
        packet.stream = self._stream
        packet.time_base = _TIME_BASE
        packet.pts = packet.dts = stamp
        packet.is_keyframe = keyframe
        self._out.mux(packet)
        return self._sink.take()

    def close(self) -> bytes:
        if self._out is not None:
            self._out.close()
            self._out = None
        if self._template is not None:
            self._template.close()
            self._template = None
        return self._sink.take()


def writer_for(codec: str) -> Mp4Writer | RawWriter:
    """An MP4 writer when PyAV is there, the bare stream otherwise."""
    try:
        return Mp4Writer(codec)
    except (ImportError, ValueError):
        return RawWriter(codec)
