"""Signed license tokens: base64url(payload JSON) + "." + base64url(Ed25519 signature).

Only the license server holds the private key. The app ships with the public key, so it can
check a token offline but can never make or extend one.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from typing import Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


class TokenError(Exception):
    pass


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_keypair() -> Tuple[str, str]:
    """(private_key_b64, public_key_b64) — raw 32-byte Ed25519 keys."""
    key = Ed25519PrivateKey.generate()
    priv = key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return _b64e(priv), _b64e(pub)


def sign(payload: dict, private_key_b64: str) -> str:
    key = Ed25519PrivateKey.from_private_bytes(_b64d(private_key_b64))
    body = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return body + "." + _b64e(key.sign(body.encode("ascii")))


def password_verifier(username: str, password: str, hardware_id: str) -> str:
    """Offline-login check value: the server signs it into the login token (so it cannot be swapped);
    the app recomputes it from the typed password when the server is unreachable."""
    salt = f"hammer-offline-v1:{username.lower()}:{hardware_id}".encode("utf-8")
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()


def key_verifier(password: str, salt: str) -> str:
    """License-key check value: not tied to a computer, so a key works on the client's first computer."""
    return hashlib.scrypt(password.encode("utf-8"), salt=f"hammer-key-v1:{salt}".encode("utf-8"),
                          n=2 ** 14, r=8, p=1, dklen=32).hex()


def verify(token: str, public_key_b64: str, *, now: Optional[float] = None, check_expiry: bool = True) -> dict:
    """Payload of a genuine token; TokenError if forged, malformed or (check_expiry) expired."""
    if not public_key_b64:
        raise TokenError("no license public key configured")
    try:
        body, sig = str(token).split(".", 1)
        Ed25519PublicKey.from_public_bytes(_b64d(public_key_b64)).verify(_b64d(sig), body.encode("ascii"))
        payload = json.loads(_b64d(body))
    except InvalidSignature as exc:
        raise TokenError("license signature is not valid") from exc
    except Exception as exc:
        raise TokenError("license token is malformed") from exc
    if not isinstance(payload, dict):
        raise TokenError("license token is malformed")
    if check_expiry and float(payload.get("exp", 0)) <= (time.time() if now is None else now):
        raise TokenError("license token expired")
    return payload
