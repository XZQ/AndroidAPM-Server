"""Validated manual Trace identity links shared by span and event projections."""

from __future__ import annotations

import re

TRACE_ID_PATTERN = re.compile(r"^[0-9a-fA-F]{32}$")
SPAN_ID_PATTERN = re.compile(r"^[0-9a-fA-F]{16}$")


def valid_trace_id(value: object) -> str | None:
    """Validate nonzero W3C 128-bit hexadecimal identity."""
    if isinstance(value, str) and TRACE_ID_PATTERN.fullmatch(value) and int(value, 16):
        return value.lower()
    return None


def valid_span_id(value: object) -> str | None:
    """Validate nonzero W3C 64-bit hexadecimal identity."""
    if isinstance(value, str) and SPAN_ID_PATTERN.fullmatch(value) and int(value, 16):
        return value.lower()
    return None


def trace_link(fields: object) -> tuple[str | None, str | None]:
    """Read the client-declared trace/span identity of an event; never infer a link."""
    if not isinstance(fields, dict):
        return None, None
    return valid_trace_id(fields.get("traceId")), valid_span_id(fields.get("spanId"))
