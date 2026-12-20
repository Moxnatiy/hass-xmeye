"""The RSA login of recorders that refuse the plain one (issue #3).

The fake recorder here behaves the way an NBD8008R-U was seen to when it was
made to take the RSA path, message for message: the key request answered under
the pre-login key with zero padding, a plain login answer that says
``DataUseAES: false``, then AES both ways with plain requests refused (Ret 102),
the claim answered in the clear on a second connection carrying the session.
"""

from __future__ import annotations

import asyncio
import base64
import json
import struct

import pytest
from cryptography.hazmat.primitives.asymmetric import padding as asymmetric
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from xmeye import LiveStream, XmeyeClient, auth
from xmeye.const import HEADER_SIZE, Msg
from xmeye.crypto import (
    PRELOGIN_KEY,
    SessionCipher,
    aes_decrypt,
    aes_encrypt,
    is_plain_json,
    parse_msgids,
    rsa_encrypt_hex,
)
from xmeye.exceptions import LoginFailed, ProtocolError
from xmeye.protocol import DvripConnection, build_packet, encode_json_payload, sofia_hash

_HEADER = struct.Struct("<BB2xIIBBHI")
PASSWORD = "correct horse"
PLAIN_IDS = [1000, 1001, 1412, 1413, 1414, 1424, 1425, 1426]
PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=1024)


def zero_padded(body: bytes, key: bytes) -> bytes:
    """Encrypt the way the recorder does: JSON, terminator, zero bytes."""
    plain = body + b"\n\x00"
    plain += b"\x00" * (-len(plain) % 16)
    enc = Cipher(algorithms.AES(key), modes.CBC(bytes(16))).encryptor()
    return base64.b64encode(enc.update(plain) + enc.finalize()) + b"\x00"


def rsa_decrypt(hex_text: str) -> str:
    return PRIVATE.decrypt(bytes.fromhex(hex_text), asymmetric.PKCS1v15()).decode()


# ----------------------------------------------------------------------
# Primitives
# ----------------------------------------------------------------------


def test_what_we_encrypt_decrypts() -> None:
    key = b"0123456789abcdef"
    assert aes_decrypt(aes_encrypt(b'{"Name":"x"}', key), key) == b'{"Name":"x"}'


def test_the_recorders_zero_padding_is_removed() -> None:
    key = b"0123456789abcdef"
    payload = zero_padded(b'{"Ret":100}', key)
    assert json.loads(aes_decrypt(payload, key).rstrip(b"\x00\n")) == {"Ret": 100}


def test_a_block_sized_message_is_not_mistaken_for_padding() -> None:
    key = b"0123456789abcdef"
    body = b'{"Name":"abcd"}\n'  # exactly one block, ends in 0x0A
    assert aes_decrypt(aes_encrypt(body, key), key) == body


@pytest.mark.parametrize("garbage", [b"{not base64}", b"AAAA", b"!!!!"])
def test_garbage_is_refused_not_guessed_at(garbage: bytes) -> None:
    with pytest.raises(ProtocolError):
        aes_decrypt(garbage, b"0123456789abcdef")


def test_rsa_encryption_opens_with_the_private_key() -> None:
    numbers = PRIVATE.public_key().public_numbers()
    public = f"{numbers.n:X},{numbers.e:06X}"
    assert rsa_decrypt(rsa_encrypt_hex(public, "admin")) == "admin"


def test_a_malformed_key_is_a_protocol_error() -> None:
    with pytest.raises(ProtocolError):
        rsa_encrypt_hex("not-a-key", "admin")


def test_plain_message_ids_come_as_numbers_or_strings() -> None:
    assert parse_msgids([1000, "1001", "0x585", True, "junk", None]) == {1000, 1001, 0x585}
    assert parse_msgids(None) == frozenset()


def test_plain_json_is_told_from_base64() -> None:
    assert is_plain_json(b'{"Ret":100}\n\x00')
    assert not is_plain_json(b"7b39TFcOQLvicIPJ\x00")


