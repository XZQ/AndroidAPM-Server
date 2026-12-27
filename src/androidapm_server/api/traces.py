"""Investigator-only manual Trace statistics within immutable credential scope."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from androidapm_server.api.middleware import no_store
from androidapm_server.api.query import (
    _audit,
    _optional_identifier,
    _reject_scope_parameters,
    _validate_limit,
    _validate_window,
)
from androidapm_server.config import Settings, get_settings
from androidapm_server.constants import MAX_IDENTIFIER_BYTES
from androidapm_server.db.query import list_trace_linked_events
from androidapm_server.db.session import get_session
from androidapm_server.errors import ApiError
from androidapm_server.query import QueryWindow, event_summary, scope_for
from androidapm_server.query_auth import require_investigator
from androidapm_server.trace_context import valid_trace_id
from androidapm_server.tracing import (
    MAX_TRACE_ASSOCIATED_EVENTS,
    MAX_TRACE_DETAIL_SPANS,
    TraceDetailResponse,
    TraceListResponse,
    build_trace_list,
    load_spans,
    summarize_trace,
)
from androidapm_server.web_auth import authenticate_query_request

router = APIRouter(prefix="/v1/query", tags=["traces"])


@router.get("/traces", response_model=TraceListResponse)
async def get_traces(
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    from_ms: Annotated[int, Query(alias="fromMs")],
    to_ms: Annotated[int, Query(alias="toMs")],
    release_version: Annotated[str | None, Query(alias="releaseVersion")] = None,
    limit: int = 50,
) -> TraceListResponse:
    """List traces without exposing arbitrary attribute values or assuming total coverage."""
    _reject_scope_parameters(request)
    principal = await authenticate_query_request(session, request, settings)
    require_investigator(principal)
    _validate_window(from_ms, to_ms, settings)
    _validate_limit(limit, settings)
    release_version = _optional_identifier(release_version, "releaseVersion", MAX_IDENTIFIER_BYTES)
    spans, invalid, expired = await load_spans(
        session, principal, settings, from_ms, to_ms, release_version
    )
    result = build_trace_list(
        spans, invalid, principal, request.state.request_id, from_ms, to_ms, limit, expired
    )
    # Free-form span names are L1 evidence: audit the read like event metadata reads.
    session.add(
        _audit(
            principal,
            request.state.request_id,
            "query.trace.list",
            "trace_page",
            None,
            "success",
            {
                "from_ms": from_ms,
                "to_ms": to_ms,
                "release_version": release_version,
                "returned_count": len(result.items),
            },
        )
    )
    await session.commit()
    no_store(response)
    return result


@router.get("/traces/{trace_id}", response_model=TraceDetailResponse)
async def get_trace_detail(
    trace_id: str,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    from_ms: Annotated[int, Query(alias="fromMs")],
    to_ms: Annotated[int, Query(alias="toMs")],
    release_version: Annotated[str | None, Query(alias="releaseVersion")] = None,
) -> TraceDetailResponse:
    """Read only observed span edges; missing timing and parents stay explicitly unavailable."""
    _reject_scope_parameters(request)
    principal = await authenticate_query_request(session, request, settings)
    require_investigator(principal)
    _validate_window(from_ms, to_ms, settings)
    canonical = valid_trace_id(trace_id)
    if canonical is None:
        raise ApiError(400, "invalid_trace_id", "Trace ID must be nonzero 128-bit hexadecimal")
    release_version = _optional_identifier(release_version, "releaseVersion", MAX_IDENTIFIER_BYTES)
    spans, _, _ = await load_spans(
        session,
        principal,
        settings,
        from_ms,
        to_ms,
        release_version,
        canonical,
        max_rows=min(settings.query_max_rows, MAX_TRACE_DETAIL_SPANS),
    )
    if not spans:
        session.add(
            _audit(
                principal,
                request.state.request_id,
                "query.trace.read",
                "trace",
                canonical,
                "not_found",
                {},
            )
        )
        await session.commit()
        raise ApiError(404, "trace_not_found", "Trace is not visible in this scope and window")
    # Non-span events declaring the same trace identity are L1 evidence, like the spans themselves.
    associated, associated_truncated = await list_trace_linked_events(
        session,
        principal,
        from_ms,
        to_ms,
        release_version,
        canonical,
        MAX_TRACE_ASSOCIATED_EVENTS,
        max_scan_rows=settings.query_max_rows,
    )
    session.add(
        _audit(
            principal,
            request.state.request_id,
            "query.trace.read",
            "trace",
            canonical,
            "success",
            {
                "from_ms": from_ms,
                "to_ms": to_ms,
                "release_version": release_version,
                "span_count": len(spans),
                "associated_event_count": len(associated),
            },
        )
    )
    await session.commit()
    no_store(response)
    summary = summarize_trace(canonical, spans)
    return TraceDetailResponse(
        request_id=request.state.request_id,
        scope=scope_for(principal),
        window=QueryWindow(from_ms=from_ms, to_ms=to_ms),
        summary=summary,
        spans=sorted(
            spans, key=lambda span: (span.start_ms or span.occurrence_timestamp_ms, span.event_id)
        ),
        associated_events=[event_summary(event) for event in associated],
        associated_events_truncated=associated_truncated,
    )
