"""Canonical unpadded base64url components for signed cursors and Web sessions."""

from __future__ import annotations

import base64


def b64url_encode(value: bytes) -> str:
    """Encode bytes without padding for URL-safe token transport."""
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def b64url_decode(value: str, max_bytes: int | None = None) -> bytes:
    """Decode one canonical unpadded base64url component, rejecting re-encoding drift."""
    if max_bytes is not None and len(value) > max_bytes:
        raise ValueError("encoded token component is oversized")
    decoded = base64.b64decode(
        value + "=" * (-len(value) % 4),
        altchars=b"-_",
        validate=True,
    )
    if b64url_encode(decoded) != value:
        raise ValueError("token component is not canonical base64url")
    return decoded