# ----------------------------------------------------------------------
# A recorder
# ----------------------------------------------------------------------


class Recorder:
    """A DVRIP server with the plain login, the RSA one, or both."""

    def __init__(self, *, plain: bool, rsa_offer: bool = True) -> None:
        self.plain = plain
        self.rsa_offer = rsa_offer
        self.port = 0
        self.connections = 0
        self.plain_logins = 0
        self.key_requests = 0
        self.raw: list[bytes] = []
        self.received: list[tuple[int, int, int, int]] = []  # conn, flag, msgid, session
        self.keys: dict[int, bytes] = {}
        self.writers: dict[int, asyncio.StreamWriter] = {}
        self.media = [b"\x00\x00\x01\xfc" + b"\x00" * 12]
        self._next_session = 0x46
        self.server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()

    def _offer(self) -> bytes:
        numbers = PRIVATE.public_key().public_numbers()
        body = {
            "Ret": 100,
            "EncryptAlgo": "RSA_V1.5" if self.rsa_offer else "NONE",
            "LoginEncryptionType": {"MD5": self.plain, "RSA": True},
            "NotEncryptMsgID": [*PLAIN_IDS[:-1], str(PLAIN_IDS[-1])],
        }
        if self.rsa_offer:
            body["PublicKey"] = f"{numbers.n:X},{numbers.e:06X}"
        return zero_padded(json.dumps(body).encode(), PRELOGIN_KEY)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        conn = self.connections
        try:
            while True:
                header = await reader.readexactly(HEADER_SIZE)
                _, flag, session, seq, total, _, msgid, length = _HEADER.unpack(header)
                payload = await reader.readexactly(length) if length else b""
                self.raw.append(payload)
                self.received.append((conn, flag, msgid, session))
                out = self._answer(conn, flag, session, total, msgid, payload)
                if out is not None:
                    reply_session, body = out
                    writer.write(build_packet(reply_session, seq, msgid + 1, body, flag=1))
                if msgid == Msg.MONITOR_CLAIM and session in self.keys:
                    self.writers[session] = writer
                if msgid == Msg.MONITOR_START and session in self.writers:
                    target = self.writers[session]
                    for chunk in self.media:
                        target.write(build_packet(session, 0, Msg.MONITOR_DATA, chunk))
                    await target.drain()
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        finally:
            # the server waits for every transport on stop, closed by both ends
            writer.close()

    def _answer(self, conn, flag, session, total, msgid, payload):
        if msgid == Msg.MONITOR_CLAIM and session == 0x1869F and total == 0x63:
            self.key_requests += 1
            return 0x10C8DF, self._offer()
        if msgid == Msg.LOGIN:
            request = json.loads(payload.rstrip(b"\x00").rstrip(b"\n"))
            if "CommunicateKey" not in request:
                self.plain_logins += 1
                if not self.plain:
                    return 0, encode_json_payload({"Ret": 124, "SessionID": "0x0"})
                ok = request["PassWord"] == sofia_hash(PASSWORD)
                return 0x51, encode_json_payload(
                    {"Ret": 100 if ok else 203, "SessionID": "0x00000051", "AliveInterval": 21}
                )
            ok = (
                rsa_decrypt(request["UserName"]) == "admin"
                and rsa_decrypt(request["PassWord"]) == sofia_hash(PASSWORD)
            )
            if not ok:
                return 0, encode_json_payload({"Ret": 203, "SessionID": "0x0"})
            sid = self._next_session
            self._next_session += 1
            self.keys[sid] = rsa_decrypt(request["CommunicateKey"]).encode()
            return sid, encode_json_payload(
                {"Ret": 100, "SessionID": f"0x{sid:08X}", "AliveInterval": 21,
                 "DataUseAES": False}
            )
        key = self.keys.get(session)
        if key is None:
            # a plain session
            request = json.loads(payload[:-2]) if payload else {}
            name = request.get("Name", "")
            return session, encode_json_payload(
                {"Ret": 100, "Name": name, name: {"echo": name}, "SessionID": "0x51"}
            )
        if msgid in PLAIN_IDS:
            return session, encode_json_payload({"Ret": 100, "SessionID": f"0x{session:08X}"})
        try:
            request = json.loads(aes_decrypt(payload, key).rstrip(b"\x00\n"))
        except (ProtocolError, ValueError):
            body = {"Ret": 102, "Name": "", "SessionID": f"0x{session:08X}"}
            return session, zero_padded(json.dumps(body).encode(), key)
        name = request.get("Name", "")
        if name == "Garbage":
            return session, b"!!not base64!!\x00"
        body = {"Ret": 100, "Name": name, name: {"echo": name}, "SessionID": f"0x{session:X}"}
        return session, zero_padded(json.dumps(body).encode(), key)


