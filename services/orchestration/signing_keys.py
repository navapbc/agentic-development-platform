"""Resolve an SSH signing key from an environment value or a file path.

A deployed environment injects each private signing key from the secret store as an
environment value. ssh-keygen signs from a file, so an injected key is written once
per process to a private file, with its public half alongside as ``<path>.pub``. The file
lives in a temporary directory that is removed when the process exits.
"""

from __future__ import annotations

import base64
import hashlib
import os
import struct
import tempfile
import threading
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from scripts.config import Settings

_materialized: dict[str, str] = {}
_key_directories: list[tempfile.TemporaryDirectory[str]] = []
_lock = threading.Lock()


class SigningKeyError(RuntimeError):
    """An injected signing key could not be written or is not a valid private key."""


def review_signing_key_path(settings: Settings) -> str:
    return resolve_signing_key_path(settings.review_signing_key, settings.review_signing_key_path)


def authorship_signing_key_path(settings: Settings) -> str:
    return resolve_signing_key_path(
        settings.authorship_signing_key, settings.authorship_signing_key_path
    )


def resolve_signing_key_path(private_key: str, key_path: str) -> str:
    """Return a file holding the signing key. An injected key takes precedence over a path."""
    if not private_key.strip():
        return key_path
    return materialize_signing_key(private_key)


_OPENSSH_MAGIC = b"openssh-key-v1\0"
# The private fields each key type stores before its comment, as OpenSSH PROTOCOL.key lists.
_PRIVATE_FIELDS = {
    "ssh-ed25519": 2,
    "ssh-rsa": 6,
    "ecdsa-sha2-nistp256": 3,
    "ecdsa-sha2-nistp384": 3,
    "ecdsa-sha2-nistp521": 3,
}


def _strings(data: bytes, offset: int, count: int) -> tuple[list[bytes], int]:
    values = []
    for _ in range(count):
        (length,) = struct.unpack_from(">I", data, offset)
        offset += 4
        values.append(data[offset : offset + length])
        offset += length
    return values, offset


def _comment(pem: bytes) -> str:
    """Return the comment an unencrypted OpenSSH private key stores after its key fields."""
    body = b"".join(line for line in pem.splitlines() if line and not line.startswith(b"-----"))
    data = base64.b64decode(body)
    if not data.startswith(_OPENSSH_MAGIC):
        return ""
    (cipher, _kdf, _options), offset = _strings(data, len(_OPENSSH_MAGIC), 3)
    if cipher != b"none":
        return ""
    offset += 4
    _public, offset = _strings(data, offset, 1)
    (private,), _ = _strings(data, offset, 1)
    (key_type,), position = _strings(private, 8, 1)
    fields = _PRIVATE_FIELDS.get(key_type.decode())
    if fields is None:
        return ""
    _, position = _strings(private, position, fields)
    (comment,), _ = _strings(private, position, 1)
    return comment.decode("utf-8")


def public_key_line(pem: bytes) -> str:
    """Return the public key line `ssh-keygen -y` prints for an OpenSSH private key."""
    key = serialization.load_ssh_private_key(pem, password=None)
    line = (
        key.public_key()
        .public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        .decode()
    )
    comment = _comment(pem)
    return f"{line} {comment}" if comment else line


def public_key_of(key_path: str) -> str:
    """Return the OpenSSH public key line of the private key file."""
    try:
        return public_key_line(Path(key_path).read_bytes())
    except (OSError, ValueError, TypeError, struct.error) as exc:
        raise SigningKeyError(f"{key_path} is not a readable OpenSSH private key") from exc


def materialize_signing_key(private_key: str) -> str:
    content = private_key.strip() + "\n"
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    with _lock:
        cached = _materialized.get(digest)
        if cached is not None and Path(cached).is_file():
            return cached
        holder = tempfile.TemporaryDirectory(prefix="signing-key-")
        try:
            key_file = _write_key_pair(Path(holder.name), content)
        except BaseException:
            holder.cleanup()
            raise
        _key_directories.append(holder)
        _materialized[digest] = str(key_file)
        return str(key_file)


def _write_key_pair(directory: Path, content: str) -> Path:
    key_file = directory / "key"
    descriptor = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(content)
    try:
        derived = public_key_line(content.encode("utf-8"))
    except (ValueError, TypeError, struct.error) as exc:
        raise SigningKeyError(
            "the injected signing key is not a readable OpenSSH private key"
        ) from exc
    (directory / "key.pub").write_text(f"{derived}\n", encoding="utf-8")
    return key_file
