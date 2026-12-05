"""Durable inbox to OTLP export worker process."""

from __future__ import annotations

import asyncio
import socket
import time
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import structlog
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from androidapm_server.config import get_settings
from androidapm_server.constants import (
    INBOX_STATUS_PROCESSING,
    SIGNAL_STATE_DELIVERED,
    SIGNAL_STATE_FAILED,
    SIGNAL_STATE_NOT_APPLICABLE,
    SIGNAL_STATE_PENDING,
)
from androidapm_server.db.leases import lease_claim_time, lease_write_time, new_lease_owner
from androidapm_server.db.maintenance import maintain_once
from androidapm_server.db.models import InboxEvent
from androidapm_server.db.session import close_engine, get_session_factory
from androidapm_server.db.worker import claim_batch, mark_delivered, mark_failed
from androidapm_server.logging import configure_logging
from androidapm_server.metrics import EXPORT_EVENTS, EXPORT_REQUEST_SECONDS, WORKER_CYCLE_TIMESTAMP
from androidapm_server.observability import worker_observability
from androidapm_server.otlp import build_logs_request
from androidapm_server.otlp.client import (
    ExportResult,
    OtlpLogsClient,
    OtlpMetricsClient,
    OtlpTracesClient,
)
from androidapm_server.otlp.metrics import build_metrics_request
from androidapm_server.otlp.traces import build_traces_request

logger = structlog.get_logger(__name__)
MAPPING_ERRORS = (KeyError, TypeError, ValueError, OverflowError)


