"""Shared UTC normalization for SQLite naive and PostgreSQL aware timestamps."""

from __future__ import annotations

from datetime import UTC, datetime


def as_utc(value: datetime) -> datetime:
    """Treat naive values as UTC and convert aware values to UTC.

    SQLite returns naive UTC datetimes while PostgreSQL returns aware ones; every
    durable timestamp is written in UTC, so both must compare and serialize alike.
    """
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)