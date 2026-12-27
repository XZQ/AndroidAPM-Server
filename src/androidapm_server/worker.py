"""Durable inbox to OTLP export worker process."""

from __future__ import annotations

import asyncio
import socket
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Any

import structlog
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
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
            completed_exhausted = await mark_failed(
                session,
                owner,
                exhausted,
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
    permanent_errors: dict[int, ExportResult] = {}
    retryable_errors: dict[int, ExportResult] = {}
    renew_lease = False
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
            if renew_lease:
                # Each subsequent signal gets a fresh bounded lease after a prior OTLP call
                # elapsed time. Never initiate it after this claim was stolen or expired.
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
            renew_lease = True
            payload, exportable, invalid, empty = _encode_signal(pending, signal, builder)
            if empty or invalid:
                async with factory() as session:
                    if empty:
                        await _record_signals(
                            session, empty, owner, signal, SIGNAL_STATE_NOT_APPLICABLE
                        )
                    if invalid:
                        mapping_error = ExportResult(
                            False,
                            False,
                            "otlp_mapping_failed",
                            "The persisted event cannot be mapped to OTLP",
                        )
                        for event in invalid:
                            permanent_errors[event.id] = mapping_error
                        await _record_signals(
                            session,
                            invalid,
                            owner,
                            signal,
                            SIGNAL_STATE_FAILED,
                            mapping_error,
                        )
                    await session.commit()
            if not exportable:
                continue
            try:
                with EXPORT_REQUEST_SECONDS.time():
                    async with asyncio.timeout(settings.otlp_timeout_seconds):
                        result = await transport.export(payload)
            except Exception:
                result = ExportResult(False, True, "export_internal_error", "OTLP transport failed")
            if result.success:
                async with factory() as session:
                    await _record_signals(
                        session, exportable, owner, signal, SIGNAL_STATE_DELIVERED
                    )
                    await session.commit()
            elif not result.retryable:
                for event in exportable:
                    permanent_errors[event.id] = result
                async with factory() as session:
                    await _record_signals(
                        session, exportable, owner, signal, SIGNAL_STATE_FAILED, result
                    )
                    await session.commit()
            else:
                for event in exportable:
                    retryable_errors[event.id] = result
    finally:
        for transport in owned_clients:
            await transport.close()
    outcomes: dict[str, int] = {}
    delivered_ids: list[int] = []
    failed_groups: dict[
        tuple[bool, str, str, str, int | None], list[InboxEvent]
    ] = defaultdict(list)
    for event in events:
        states = event.export_signal_states_json
        retryable = SIGNAL_STATE_PENDING in states.values()
        failed = SIGNAL_STATE_FAILED in states.values()
        if not retryable and not failed:
            delivered_ids.append(event.id)
        else:
            # Preserve a permanent signal failure code instead of letting a transient retry
            # error on another signal overwrite the dead-letter cause.
            if not retryable:
                error = permanent_errors.get(event.id) or retryable_errors.get(event.id)
            else:
                error = permanent_errors.get(event.id) or retryable_errors.get(event.id)
            if error is None:
                error = ExportResult(
                    False,
                    retryable,
                    event.last_error_code or "otlp_signal_failed",
                    event.last_error_message or "A required OTLP signal was not delivered",
                )
            elif retryable and event.id in retryable_errors and event.id not in permanent_errors:
                error = retryable_errors[event.id]
            retry_after = (
                retryable_errors[event.id].retry_after_seconds
                if retryable and event.id in retryable_errors
                else error.retry_after_seconds
            )
            label = (
                "retry"
                if retryable and event.attempt_count < settings.worker_max_attempts
                else "dead_letter"
            )
            failed_groups[
                (
                    retryable,
                    label,
                    error.error_code or "unknown_export_error",
                    error.error_message or "OTLP export failed",
                    retry_after,
                )
            ].append(event)
    async with factory() as session:
        completed = 0
        if delivered_ids:
            count = await mark_delivered(session, owner, delivered_ids)
            outcomes["delivered"] = outcomes.get("delivered", 0) + count
            completed += count
        for (
            retryable,
            label,
            error_code,
            error_message,
            retry_after_seconds,
        ), group in failed_groups.items():
            count = await mark_failed(
                session,
                owner,
                group,
                retryable,
                settings.worker_max_attempts,
                error_code,
                error_message,
                retry_after_seconds,
            )
            outcomes[label] = outcomes.get(label, 0) + count
            completed += count
        await session.commit()
    # Publish outcomes only after commit, including partial batches where leases were lost.
    for label, count in outcomes.items():
        EXPORT_EVENTS.labels(label).inc(count)
    return completed + completed_exhausted


async def _record_signals(
    session: AsyncSession,
    events: Sequence[InboxEvent],
    owner: str,
    signal: str,
    status: str,
    error: ExportResult | None = None,
) -> None:
    """Fence progress writes with the same owner and database-clock expiry as finalization."""
    if not events:
        return
    groups: dict[tuple[tuple[str, str], ...], list[InboxEvent]] = defaultdict(list)
    for event in events:
        next_states = {**event.export_signal_states_json, signal: status}
        groups[tuple(sorted(next_states.items()))].append(event)
    observed = lease_write_time(session)
    for state_items, group in groups.items():
        states = dict(state_items)
        values: dict[str, Any] = {"export_signal_states_json": states}
        if error is not None:
            values.update(last_error_code=error.error_code, last_error_message=error.error_message)
        result = await session.execute(
            update(InboxEvent)
            .where(
                InboxEvent.id.in_([event.id for event in group]),
                InboxEvent.status == INBOX_STATUS_PROCESSING,
                InboxEvent.lease_owner == owner,
                InboxEvent.lease_expires_at > observed,
            )
            .values(**values)
            .returning(InboxEvent.id)
        )
        updated_ids = set(result.scalars().all())
        for event in group:
            if event.id in updated_ids:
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
        payload, log_valid, log_invalid = _encode_isolated_projection(events, build_logs_request)
        return payload, log_valid, log_invalid, []
    valid: list[InboxEvent] = []
    invalid: list[InboxEvent] = []
    empty: list[InboxEvent] = []
    group_field = "resource_metrics" if signal == "metrics" else "resource_spans"
    items: list[Any] = []
    for event in events:
        try:
            request = builder([event])
        except MAPPING_ERRORS:
            invalid.append(event)
        else:
            groups = getattr(request, group_field)
            if groups:
                valid.append(event)
                items.extend(groups)
            else:
                empty.append(event)
    if not valid:
        return b"", valid, invalid, empty
    # Assemble the batch directly from the single per-event projection instead of re-building.
    combined: Any = (
        ExportMetricsServiceRequest(resource_metrics=items)
        if signal == "metrics"
        else ExportTraceServiceRequest(resource_spans=items)
    )
    return combined.SerializeToString(), valid, invalid, empty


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