async def export_once(
    client: OtlpLogsClient,
    owner: str,
    metrics_client: OtlpMetricsClient | None = None,
    traces_client: OtlpTracesClient | None = None,
) -> int:
    """Persist signal progress under the lease; finalize only after every required signal."""
    settings = get_settings()
    if not settings.export_enabled:
        return 0
    owner = new_lease_owner(owner)
    factory = get_session_factory()
    async with factory() as session:
        events = await claim_batch(
            session,
            owner,
            settings.worker_batch_size,
            settings.worker_lease_seconds,
        )
        for event in events:
            if not event.export_signal_states_json:
                required = {"logs": SIGNAL_STATE_PENDING}
                if settings.otlp_metrics_enabled:
                    required["metrics"] = SIGNAL_STATE_PENDING
                if settings.otlp_traces_enabled:
                    required["traces"] = SIGNAL_STATE_PENDING
                # Freeze the required signal set in the same durable claim transaction.
                # Turning off a switch cannot discard a previously pending export.
                event.export_signal_states_json = required
        await session.commit()
    if not events:
        return 0

    # A crash after the final attempt's send but before finalize leaves an expired
    # processing row whose re-claim increments attempt_count past the budget. Such
    # rows must be dead-lettered without granting one more OTLP send; the fence can
    # stop a stale owner from recording progress but cannot un-send a request.
    exhausted = [
        event
        for event in events
        if event.attempt_count > settings.worker_max_attempts
        and SIGNAL_STATE_PENDING in event.export_signal_states_json.values()
    ]
    completed_exhausted = 0
    if exhausted:
        async with factory() as session:
            for event in exhausted:
                completed_exhausted += await mark_failed(
                    session,
                    owner,
                    [event],
                    False,
                    settings.worker_max_attempts,
                    "export_attempts_exhausted",
                    "The export retry budget was exhausted before every signal was delivered",
                )
            await session.commit()
        if completed_exhausted:
            EXPORT_EVENTS.labels("dead_letter").inc(completed_exhausted)
        events = [event for event in events if event not in exhausted]
        if not events:
            return completed_exhausted

    owned_clients: list[OtlpLogsClient] = []
    if metrics_client is None and any(
        e.export_signal_states_json.get("metrics") == SIGNAL_STATE_PENDING for e in events
    ):
        metrics_client = OtlpMetricsClient(
            settings.otlp_metrics_endpoint,
            settings.otlp_headers_json,
            settings.otlp_timeout_seconds,
        )
        owned_clients.append(metrics_client)
    if traces_client is None and any(
        e.export_signal_states_json.get("traces") == SIGNAL_STATE_PENDING for e in events
    ):
        traces_client = OtlpTracesClient(
            settings.otlp_traces_endpoint, settings.otlp_headers_json, settings.otlp_timeout_seconds
        )
        owned_clients.append(traces_client)
    errors: dict[int, ExportResult] = {}
    try:
        for signal, transport, builder in (
            ("logs", client, build_logs_request),
            ("metrics", metrics_client, build_metrics_request),
            ("traces", traces_client, build_traces_request),
        ):
            pending = [
                event
                for event in events
                if event.export_signal_states_json.get(signal) == SIGNAL_STATE_PENDING
            ]
            if not pending or transport is None:
                continue
            # Each signal gets a fresh bounded lease. Never initiate a subsequent signal
            # after this claim was stolen or expired during an earlier export.
            async with factory() as session:
                observed = await lease_claim_time(session)
                renewal = await session.execute(
                    update(InboxEvent)
                    .where(
                        InboxEvent.id.in_([event.id for event in pending]),
                        InboxEvent.status == INBOX_STATUS_PROCESSING,
                        InboxEvent.lease_owner == owner,
                        InboxEvent.lease_expires_at > lease_write_time(session),
                    )
                    .values(
                        lease_expires_at=observed
                        + timedelta(seconds=settings.worker_lease_seconds)
                    )
                    .returning(InboxEvent.id)
                )
                live_ids = set(renewal.scalars().all())
                await session.commit()
            pending = [event for event in pending if event.id in live_ids]
            if not pending:
                continue
            payload, exportable, invalid, empty = _encode_signal(pending, signal, builder)
            async with factory() as session:
                for event in empty:
                    await _record_signal(session, event, owner, signal, SIGNAL_STATE_NOT_APPLICABLE)
                for event in invalid:
                    result = ExportResult(
                        False,
                        False,
                        "otlp_mapping_failed",
                        "The persisted event cannot be mapped to OTLP",
                    )
                    errors[event.id] = result
                    await _record_signal(session, event, owner, signal, SIGNAL_STATE_FAILED, result)
                await session.commit()
            if not exportable:
                continue
            try:
                with EXPORT_REQUEST_SECONDS.time():
                    async with asyncio.timeout(settings.otlp_timeout_seconds):
                        result = await transport.export(payload)
            except Exception:
                result = ExportResult(False, True, "export_internal_error", "OTLP transport failed")
            async with factory() as session:
                for event in exportable:
                    if result.success:
                        await _record_signal(session, event, owner, signal, SIGNAL_STATE_DELIVERED)
                    elif not result.retryable:
                        errors[event.id] = result
                        await _record_signal(
                            session, event, owner, signal, SIGNAL_STATE_FAILED, result
                        )
                    else:
                        errors[event.id] = result
                await session.commit()
    finally:
        for transport in owned_clients:
            await transport.close()
    outcomes: dict[str, int] = {}
    delivered_ids: list[int] = []
    failed_events: list[tuple[InboxEvent, bool]] = []
    for event in events:
        states = event.export_signal_states_json
        retryable = SIGNAL_STATE_PENDING in states.values()
        failed = SIGNAL_STATE_FAILED in states.values()
        if not retryable and not failed:
            delivered_ids.append(event.id)
        else:
            failed_events.append((event, retryable))
    async with factory() as session:
        completed = 0
        if delivered_ids:
            count = await mark_delivered(session, owner, delivered_ids)
            outcomes["delivered"] = outcomes.get("delivered", 0) + count
            completed += count
        for event, retryable in failed_events:
            error = errors.get(
                event.id,
                ExportResult(
                    False,
                    retryable,
                    event.last_error_code or "otlp_signal_failed",
                    event.last_error_message or "A required OTLP signal was not delivered",
                ),
            )
            count = await mark_failed(
                session,
                owner,
                [event],
                retryable,
                settings.worker_max_attempts,
                error.error_code or "unknown_export_error",
                error.error_message or "OTLP export failed",
                error.retry_after_seconds,
            )
            label = (
                "retry"
                if retryable and event.attempt_count < settings.worker_max_attempts
                else "dead_letter"
            )
            outcomes[label] = outcomes.get(label, 0) + count
            completed += count
        await session.commit()
    # Publish outcomes only after commit, including partial batches where leases were lost.
    for label, count in outcomes.items():
        EXPORT_EVENTS.labels(label).inc(count)
    return completed + completed_exhausted


async def _record_signal(
    session: AsyncSession,
    event: InboxEvent,
    owner: str,
    signal: str,
    status: str,
    error: ExportResult | None = None,
) -> None:
    """Fence progress writes with the same owner and database-clock expiry as finalization."""
    states = {**event.export_signal_states_json, signal: status}
    values: dict[str, Any] = {"export_signal_states_json": states}
    if error is not None:
        values.update(last_error_code=error.error_code, last_error_message=error.error_message)
    result = await session.execute(
        update(InboxEvent)
        .where(
            InboxEvent.id == event.id,
            InboxEvent.status == INBOX_STATUS_PROCESSING,
            InboxEvent.lease_owner == owner,
            InboxEvent.lease_expires_at > lease_write_time(session),
        )
        .values(**values)
    )
    if result.rowcount:  # type: ignore[attr-defined]
        event.export_signal_states_json = states
        if error is not None:
            event.last_error_code = error.error_code
            event.last_error_message = error.error_message