@pytest.fixture(autouse=True)
def _forget_recorders():
    auth._rsa_only.clear()  # noqa: SLF001
    auth._preferred.clear()  # noqa: SLF001
    yield
    auth._rsa_only.clear()  # noqa: SLF001
    auth._preferred.clear()  # noqa: SLF001


async def _recorder(**kwargs) -> Recorder:
    recorder = Recorder(**kwargs)
    await recorder.start()
    return recorder


def _client(recorder: Recorder, password: str = PASSWORD) -> XmeyeClient:
    return XmeyeClient(
        "127.0.0.1", port=recorder.port, password=password, timeout=2.0, keepalive=False
    )


# ----------------------------------------------------------------------
# Logging in
# ----------------------------------------------------------------------


async def test_a_plain_recorder_never_sees_the_rsa_path() -> None:
    recorder = await _recorder(plain=True)
    try:
        async with _client(recorder) as dvr:
            assert not dvr.encrypted
            assert await dvr.get_config("General.General") == {"echo": "General.General"}
        assert recorder.key_requests == 0
        assert recorder.connections == 1
        assert all(flag == 0 for _, flag, _, _ in recorder.received)
    finally:
        await recorder.stop()


async def test_ret_124_turns_into_an_rsa_login_that_talks_aes() -> None:
    recorder = await _recorder(plain=False)
    try:
        async with _client(recorder) as dvr:
            assert dvr.encrypted
            assert dvr.session_id == "0x00000046"
            # the recorder refuses anything plain, so an answer proves both ways work
            assert await dvr.get_config("General.General") == {"echo": "General.General"}
        assert recorder.plain_logins == 1
        assert recorder.key_requests == 1
        # the refused login's connection is not reused for the key request
        assert recorder.connections == 2
    finally:
        await recorder.stop()


async def test_the_password_never_travels_readable() -> None:
    recorder = await _recorder(plain=False)
    auth._rsa_only.add(("127.0.0.1", recorder.port))  # noqa: SLF001
    try:
        async with _client(recorder) as dvr:
            await dvr.get_config("General.General")
        wire = b"".join(recorder.raw)
        assert sofia_hash(PASSWORD).encode() not in wire
        assert PASSWORD.encode() not in wire
        assert b'"admin"' not in wire
    finally:
        await recorder.stop()


async def test_the_recorder_is_remembered_and_not_refused_again() -> None:
    recorder = await _recorder(plain=False)
    try:
        for _ in range(3):
            async with _client(recorder) as dvr:
                assert dvr.encrypted
        assert recorder.plain_logins == 1
        assert auth.needs_rsa("127.0.0.1", recorder.port)
    finally:
        await recorder.stop()


async def test_a_wrong_password_is_a_login_failure() -> None:
    recorder = await _recorder(plain=False)
    try:
        with pytest.raises(LoginFailed, match="203"):
            async with _client(recorder, password="wrong"):
                pass
        # a bad password says nothing about which login the recorder wants
        assert auth.needs_rsa("127.0.0.1", recorder.port)
    finally:
        await recorder.stop()


async def test_no_key_on_offer_is_reported_and_forgotten() -> None:
    recorder = await _recorder(plain=False, rsa_offer=False)
    try:
        with pytest.raises(ProtocolError, match="no usable RSA key"):
            await _client(recorder).login()
        assert not auth.needs_rsa("127.0.0.1", recorder.port)
    finally:
        await asyncio.wait_for(recorder.stop(), 2)


