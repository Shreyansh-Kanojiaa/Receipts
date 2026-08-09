"""Ed25519 key material: generate, persist, identify, encode.

The private key belongs to whoever observes the event — the MCP proxy, running on the
agent's host. The backend never holds one (except the loudly-labelled demo key), which
is the entire point: a store that cannot sign cannot forge.

v1 key storage is a PEM file on disk with 0600. That is honest for a single host and
deliberately not more: OS keychain / TPM / KMS / SPIFFE all slot in behind
``load_or_create`` later without changing a caller.
"""
import base64
import hashlib
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


def generate_keypair() -> tuple[Ed25519PrivateKey, Ed25519PublicKey]:
    private = Ed25519PrivateKey.generate()
    return private, private.public_key()


def public_bytes(public_key: Ed25519PublicKey) -> bytes:
    return public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


def key_id(public_key: Ed25519PublicKey) -> str:
    """A short, stable name for a key: first 16 hex of sha256 over its raw bytes.

    Derived from the key rather than assigned, so two parties naming the same key
    always agree and a key_id can never be pointed at different material later.
    """
    return hashlib.sha256(public_bytes(public_key)).hexdigest()[:16]


def encode_public(public_key: Ed25519PublicKey) -> str:
    """Base64 (RFC 4648 §4, padded) of the raw 32-byte public key."""
    return base64.b64encode(public_bytes(public_key)).decode("ascii")


def decode_public(encoded: str) -> Ed25519PublicKey:
    return Ed25519PublicKey.from_public_bytes(base64.b64decode(encoded, validate=True))


def load_or_create(path: str | Path) -> tuple[Ed25519PrivateKey, str]:
    """Load the signing key at ``path``, generating one on first run.

    Returns ``(private_key, key_id)``. The file is unencrypted PKCS#8 PEM at 0600 in a
    0700 directory — a passphrase would have to live somewhere on the same host to be
    usable unattended, so it would buy nothing here. The threat model says so plainly.
    """
    p = Path(path).expanduser()
    if p.exists():
        private = serialization.load_pem_private_key(p.read_bytes(), password=None)
        if not isinstance(private, Ed25519PrivateKey):
            raise ValueError(f"{p} is not an Ed25519 private key")
        return private, key_id(private.public_key())

    private, public = generate_keypair()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # O_EXCL + mode 0600 at creation: the key is never briefly world-readable, and two
    # processes racing to first-run will not both think they own the key.
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(
            private.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
    return private, key_id(public)
