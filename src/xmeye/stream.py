"""Media sessions: live viewing and archive download.

Each stream needs its **own TCP connection** with its own login. The control
session :class:`~xmeye.client.XmeyeClient` will not do, because once a stream
starts the connection carries binary data. The device is limited by
``TCPMaxConn``, typically ten.

A session opened with the RSA login is the exception: its media comes on a
second, data connection that carries the session id of the first, the way the
official SDK does it. The claim and the video travel there; start, stop and
KeepAlive stay on the logged-in connection. A recorder that only takes the RSA
login was reported to crash when video ran on the logged-in connection itself
(issue #3), and the NBD8008R-U serves both layouts. Plain sessions keep the
single connection, which costs one slot of ``TCPMaxConn`` instead of two.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any, Self

from .auth import login as authenticate
from .const import DEFAULT_PORT, OK_CODES, Msg, StreamType
from .exceptions import CommandFailed, LoginFailed, XmeyeError
from .frames import FrameDemuxer, MediaFrame, StreamInfo
from .models import RecordFile, format_time
from .protocol import ANY_MESSAGE, DvripConnection

#: KeepAlive margin under the recorder's ``AliveInterval``, as the client keeps.
_KEEPALIVE_MARGIN = 5.0

_LOGGER = logging.getLogger(__name__)


class _MediaSession:
    """Shared parts of a media session: its own connection, login, media queue."""

    def __init__(
        self,
        host: str,
        *,
        username: str = "admin",
        password: str = "",
        port: int = DEFAULT_PORT,
        timeout: float = 15.0,
    ) -> None:
        self.host = host
        self._username = username
        self._password = password
        self._conn = DvripConnection(host=host, port=port, timeout=timeout)
        #: The data connection of an RSA session; ``None`` on a plain one.
        self._data: DvripConnection | None = None
        self._keepalive_task: asyncio.Task | None = None
        self._alive_interval = 20.0
        self.demuxer = FrameDemuxer()
        self._started = False

    @property
    def info(self) -> StreamInfo:
        """Stream parameters gathered while parsing."""
        return self.demuxer.info

    @property
    def session_id(self) -> str:
        return f"0x{self._conn.session:08X}"

    @property
    def _media(self) -> DvripConnection:
        """The connection the claim and the media travel on."""
        return self._data or self._conn

    @property
    def dropped_packets(self) -> int:
        return self._media.dropped_media

    async def _login(self) -> dict[str, Any]:
        await self._conn.connect()
        try:
            reply = await authenticate(self._conn, self._username, self._password)
        except BaseException:
            await self._conn.close()
            raise
        if reply.get("Ret") not in OK_CODES:
            await self._conn.close()
            raise LoginFailed(str(CommandFailed(reply.get("Ret", 0), "Login", reply)))
        interval = float(reply.get("AliveInterval", 20) or 20)
        self._alive_interval = max(interval - _KEEPALIVE_MARGIN, 5.0)
        return reply

    async def _open_media(self) -> DvripConnection:
        """The connection to claim on: a data connection for an RSA session."""
        if self._conn.cipher is None:
            return self._conn
        if self._data is None or not self._data.connected:
            data = DvripConnection(
                host=self._conn.host, port=self._conn.port, timeout=self._conn.timeout
            )
            await data.connect()
            data.session = self._conn.session
            data.cipher = self._conn.cipher
            self._data = data
        if self._keepalive_task is None:
            # Nothing else crosses the logged-in connection while video plays on
            # the other one, and an idle session is dropped.
            self._keepalive_task = asyncio.create_task(
                self._keepalive_loop(), name=f"xmeye-media-keepalive-{self.host}"
            )
        return self._data

    async def _keepalive_loop(self) -> None:
        while True:
            await asyncio.sleep(self._alive_interval)
            try:
                await self._conn.request_json(
                    Msg.KEEPALIVE, {"Name": "KeepAlive", "SessionID": self.session_id}
                )
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - KeepAlive must not kill the stream
                _LOGGER.debug("Media KeepAlive to %s failed: %s", self.host, err)
                return

    async def close(self) -> None:
        # The sockets are closed whatever happens on the way there. A session
        # that fails to close keeps its slot — the recorder gives out about ten —
        # and keeps receiving video nobody reads.
        task, self._keepalive_task = self._keepalive_task, None
        data, self._data = self._data, None
        try:
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            (data or self._conn).disable_media()
        finally:
            try:
                if data is not None:
                    await data.close()
            finally:
                await self._conn.close()
                self._started = False

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def start(self) -> None:  # pragma: no cover - defined by subclasses
        raise NotImplementedError


class LiveStream(_MediaSession):
    """Live viewing of a channel through ``OPMonitor``.

    ::

        async with LiveStream("192.168.0.10", password="...", channel=0) as live:
            async for frame in live.frames(limit=100):
                ...
            print(live.info.resolution, live.info.video_codec)

    For most tasks RTSP is simpler and brings hardware decoding for free. This
    path matters when RTSP is disabled or when exact frame timing is needed:
    every keyframe carries its own timestamp with one-second resolution.
    """

    def __init__(
        self,
        host: str,
        *,
        channel: int = 0,
        stream: str = StreamType.MAIN,
        combine_mode: str = "NONE",
        **kwargs: Any,
    ) -> None:
        super().__init__(host, **kwargs)
        self.channel = channel
        self.stream = stream
        self._parameter = {
            "Channel": channel,
            "CombinMode": combine_mode,  # misspelled on purpose: the firmware expects it
            "StreamType": stream,
            "TransMode": "TCP",
        }

    def _payload(self, action: str) -> dict[str, Any]:
        return {
            "Name": "OPMonitor",
            "SessionID": self.session_id,
            "OPMonitor": {"Action": action, "Parameter": self._parameter},
        }

    async def start(self) -> None:
        """Log in, claim the channel and start the stream."""
        await self._login()
        try:
            media = await self._open_media()
            reply = await media.request_json(
                Msg.MONITOR_CLAIM, self._payload("Claim"), expect=ANY_MESSAGE
            )
        except BaseException:
            await self.close()
            raise
        if reply.get("Ret") not in OK_CODES:
            await self.close()
            raise CommandFailed(reply.get("Ret", 0), "OPMonitor.Claim", reply)

        # The queue must exist BEFORE Start, or the first frames go nowhere.
        media.enable_media()
        await self._conn.send(Msg.MONITOR_START, self._payload("Start"))
        self._started = True
        _LOGGER.debug("Stream for channel %s (%s) started", self.channel, self.stream)

    async def stop(self) -> None:
        """Stop the stream cleanly, leaving the connection open."""
        if self._started:
            try:
                await self._conn.send(Msg.MONITOR_START, self._payload("Stop"))
            except XmeyeError:
                pass
            self._started = False

    async def close(self) -> None:
        await self.stop()
        await super().close()

    async def frames(
        self,
        *,
        limit: int | None = None,
        duration: float | None = None,
        start_at_keyframe: bool = True,
    ) -> AsyncIterator[MediaFrame]:
        """Iterate over the frames of the stream.

        :param limit: stop after this many frames
        :param duration: stop after this many seconds
        :param start_at_keyframe: skip frames until the first keyframe. The
            device starts a stream mid group of pictures, so without this the
            decoder stumbles on delta frames whose references are missing.
        """
        deadline = asyncio.get_running_loop().time() + duration if duration else None
        count = 0
        waiting = start_at_keyframe
        async for packet in self._media.media_packets():
            for frame in self.demuxer.feed(packet.payload):
                if waiting:
                    if not frame.keyframe:
                        continue
                    waiting = False
                yield frame
                count += 1
                if limit is not None and count >= limit:
                    return
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                return

    async def keyframe(self, *, timeout: float = 15.0) -> MediaFrame | None:
        """Wait for the first keyframe, which is the basis for a snapshot."""

        async def _wait() -> MediaFrame | None:
            async for frame in self.frames():
                if frame.keyframe:
                    return frame
            return None

        try:
            return await asyncio.wait_for(_wait(), timeout)
        except TimeoutError:
            return None


class ArchiveStream(_MediaSession):
    """Archive download through ``OPPlayBack``.

    ::

        async with ArchiveStream("192.168.0.10", password="...") as archive:
            data = await archive.download(record)
    """

    def __init__(self, host: str, *, channel: int = 0, **kwargs: Any) -> None:
        super().__init__(host, **kwargs)
        self.channel = channel
        #: 0 is the main stream, 1 the sub stream.
        self.stream_index = 0
        #: OPPlayBack ``Parameter.Value``. The app always sends 0. On the tested
        #: firmware ``2`` selects a decimated fast-scan — but **only in ByTime
        #: mode**, and even there not reliably. Played ``ByName``, which is the
        #: only mode that honours the channel, ``2`` is indistinguishable from
        #: ``0``: 20 frames per second of recording either way, measured. Left
        #: settable because the field is real; not used for playback speed,
        #: which is paced by the client. See docs/protocol.md.
        self.value = 0

    def _payload(
        self,
        action: str,
        name: str,
        begin: str,
        end: str,
        *,
        by_time: bool = False,
    ) -> dict[str, Any]:
        parameter: dict[str, Any] = {
            "PlayMode": "ByTime" if by_time else "ByName",
            "FileName": name,
            "StreamType": self.stream_index,
            "Value": self.value,
            "TransMode": "TCP",
        }
        if by_time:
            # In time mode the file name is ignored and the channel is needed.
            parameter["Channel"] = self.channel
        return {
            "Name": "OPPlayBack",
            "SessionID": self.session_id,
            "OPPlayBack": {
                "Action": action,
                "StartTime": begin,
                "EndTime": end,
                "Parameter": parameter,
            },
        }

    async def start(self) -> None:
        await self._login()

    @staticmethod
    def _resolve(
        record: RecordFile | str,
        begin: datetime | None,
        end: datetime | None,
    ) -> tuple[str, str, int]:
        if isinstance(record, RecordFile):
            if record.begin is None or record.end is None:
                raise ValueError("The record has no time bounds")
            # A moment inside the recording is honoured, and exactly: asking for
            # 14:30:00 of a file that began at 14:22:12 answers with a keyframe
            # stamped 14:30:00. Measured on the device, and worth knowing —
            # recordings here run up to thirty-eight minutes, so playing one
            # from its start to reach a moment in the middle means reading
            # minutes of 4K video before anything can be shown.
            if begin is not None and record.begin <= begin <= record.end:
                # The size no longer describes what will arrive, so it cannot be
                # used to decide the download has finished.
                return format_time(begin), format_time(record.end), 0
            return format_time(record.begin), format_time(record.end), record.size_bytes
        if begin is None or end is None:
            raise ValueError("Downloading by name needs begin and end")
        return format_time(begin), format_time(end), 0

    async def frames(
        self,
        record: RecordFile | str,
        *,
        begin: datetime | None = None,
        end: datetime | None = None,
        timeout: float = 30.0,
        by_time: bool = False,
        start_at_keyframe: bool = True,
    ) -> AsyncIterator[MediaFrame]:
        """Download a recording, yielding frames as they arrive.

        :param begin: with a :class:`RecordFile`, a moment inside it to start
            from; the firmware honours it to the second. Outside the recording's
            own bounds it is ignored, so it can be passed for every file of a
            run and only the one holding the moment acts on it.
        :param by_time: pull a continuous time range instead of one file. Handy
            when the interval crosses file boundaries; ``record`` is ignored in
            this mode and ``begin`` and ``end`` are required instead.
        :param start_at_keyframe: skip frames until the first keyframe. Needed
            for time mode: an arbitrary moment almost always lands mid group of
            pictures, leaving the decoder without sequence parameters.
        """
        name = "" if by_time else (record.name if isinstance(record, RecordFile) else record)
        if by_time:
            if begin is None or end is None:
                raise ValueError("Time mode needs begin and end")
            start_time, end_time, expected = format_time(begin), format_time(end), 0
        else:
            start_time, end_time, expected = self._resolve(record, begin, end)

        media = await self._open_media()
        claim = await media.request_json(
            Msg.PLAY_CLAIM,
            self._payload("Claim", name, start_time, end_time, by_time=by_time),
            expect=ANY_MESSAGE,
        )
        if claim.get("Ret") not in OK_CODES:
            raise CommandFailed(claim.get("Ret", 0), "OPPlayBack.Claim", claim)

        media.enable_media()
        await self._conn.send(
            Msg.PLAY,
            self._payload("DownloadStart", name, start_time, end_time, by_time=by_time),
        )
        self._started = True

        received = 0
        waiting = start_at_keyframe
        try:
            while True:
                packet = await media.next_media(timeout)
                if packet is None:
                    # either the stream ended or the firmware went quiet; for a
                    # download both are a normal finish
                    break
                # An empty packet is how the firmware marks end of file.
                if not packet.payload:
                    break
                received += len(packet.payload)
                for frame in self.demuxer.feed(packet.payload):
                    if waiting:
                        if not frame.keyframe:
                            continue
                        waiting = False
                    yield frame
                if expected and received >= expected:
                    break
        finally:
            await self._stop(name, start_time, end_time)

    async def download(
        self,
        record: RecordFile | str,
        *,
        begin: datetime | None = None,
        end: datetime | None = None,
        timeout: float = 30.0,
        by_time: bool = False,
        start_at_keyframe: bool = True,
    ) -> bytes:
        """Download a recording as an Annex-B elementary stream, headers stripped."""
        chunks: list[bytes] = []
        async for frame in self.frames(
            record,
            begin=begin,
            end=end,
            timeout=timeout,
            by_time=by_time,
            start_at_keyframe=start_at_keyframe,
        ):
            if frame.is_video:
                chunks.append(frame.payload)
        return b"".join(chunks)

    async def _stop(self, name: str, begin: str, end: str) -> None:
        if not self._started:
            return
        self._started = False
        try:
            await self._conn.send(Msg.PLAY, self._payload("DownloadStop", name, begin, end))
        except XmeyeError:
            pass
        self._media.disable_media()


class TalkStream(_MediaSession):
    """Two-way audio through ``OPTalk``.

    The device accepts G.711 in chunks of exactly :data:`CHUNK` bytes, wrapped
    in the same audio header used by the outgoing stream.

    ::

        async with TalkStream("192.168.0.10", password="...") as talk:
            await talk.send(g711_alaw_bytes)
    """

    #: Chunk size the firmware expects: 20 ms of G.711 at 8 kHz.
    CHUNK = 320

    #: Codec mapped to the ``T`` byte of the audio frame header.
    CODEC_IDS = {"g711a": 0x0E, "g711u": 0x0A}

    def __init__(self, host: str, *, codec: str = "g711a", **kwargs: Any) -> None:
        super().__init__(host, **kwargs)
        if codec not in self.CODEC_IDS:
            raise ValueError(f"Unsupported talk codec: {codec}")
        self.codec = codec
        self._tail = b""

    def _payload(self, action: str) -> dict[str, Any]:
        return {
            "Name": "OPTalk",
            "SessionID": self.session_id,
            "OPTalk": {
                "Action": action,
                "AudioFormat": {
                    "BitRate": 128,
                    "EncodeType": "G711_ALAW" if self.codec == "g711a" else "G711_ULAW",
                    "SampleBit": 8,
                    "SampleRate": 8000,
                },
            },
        }

    async def start(self) -> None:
        """Log in and open the voice channel."""
        await self._login()
        claim = await self._conn.request_json(
            Msg.TALK_CLAIM, self._payload("Claim"), expect=ANY_MESSAGE
        )
        if claim.get("Ret") not in OK_CODES:
            await self._conn.close()
            raise CommandFailed(claim.get("Ret", 0), "OPTalk.Claim", claim)
        await self._conn.send(Msg.TALK_START, self._payload("Start"))
        self._started = True

    def _frame(self, chunk: bytes) -> bytes:
        return (
            b"\x00\x00\x01\xfa"
            + bytes([self.CODEC_IDS[self.codec], 0x02])  # 0x02 means 8 kHz
            + len(chunk).to_bytes(2, "little")
            + chunk
        )

    async def send(self, audio: bytes) -> int:
        """Send audio. Returns the number of chunks sent.

        A remainder shorter than :data:`CHUNK` is buffered until the next call:
        the firmware does not accept partial chunks.
        """
        if not self._started:
            raise XmeyeError("Voice channel is not open")
        buffer = self._tail + audio
        sent = 0
        while len(buffer) >= self.CHUNK:
            await self._conn.send(Msg.TALK_DATA, self._frame(buffer[: self.CHUNK]))
            buffer = buffer[self.CHUNK :]
            sent += 1
        self._tail = buffer
        return sent

    async def flush(self) -> None:
        """Flush the remainder, padding it with silence to a full chunk."""
        if self._tail:
            silence = b"\xd5" if self.codec == "g711a" else b"\xff"
            await self._conn.send(
                Msg.TALK_DATA,
                self._frame(self._tail.ljust(self.CHUNK, silence)),
            )
            self._tail = b""

    async def close(self) -> None:
        if self._started:
            try:
                await self.flush()
                await self._conn.send(Msg.TALK_START, self._payload("Stop"))
            except XmeyeError:
                pass
            self._started = False
        await super().close()


__all__ = ["ArchiveStream", "LiveStream", "StreamType", "TalkStream"]