async def test_keepalive_and_logout_are_encrypted() -> None:
    recorder = await _recorder(plain=False)
    try:
        dvr = _client(recorder)
        await dvr.login()
        await dvr._conn.request_json(  # noqa: SLF001
            Msg.KEEPALIVE, {"Name": "KeepAlive", "SessionID": dvr.session_id}
        )
        await dvr.close()
        await asyncio.sleep(0.05)
        sent = {msgid: flag for _, flag, msgid, _ in recorder.received}
        assert sent[Msg.KEEPALIVE] == 1 and sent[Msg.LOGOUT] == 1
        assert not is_plain_json(recorder.raw[-1])  # the logout itself
    finally:
        await recorder.stop()


async def test_an_undecryptable_reply_fails_one_request_only() -> None:
    recorder = await _recorder(plain=False)
    try:
        async with _client(recorder) as dvr:
            with pytest.raises(ProtocolError):
                await dvr.get_config("Garbage")
            # the reader survived: the next request is answered on the same socket
            assert await dvr.get_config("General.General") == {"echo": "General.General"}
            assert dvr.reconnects == 0
    finally:
        await recorder.stop()


async def test_closing_drops_the_session_key() -> None:
    recorder = await _recorder(plain=True)
    try:
        conn = DvripConnection("127.0.0.1", port=recorder.port, timeout=1.0)
        await conn.connect()
        conn.cipher = SessionCipher(b"0123456789abcdef", frozenset())
        assert conn.encrypted
        await conn.close()
        assert conn.cipher is None
    finally:
        await recorder.stop()


async def test_a_login_that_raises_leaves_no_socket_behind() -> None:
    recorder = await _recorder(plain=False, rsa_offer=False)
    try:
        client = _client(recorder)
        with pytest.raises(ProtocolError):
            await client.login()
        assert not client.connected
        stream = LiveStream("127.0.0.1", port=recorder.port, password=PASSWORD)
        with pytest.raises(ProtocolError):
            await stream.start()
        assert not stream._conn.connected  # noqa: SLF001
    finally:
        await asyncio.wait_for(recorder.stop(), 2)


# ----------------------------------------------------------------------
# Trying both ways in, and choosing one
# ----------------------------------------------------------------------


async def _check(recorder: Recorder, password: str = PASSWORD):
    return await auth.check_logins(
        "127.0.0.1", "admin", password, port=recorder.port, timeout=2.0
    )


async def test_a_recorder_that_takes_both_passes_both() -> None:
    recorder = await _recorder(plain=True)
    try:
        checks = await _check(recorder)
        assert checks["plain"].ok and checks["rsa"].ok
        assert checks["rsa"].seconds > 0
        # a check is a login *and* a command answered in the session
        sysinfo = [r for r in recorder.received if r[2] == Msg.SYSINFO]
        assert len(sysinfo) == 2
    finally:
        await asyncio.wait_for(recorder.stop(), 2)


async def test_an_rsa_only_recorder_fails_plain_with_its_reason() -> None:
    recorder = await _recorder(plain=False)
    try:
        checks = await _check(recorder)
        assert checks["rsa"].ok
        assert not checks["plain"].ok
        assert checks["plain"].ret == 124
        assert "124" in checks["plain"].error
        # checking must not teach the automatic login anything
        assert not auth.needs_rsa("127.0.0.1", recorder.port)
    finally:
        await asyncio.wait_for(recorder.stop(), 2)


async def test_an_old_recorder_fails_rsa_with_its_reason() -> None:
    recorder = await _recorder(plain=True, rsa_offer=False)
    try:
        checks = await _check(recorder)
        assert checks["plain"].ok
        assert not checks["rsa"].ok and not checks["rsa"].skipped
        assert "no usable RSA key" in checks["rsa"].error
    finally:
        await asyncio.wait_for(recorder.stop(), 2)


