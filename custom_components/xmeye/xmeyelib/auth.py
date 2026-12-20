"""Logging in: the plain Sofia login, and the RSA login of newer firmware.

The plain login goes first, because almost every recorder takes it. A recorder
that refuses it with ``Ret 124`` gets the RSA login, and is remembered: later
connections to it (each live view is one) go straight to RSA instead of being
refused first every time.

The RSA exchange, as the official SDK does it and as checked on a real
recorder:

1. ``OPMonitor`` claim with the fixed session ``0x1869F``, the encrypted flag
   and 0x63 in the "packets" byte. The recorder answers, AES-encrypted under
   :data:`~xmeye.crypto.PRELOGIN_KEY`, with ``EncryptAlgo`` (``RSA_V1.5``), its
   public key and the list of messages it keeps in the clear.
2. Login with the user name, the Sofia hash and a fresh communicate key, each
   RSA-encrypted, under session 0.
3. Everything after that is AES under the communicate key. The recorder says
   ``DataUseAES: false`` in its answer and encrypts anyway, and refuses plain
   requests with ``Ret 102``, so the session is treated as encrypted whenever a
   key was handed over.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from .const import DEFAULT_PORT, OK_CODES, Msg, Ret
from .crypto import (
    PRELOGIN_KEY,
    SessionCipher,
    aes_decrypt,
    is_plain_json,
    new_communicate_key,
    parse_msgids,
    rsa_encrypt_hex,
)
from .exceptions import CommandFailed, ProtocolError, XmeyeError
from .protocol import ANY_MESSAGE, DvripConnection, login_payload, sofia_hash

_LOGGER = logging.getLogger(__name__)

#: The claim that asks for the public key, as the official app sends it.
_KEY_REQUEST_SESSION = 0x0001869F
_KEY_REQUEST_TOTAL = 0x63
_KEY_REQUEST = {
    "Name": "OPMonitor",
    "OPMonitor": {
        "Action": "Claim",
        "Parameter": {
            "Channel": 0,
            "CombinMode": "CONNECT_ALL",
            "StreamType": "Main",
            "TransMode": "TCP",
        },
    },
    "SessionID": "0x000001869f",
}

#: Messages that stay in the clear when the recorder does not say which do.
#: The list one NBD8008R-U gives; login, media and the claims are what matters.
_DEFAULT_PLAIN = frozenset(
    {1000, 1001, 1008, 1009, 1010, 1011, 1050, 1054, 1412, 1413, 1414, 1422, 1424,
     1425, 1426, 1432, 1433, 1434, 1435, 1449, 1522, 1540, 1543, 1545, 1572, 1576,
     1580, 1582, 1601, 1645, 1650, 1651, 1660, 1661, 1667, 1668, 2062, 2063, 2120,
     2140, 2264, 2506, 3502, 3503, 3505}
)

#: The two ways in.
PLAIN = "plain"
RSA = "rsa"
METHODS = (PLAIN, RSA)

#: Recorders known to refuse the plain login, by (host, port).
_rsa_only: set[tuple[str, int]] = set()
#: A way in chosen for a recorder, which every connection to it then uses.
_preferred: dict[tuple[str, int], str] = {}


def needs_rsa(host: str, port: int) -> bool:
    """Whether this recorder is known to want the RSA login."""
    return (host, port) in _rsa_only


def prefer(host: str, port: int, method: str | None) -> None:
    """Use one way in for every connection to this recorder; ``None`` for automatic.

    A setting for the recorder rather than for each connection, because a live
    view, a snapshot and a download each open their own and should all agree.
    """
    if method is None:
        _preferred.pop((host, port), None)
    elif method in METHODS:
        _preferred[(host, port)] = method
    else:
        raise ValueError(f"Unknown login method: {method}")


async def login(
    conn: DvripConnection, username: str, password: str, *, method: str | None = None
) -> dict[str, Any]:
    """Log in on an open connection and return the recorder's answer.

    The answer is returned whatever its ``Ret``; judging it is the caller's
    business, as it was before there was more than one way in.

    ``method`` forces a way in; without it the one set with :func:`prefer` is
    used, and without that the plain login goes first. A recorder that refuses
    it is asked again with RSA on a fresh connection, because the firmware's
    state after a refused login is unknown.
    """
    target = (conn.host, conn.port)
    method = method or _preferred.get(target)
    if method == PLAIN:
        return await conn.request_json(Msg.LOGIN, login_payload(username, password))
    if method == RSA:
        return await _rsa_login(conn, username, password)

    if target not in _rsa_only:
        reply = await conn.request_json(Msg.LOGIN, login_payload(username, password))
        if reply.get("Ret") != Ret.ALGORITHM_ERROR:
            return reply
        _LOGGER.info(
            "%s refused the plain login (Ret 124); logging in with RSA from now on",
            conn.host,
        )
        _rsa_only.add(target)
        await conn.close()
        await conn.connect()
    try:
        return await _rsa_login(conn, username, password)
    except ProtocolError:
        # it may have had a firmware change; let the next attempt try plain again
        _rsa_only.discard(target)
        raise


@dataclass(frozen=True, slots=True)
class LoginCheck:
    """How one way in fared against a recorder."""

    method: str
    ok: bool
    #: The recorder's answer code, when it got as far as answering the login.
    ret: int | None = None
    #: Why it did not work, in words; empty when it did.
    error: str = ""
    #: Login and one command, end to end.
    seconds: float = 0.0
    #: Not attempted, because the other way already showed the credentials wrong.
    skipped: bool = False


async def check_logins(
    host: str,
    username: str,
    password: str,
    *,
    port: int = DEFAULT_PORT,
    timeout: float = 5.0,
) -> dict[str, LoginCheck]:
    """Try each way in on a connection of its own, and say which work.

    "Works" means more than an accepted login: a command is sent in the session
    and must be answered, which is what proves the AES of an RSA session. The
    plain login goes first; when it is refused for the credentials themselves
    the RSA one is not tried, so a mistyped password costs one failed login
    rather than two on a recorder that locks accounts.
    """
    results: dict[str, LoginCheck] = {}
    for method in METHODS:
        first = results.get(PLAIN)
        if (
            method == RSA
            and first is not None
            and first.ret is not None
            and first.ret not in OK_CODES
            and first.ret != Ret.ALGORITHM_ERROR
        ):
            results[RSA] = LoginCheck(
                RSA, False, error="Not tried: the recorder refused the credentials", skipped=True
            )
            continue
        results[method] = await _check_one(host, port, username, password, method, timeout)
    return results


async def _check_one(
    host: str, port: int, username: str, password: str, method: str, timeout: float
) -> LoginCheck:
    conn = DvripConnection(host=host, port=port, timeout=timeout)
    started = time.monotonic()
    ret: int | None = None
    try:
        await conn.connect()
        reply = await login(conn, username, password, method=method)
        ret = reply.get("Ret")
        if ret not in OK_CODES:
            return LoginCheck(method, False, ret, str(CommandFailed(ret or 0, "Login", reply)))
        session = f"0x{conn.session:08X}"
        answer = await conn.request_json(
            Msg.SYSINFO, {"Name": "SystemInfo", "SessionID": session}
        )
        if answer.get("Ret") not in OK_CODES:
            failed = CommandFailed(answer.get("Ret", 0), "SystemInfo", answer)
            return LoginCheck(method, False, ret, f"Logged in, but a command failed: {failed}")
        try:
            await conn.send(Msg.LOGOUT, {"Name": "", "SessionID": session})
        except XmeyeError:
            pass
        return LoginCheck(method, True, ret, seconds=time.monotonic() - started)
    except XmeyeError as err:
        return LoginCheck(method, False, ret, str(err) or type(err).__name__)
    finally:
        await conn.close()


async def _request_key(conn: DvripConnection) -> dict[str, Any]:
    conn.session = _KEY_REQUEST_SESSION
    packet = await conn.request(
        Msg.MONITOR_CLAIM,
        _KEY_REQUEST,
        expect=ANY_MESSAGE,
        total=_KEY_REQUEST_TOTAL,
    )
    payload = packet.payload
    if not is_plain_json(payload):
        payload = aes_decrypt(payload, PRELOGIN_KEY)
    try:
        answer = json.loads(payload.rstrip(b"\x00").rstrip(b"\n").decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise ProtocolError("The answer to the key request is not JSON") from err
    if not isinstance(answer, dict):
        raise ProtocolError("The answer to the key request is not a JSON object")
    return answer


async def _rsa_login(conn: DvripConnection, username: str, password: str) -> dict[str, Any]:
    offer = await _request_key(conn)
    algorithm = str(offer.get("EncryptAlgo") or "")
    public_key = offer.get("PublicKey")
    if algorithm.upper() != "RSA_V1.5" or not isinstance(public_key, str) or not public_key:
        # Without a key there is nothing to try; say what the recorder offered,
        # which is what a bug report needs.
        offered = {k: v for k, v in offer.items() if k not in ("PublicKey", "NotEncryptMsgID")}
        message = f"{conn.host} refused the plain login and offers no usable RSA key: {offered}"
        _LOGGER.warning(message)
        raise ProtocolError(message)

    key = new_communicate_key()
    payload = {
        "EncryptType": "MD5",
        "LoginType": "DVRIP-Web",
        "UserName": rsa_encrypt_hex(public_key, username),
        "PassWord": rsa_encrypt_hex(public_key, sofia_hash(password)),
        "CommunicateKey": rsa_encrypt_hex(public_key, key),
    }
    plain = parse_msgids(offer.get("NotEncryptMsgID")) or _DEFAULT_PLAIN
    # Armed before the login goes out, so that an encrypted answer is read too.
    # The login itself always travels as built: its fields are already RSA.
    conn.cipher = SessionCipher(key.encode("ascii"), plain | {Msg.LOGIN, Msg.LOGIN_RSP})
    conn.session = 0
    reply = await conn.request_json(Msg.LOGIN, payload)
    if reply.get("Ret") not in OK_CODES:
        conn.cipher = None
        return reply
    session = reply.get("SessionID")
    if isinstance(session, str):
        try:
            conn.session = int(session, 16)
        except ValueError:
            pass
    _LOGGER.debug("Logged in to %s with RSA, session 0x%08X", conn.host, conn.session)
    return reply


def forget(host: str, port: int) -> None:
    """Drop what is known and chosen about a recorder's login."""
    _rsa_only.discard((host, port))
    _preferred.pop((host, port), None)


__all__ = [
    "METHODS",
    "PLAIN",
    "RSA",
    "LoginCheck",
    "check_logins",
    "forget",
    "login",
    "needs_rsa",
    "prefer",
]
