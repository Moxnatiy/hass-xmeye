"""The encryption behind the RSA login of newer firmware.

Recorders that answer the plain login with ``Ret 124`` (wrong encryption
algorithm) want the credentials RSA-encrypted, and after such a login they
encrypt the conversation with AES. Everything here was checked against a real
NBD8008R-U, which accepts both logins; see ``docs/protocol.md``.

* Before logging in, the client asks for the recorder's public key with an
  ``OPMonitor`` claim. The answer is AES-encrypted under :data:`PRELOGIN_KEY`,
  a constant compiled into the official SDK (``FunSDK``) and the firmware.
* The user name, the Sofia hash of the password and a random 16-character
  *communicate key* go RSA-encrypted (PKCS#1 v1.5, upper-case hex) in the login.
* From then on every JSON message, except those the recorder lists in
  ``NotEncryptMsgID``, is AES-128-CBC under the communicate key, zero IV,
  base64 text closed by a NUL byte. The recorder pads what it sends with zero
  bytes; it accepts PKCS#7 from the client.

The ``cryptography`` package is needed only for this path, so it is imported
on first use: a recorder that takes the plain login never needs it, and Home
Assistant always has it.
"""

from __future__ import annotations

import base64
import binascii
import secrets
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from .const import SOFIA_HASH_ALPHABET
from .exceptions import ProtocolError, XmeyeError

#: Key of the pre-login exchange. Not a secret: it is the same in every copy of
#: the SDK and the firmware, which is why the RSA step exists at all.
PRELOGIN_KEY = b"dashoiahfarqdasr"

_IV = bytes(16)
_BLOCK = 16


def _primitives() -> SimpleNamespace:
    try:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.asymmetric import padding as asymmetric
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as err:  # pragma: no cover - always present in Home Assistant
        raise XmeyeError(
            "This recorder needs the RSA login, which needs the 'cryptography' "
            "package: pip install 'xmeye[rsa]'"
        ) from err
    return SimpleNamespace(
        padding=padding,
        asymmetric=asymmetric,
        rsa=rsa,
        Cipher=Cipher,
        algorithms=algorithms,
        modes=modes,
    )


def new_communicate_key() -> str:
    """A fresh session key, in the alphabet the official SDK draws it from."""
    return "".join(secrets.choice(SOFIA_HASH_ALPHABET) for _ in range(16))


def aes_encrypt(plain: bytes, key: bytes) -> bytes:
    """Encrypt and base64-encode one message body."""
    p = _primitives()
    padder = p.padding.PKCS7(128).padder()
    padded = padder.update(plain) + padder.finalize()
    encryptor = p.Cipher(p.algorithms.AES(key), p.modes.CBC(_IV)).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize())


def aes_decrypt(payload: bytes, key: bytes) -> bytes:
    """Decode and decrypt one message body, removing whichever padding it has.

    The recorder pads with zero bytes, the client with PKCS#7. The two cannot be
    confused: zero padding always ends in a zero byte, PKCS#7 never does.
    Anything that is not base64 of whole blocks is refused rather than guessed
    at, so garbage cannot pass for a decrypted reply.
    """
    try:
        data = base64.b64decode(payload.strip(b"\x00\r\n\t "), validate=True)
    except (binascii.Error, ValueError) as err:
        raise ProtocolError("Encrypted message is not base64") from err
    if not data or len(data) % _BLOCK:
        raise ProtocolError(f"Encrypted message is {len(data)} bytes, not whole AES blocks")
    p = _primitives()
    decryptor = p.Cipher(p.algorithms.AES(key), p.modes.CBC(_IV)).decryptor()
    plain = decryptor.update(data) + decryptor.finalize()
    last = plain[-1]
    if 0 < last <= _BLOCK and plain.endswith(bytes([last]) * last):
        return plain[:-last]
    return plain.rstrip(b"\x00")


def rsa_encrypt_hex(public_key: str, value: str) -> str:
    """Encrypt ``value`` with the recorder's key, given as ``"<N hex>,<E hex>"``."""
    p = _primitives()
    try:
        modulus, exponent = (
            int(part.strip().removeprefix("0x"), 16) for part in public_key.split(",")
        )
        key = p.rsa.RSAPublicNumbers(exponent, modulus).public_key()
        return key.encrypt(value.encode("utf-8"), p.asymmetric.PKCS1v15()).hex().upper()
    except ValueError as err:
        # a malformed key, or a value longer than the key can carry
        raise ProtocolError(f"Cannot RSA-encrypt with the recorder's key: {err}") from err


def parse_msgids(value: Any) -> frozenset[int]:
    """Read ``NotEncryptMsgID``: a list of ids, as numbers or as strings."""
    if not isinstance(value, list):
        return frozenset()
    ids = set()
    for item in value:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            ids.add(item)
        elif isinstance(item, str):
            try:
                ids.add(int(item, 0))
            except ValueError:
                continue
    return frozenset(ids)


@dataclass(frozen=True, slots=True)
class SessionCipher:
    """AES for one logged-in session."""

    key: bytes = field(repr=False)
    #: Messages the recorder exchanges in the clear even in an encrypted session.
    plain: frozenset[int] = frozenset()

    def encrypts(self, msgid: int) -> bool:
        return msgid not in self.plain

    def seal(self, body: bytes) -> bytes:
        """The payload for an encrypted message: base64 text and a NUL."""
        return aes_encrypt(body, self.key) + b"\x00"

    def open(self, payload: bytes) -> bytes:
        return aes_decrypt(payload, self.key)


def is_plain_json(payload: bytes) -> bool:
    """Whether a reply came in the clear.

    Base64 never contains ``{``, so this tells the two apart without knowing
    which messages the firmware chose to leave unencrypted.
    """
    return payload.lstrip(b"\x00\r\n\t ")[:1] in (b"{", b"[", b"")


__all__ = [
    "PRELOGIN_KEY",
    "SessionCipher",
    "aes_decrypt",
    "aes_encrypt",
    "is_plain_json",
    "new_communicate_key",
    "parse_msgids",
    "rsa_encrypt_hex",
]