async def test_a_wrong_password_costs_one_login_not_two() -> None:
    recorder = await _recorder(plain=True)
    try:
        checks = await _check(recorder, password="wrong")
        assert checks["plain"].ret == 203 and not checks["plain"].ok
        assert checks["rsa"].skipped and not checks["rsa"].ok
        assert sum(1 for r in recorder.received if r[2] == Msg.LOGIN) == 1
        assert recorder.key_requests == 0
    finally:
        await asyncio.wait_for(recorder.stop(), 2)


async def test_nothing_listening_fails_both_without_raising() -> None:
    recorder = await _recorder(plain=True)
    port = recorder.port
    await recorder.stop()
    checks = await auth.check_logins("127.0.0.1", "admin", PASSWORD, port=port, timeout=1.0)
    assert not checks["plain"].ok and checks["plain"].ret is None
    assert not checks["rsa"].ok


async def test_a_chosen_way_is_used_by_every_connection() -> None:
    recorder = await _recorder(plain=True)
    try:
        auth.prefer("127.0.0.1", recorder.port, "rsa")
        async with _client(recorder) as dvr:
            assert dvr.encrypted
        stream = LiveStream("127.0.0.1", port=recorder.port, password=PASSWORD)
        await stream.start()
        assert stream._data is not None  # noqa: SLF001 - an RSA session's media layout
        await stream.close()
        assert recorder.plain_logins == 0

        auth.prefer("127.0.0.1", recorder.port, "plain")
        async with _client(recorder) as dvr:
            assert not dvr.encrypted
    finally:
        auth.prefer("127.0.0.1", recorder.port, None)
        await asyncio.wait_for(recorder.stop(), 2)


async def test_a_chosen_plain_login_does_not_fall_back() -> None:
    """Chosen means chosen: a refused plain login is a failure, not a hint."""
    recorder = await _recorder(plain=False)
    try:
        client = XmeyeClient(
            "127.0.0.1", port=recorder.port, password=PASSWORD, keepalive=False,
            login_method="plain",
        )
        with pytest.raises(LoginFailed, match="124"):
            await client.login()
        assert recorder.key_requests == 0
    finally:
        await asyncio.wait_for(recorder.stop(), 2)


def test_an_unknown_way_is_refused() -> None:
    with pytest.raises(ValueError):
        auth.prefer("127.0.0.1", 34567, "telnet")


# ----------------------------------------------------------------------
# Media
# ----------------------------------------------------------------------


async def test_rsa_video_runs_on_a_data_connection_with_the_session() -> None:
    recorder = await _recorder(plain=False)
    auth._rsa_only.add(("127.0.0.1", recorder.port))  # noqa: SLF001
    try:
        stream = LiveStream("127.0.0.1", port=recorder.port, password=PASSWORD, channel=0)
        await stream.start()
        try:
            packet = await stream._media.next_media(2.0)  # noqa: SLF001
            assert packet is not None and packet.msgid == Msg.MONITOR_DATA
        finally:
            await stream.close()
        claims = [r for r in recorder.received if r[2] == Msg.MONITOR_CLAIM and r[3] == 0x46]
        starts = [r for r in recorder.received if r[2] == Msg.MONITOR_START]
        login_conn = next(c for c, _, m, s in recorder.received if m == Msg.LOGIN)
        assert claims and claims[0][0] != login_conn
        assert starts and starts[0][0] == login_conn and starts[0][1] == 1
        assert stream._data is None  # noqa: SLF001
        assert stream._keepalive_task is None  # noqa: SLF001
    finally:
        await recorder.stop()


async def test_plain_video_keeps_its_single_connection() -> None:
    recorder = await _recorder(plain=True)
    try:
        stream = LiveStream("127.0.0.1", port=recorder.port, password=PASSWORD, channel=0)
        await stream.start()
        try:
            assert stream._data is None  # noqa: SLF001
            assert stream._keepalive_task is None  # noqa: SLF001
        finally:
            await stream.close()
        assert recorder.connections == 1
    finally:
        await recorder.stop()