def _encode_signal(
    events: list[InboxEvent],
    signal: str,
    builder: Callable[[list[InboxEvent]], Any],
) -> tuple[bytes, list[InboxEvent], list[InboxEvent], list[InboxEvent]]:
    """Isolate deterministic bad rows and mark signals with no truthful projection empty."""
    if signal == "logs":
        payload, log_valid, log_invalid = _encode_isolated_batch(events)
        return payload, log_valid, log_invalid, []
    valid: list[InboxEvent] = []
    invalid: list[InboxEvent] = []
    empty: list[InboxEvent] = []
    group_field = "resource_metrics" if signal == "metrics" else "resource_spans"
    for event in events:
        try:
            request = builder([event])
        except MAPPING_ERRORS:
            invalid.append(event)
        else:
            (valid if getattr(request, group_field) else empty).append(event)
    if not valid:
        return b"", valid, invalid, empty
    # Classifying empties needs one projection per event, but serialization happens once
    # for the whole healthy batch instead of once per event plus once for the batch.
    payload, serialized, serialize_invalid = _encode_isolated_projection(valid, builder)
    invalid.extend(serialize_invalid)
    return payload, serialized, invalid, empty


def _encode_isolated_batch(
    events: list[InboxEvent],
) -> tuple[bytes, list[InboxEvent], list[InboxEvent]]:
    """Use one encoding on the healthy path; isolate deterministic historical bad rows."""
    return _encode_isolated_projection(events, build_logs_request)


def _encode_isolated_projection(
    events: list[InboxEvent],
    builder: Callable[[list[InboxEvent]], Any],
) -> tuple[bytes, list[InboxEvent], list[InboxEvent]]:
    """Serialize the batch once, falling back to per-event isolation only on failure."""
    try:
        return builder(events).SerializeToString(), events, []
    except MAPPING_ERRORS:
        valid, invalid = [], []
        for event in events:
            try:
                builder([event]).SerializeToString()
            except MAPPING_ERRORS:
                invalid.append(event)
            else:
                valid.append(event)
        payload = builder(valid).SerializeToString() if valid else b""
        return payload, valid, invalid


async def worker_loop() -> None:
    """Poll until cancelled, isolating each database/export cycle."""
    settings = get_settings()
    configure_logging(settings.log_level)
    owner = f"{socket.gethostname()}-{uuid.uuid4().hex}"
    client = OtlpLogsClient(
        settings.otlp_logs_endpoint,
        settings.otlp_headers_json,
        settings.otlp_timeout_seconds,
    )
    metrics_client = OtlpMetricsClient(
        settings.otlp_metrics_endpoint, settings.otlp_headers_json, settings.otlp_timeout_seconds
    )
    traces_client = OtlpTracesClient(
        settings.otlp_traces_endpoint, settings.otlp_headers_json, settings.otlp_timeout_seconds
    )
    logger.info("worker_started", owner=owner)
    next_maintenance = 0.0
    try:
        async with worker_observability("export", settings):
            while True:
                try:
                    if time.monotonic() >= next_maintenance:
                        next_maintenance = time.monotonic() + settings.retention_interval_seconds
                        try:
                            pruned, expired = await maintain_once(get_session_factory(), settings)
                            if pruned or expired:
                                logger.info(
                                    "retention_completed", raw_pruned=pruned, quota_expired=expired
                                )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.warning("retention_cycle_failed", exc_info=True)
                    changed = await export_once(client, owner, metrics_client, traces_client)
                    WORKER_CYCLE_TIMESTAMP.labels("export").set(time.time())
                    if changed == 0:
                        await asyncio.sleep(settings.worker_poll_seconds)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("worker_cycle_failed", owner=owner)
                    await asyncio.sleep(settings.worker_poll_seconds)
    finally:
        await client.close()
        await metrics_client.close()
        await traces_client.close()
        await close_engine()
        logger.info("worker_stopped", owner=owner)


def run() -> None:
    """Run the worker until the process receives cancellation."""
    asyncio.run(worker_loop())


if __name__ == "__main__":
    run()
