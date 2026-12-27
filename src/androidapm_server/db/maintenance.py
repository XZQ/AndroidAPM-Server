"""Bounded raw-evidence retention and transactionally serialized capacity admission."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, delete, exists, func, or_, select, text, tuple_
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from androidapm_server.config import Settings
from androidapm_server.constants import (
    EVIDENCE_EXPIRED,
    EVIDENCE_MISSING,
    INBOX_STATUS_AWAITING_SYMBOLS,
    INBOX_STATUS_DEAD_LETTER,
    INBOX_STATUS_DELIVERED,
    INBOX_STATUS_PENDING,
    INBOX_STATUS_PROCESSING,
    SIGNAL_STATE_DELIVERED,
    SIGNAL_STATE_PENDING,
    SYMBOL_STATUS_PENDING,
    SYMBOL_STATUS_PROCESSING,
    SYMBOL_STATUS_SYMBOLS_MISSING,
)
from androidapm_server.db.models import (
    AlertDelivery,
    AlertInstance,
    AlertRule,
    AuditLog,
    InboxEvent,
    IngestRateWindow,
    SymbolizationJob,
)
from androidapm_server.errors import ApiError
from androidapm_server.metrics import RETENTION_EVENTS, RETENTION_LAST_SUCCESS
from androidapm_server.normalization import field_availability

LIVE_STATUSES = (INBOX_STATUS_PENDING, INBOX_STATUS_PROCESSING, INBOX_STATUS_AWAITING_SYMBOLS)
UNFINISHED_SYMBOL_STATUSES = (
    SYMBOL_STATUS_PENDING,
    SYMBOL_STATUS_PROCESSING,
    SYMBOL_STATUS_SYMBOLS_MISSING,
)
CAPACITY_LOCK_ID = 0x41504D494E424F58
MAINTENANCE_TIMEOUT_SECONDS = 10
MAX_DEAD_LETTER_REQUEUE_LIMIT = 1_000


async def check_inbox_capacity(session: AsyncSession, settings: Settings) -> None:
    """Check new inserts before ACK; serialize PostgreSQL admissions until commit/rollback."""
    try:
        async with asyncio.timeout(MAINTENANCE_TIMEOUT_SECONDS):
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                await session.execute(
                    text("SELECT set_config('statement_timeout', :budget, true)"),
                    {"budget": str(MAINTENANCE_TIMEOUT_SECONDS * 1000)},
                )
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": CAPACITY_LOCK_ID}
                )
            # Only count up to the rejecting threshold for a large live backlog.
            live = (
                select(InboxEvent.id)
                .where(InboxEvent.status.in_(LIVE_STATUSES))
                .limit(settings.inbox_max_live_events + 1)
                .subquery()
            )
            count = await session.scalar(select(func.count()).select_from(live))
            raw_bytes = await session.scalar(
                select(func.coalesce(func.sum(InboxEvent.payload_size_bytes), 0)).where(
                    InboxEvent.raw_pruned_at.is_(None)
                )
            )
            if (count or 0) <= settings.inbox_max_live_events and (
                raw_bytes or 0
            ) <= settings.inbox_max_raw_bytes:
                return
    except TimeoutError as error:
        raise _capacity_error() from error
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) == "57014":
            raise _capacity_error() from error
        raise
    raise _capacity_error()


def _capacity_error() -> ApiError:
    """Keep the client batch intact when storage admission cannot be confirmed."""
    return ApiError(
        503,
        "inbox_capacity_exceeded",
        "Inbox capacity is temporarily unavailable",
        True,
        headers={"Retry-After": "30"},
    )


async def maintain_once(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Commit one bounded cleanup batch; retain immutable identities for duplicate replay."""
    if not settings.retention_enabled:
        return 0, 0
    observed = now or datetime.now(UTC)
    async with factory() as session:
        async with asyncio.timeout(MAINTENANCE_TIMEOUT_SECONDS):
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                await session.execute(
                    text("SELECT set_config('statement_timeout', :budget, true)"),
                    {"budget": str(MAINTENANCE_TIMEOUT_SECONDS * 1000)},
                )
            unfinished = exists(
                select(SymbolizationJob.id).where(
                    SymbolizationJob.inbox_event_id == InboxEvent.id,
                    SymbolizationJob.status.in_(UNFINISHED_SYMBOL_STATUSES),
                )
            )
            delivered_cutoff = observed - timedelta(days=settings.delivered_retention_days)
            dead_letter_cutoff = observed - timedelta(days=settings.dead_letter_retention_days)
            statement = (
                select(InboxEvent)
                # Every terminal writer sets finalized_at (legacy rows were backfilled by
                # migration 0012), so the prune walks ix_inbox_retention_finalized in order
                # instead of evaluating COALESCE over every retained row. Top-level status
                # and finalized_at upper bounds let PostgreSQL stop scanning once past the
                # newer retention cutoff even when 0 rows are expired.
                .options(selectinload(InboxEvent.symbolization_job))
                .where(
                    InboxEvent.raw_pruned_at.is_(None),
                    InboxEvent.status.in_((INBOX_STATUS_DELIVERED, INBOX_STATUS_DEAD_LETTER)),
                    InboxEvent.finalized_at <= max(delivered_cutoff, dead_letter_cutoff),
                    ~unfinished,
                    or_(
                        and_(
                            InboxEvent.status == INBOX_STATUS_DELIVERED,
                            InboxEvent.finalized_at <= delivered_cutoff,
                        ),
                        and_(
                            InboxEvent.status == INBOX_STATUS_DEAD_LETTER,
                            InboxEvent.finalized_at <= dead_letter_cutoff,
                        ),
                    ),
                )
                .order_by(InboxEvent.finalized_at, InboxEvent.id)
                .limit(settings.retention_batch_size)
            )
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                statement = statement.with_for_update(skip_locked=True)
            rows = list((await session.scalars(statement)).all())
            per_tenant: Counter[str] = Counter()
            for row in rows:
                # Final states cannot be claimed by workers. Preserve scope, occurrence columns,
                # payload hash and HMAC version so cleanup never re-admits a duplicate batch.
                scene = row.payload_json.get("scene")
                scene_state = (
                    EVIDENCE_EXPIRED if isinstance(scene, str) and scene else EVIDENCE_MISSING
                )
                row.payload_json = {
                    key: row.payload_json[key]
                    for key in ("module", "name")
                    if key in row.payload_json
                }
                retained = {
                    key: value
                    for key, value in row.normalized_json.get("indexed_attributes", {}).items()
                    if isinstance(value, (int, float, bool))
                }
                normalized = {
                    **row.normalized_json,
                    "registered_fields": retained,
                    "indexed_attributes": retained,
                    "raw_available": False,
                    # Store presence only; scene strings must expire with raw evidence.
                    "retention": {"scene_state": scene_state},
                }
                normalized["field_states"] = field_availability(normalized, raw_pruned=True)
                row.normalized_json = normalized
                row.native_identity_json = []
                row.raw_pruned_at = observed
                row.payload_size_bytes = 0
                row.last_error_message = None
                if row.symbolization_job is not None:
                    row.symbolization_job.result_json = None
                    row.symbolization_job.last_error_message = None
                per_tenant[row.tenant_id] += 1
            expired = (
                select(IngestRateWindow.key_id, IngestRateWindow.window_started_at)
                .where(
                    IngestRateWindow.window_started_at < observed - timedelta(days=1),
                )
                .order_by(IngestRateWindow.window_started_at)
                .limit(settings.retention_batch_size)
            )
            deleted = await session.execute(
                delete(IngestRateWindow).where(
                    tuple_(IngestRateWindow.key_id, IngestRateWindow.window_started_at).in_(expired)
                )
            )
            quota_deleted = int(deleted.rowcount)  # type: ignore[attr-defined]
            # Resolved alert episodes and their outbox rows would otherwise grow without
            # bound. Open (unresolved) episodes are never pruned, so active rules keep
            # their active_instance_id and firing evidence intact. Rank per tenant so one
            # high-volume tenant cannot starve other tenants' expired alert cleanup.
            alert_cutoff = observed - timedelta(days=settings.alert_history_retention_days)
            ranked_alerts = (
                select(
                    AlertInstance.id.label("id"),
                    AlertRule.tenant_id.label("tenant_id"),
                    func.row_number()
                    .over(partition_by=AlertRule.tenant_id, order_by=AlertInstance.id)
                    .label("tenant_rank"),
                )
                .join(AlertRule, AlertRule.id == AlertInstance.rule_id)
                .where(
                    AlertInstance.resolved_at.is_not(None),
                    AlertInstance.resolved_at <= alert_cutoff,
                )
                .subquery()
            )
            expired_alerts = (
                select(ranked_alerts.c.id, ranked_alerts.c.tenant_id)
                .order_by(ranked_alerts.c.tenant_rank, ranked_alerts.c.id)
                .limit(settings.retention_batch_size)
            )
            alert_rows = (await session.execute(expired_alerts)).all()
            alert_ids = [row.id for row in alert_rows]
            alert_per_tenant: Counter[str] = Counter()
            if alert_ids:
                await session.execute(
                    delete(AlertDelivery).where(AlertDelivery.instance_id.in_(alert_ids))
                )
                await session.execute(
                    delete(AlertInstance).where(AlertInstance.id.in_(alert_ids))
                )
                for alert_row in alert_rows:
                    alert_per_tenant[alert_row.tenant_id] += 1
            for tenant, count in per_tenant.items():
                session.add(
                    AuditLog(
                        tenant_id=tenant,
                        actor="worker:retention",
                        action="inbox.raw.prune",
                        object_type="retention_batch",
                        result="success",
                        details_json={
                            "count": count,
                            "delivered_days": settings.delivered_retention_days,
                            "dead_letter_days": settings.dead_letter_retention_days,
                        },
                    )
                )
            if quota_deleted:
                session.add(
                    AuditLog(
                        actor="worker:retention",
                        action="quota.expire",
                        object_type="rate_windows",
                        result="success",
                        details_json={"count": quota_deleted},
                    )
                )
            for tenant, count in alert_per_tenant.items():
                session.add(
                    AuditLog(
                        tenant_id=tenant,
                        actor="worker:retention",
                        action="alert.history.prune",
                        object_type="alert_instances",
                        result="success",
                        details_json={
                            "count": count,
                            "retention_days": settings.alert_history_retention_days,
                        },
                    )
                )
            # The audit trail is append-only per request, so it needs the same bounded
            # cleanup as telemetry. The minimum retention is a compliance decision; the
            # prune action is itself audited and never touches rows inside the window.
            audit_cutoff = observed - timedelta(days=settings.audit_retention_days)
            expired_audit = (
                select(AuditLog.id)
                .where(AuditLog.created_at <= audit_cutoff)
                .order_by(AuditLog.created_at, AuditLog.id)
                .limit(settings.retention_batch_size)
            )
            audit_ids = [row[0] for row in (await session.execute(expired_audit)).all()]
            if audit_ids:
                await session.execute(delete(AuditLog).where(AuditLog.id.in_(audit_ids)))
                session.add(
                    AuditLog(
                        actor="worker:retention",
                        action="audit.retention.prune",
                        object_type="audit_logs",
                        result="success",
                        details_json={
                            "count": len(audit_ids),
                            "retention_days": settings.audit_retention_days,
                        },
                    )
                )
            await session.commit()
    RETENTION_EVENTS.labels("raw_pruned").inc(len(rows))
    RETENTION_EVENTS.labels("quota_expired").inc(quota_deleted)
    RETENTION_EVENTS.labels("alert_history_pruned").inc(len(alert_ids))
    RETENTION_EVENTS.labels("audit_expired").inc(len(audit_ids))
    RETENTION_LAST_SUCCESS.set(observed.timestamp())
    return len(rows), quota_deleted


async def requeue_dead_letters(
    session: AsyncSession,
    *,
    tenant_id: str,
    actor: str,
    app_id: str | None = None,
    environment: str | None = None,
    event_ids: Sequence[str] | None = None,
    limit: int = 100,
    request_id: str | None = None,
    now: datetime | None = None,
) -> int:
    """Requeue unpruned dead-letter inbox rows within an explicit scope and audit the action."""
    if not tenant_id.strip():
        raise ValueError("tenant_id must not be blank")
    clean_actor = actor.strip()
    if not clean_actor:
        raise ValueError("actor must not be blank")
    if limit < 1 or limit > MAX_DEAD_LETTER_REQUEUE_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_DEAD_LETTER_REQUEUE_LIMIT}")
    # An explicit event-id list is a targeted replay: never let an empty or
    # all-blank list silently degrade into a scope-wide requeue. Only None
    # (argument omitted) means "no event-id filter".
    normalized_ids: list[str] = []
    if event_ids is not None:
        normalized_ids = [item.strip() for item in event_ids]
        if not normalized_ids or any(not item for item in normalized_ids):
            raise ValueError("event_ids must contain 1-100 non-blank event ids when provided")
        if len(normalized_ids) > 100:
            raise ValueError("event_ids must contain at most 100 event ids")
    observed = now or datetime.now(UTC)

    conditions = [
        InboxEvent.tenant_id == tenant_id,
        InboxEvent.status == INBOX_STATUS_DEAD_LETTER,
        # Pruned dead letters no longer retain raw evidence and cannot be replayed safely.
        InboxEvent.raw_pruned_at.is_(None),
    ]
    if app_id is not None:
        conditions.append(InboxEvent.app_id == app_id)
    if environment is not None:
        conditions.append(InboxEvent.environment == environment)
    if normalized_ids:
        conditions.append(InboxEvent.event_id.in_(normalized_ids))

    statement = select(InboxEvent).where(*conditions).order_by(InboxEvent.id).limit(limit)
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        statement = statement.with_for_update(skip_locked=True)

    rows = list((await session.scalars(statement)).all())
    for row in rows:
        row.status = INBOX_STATUS_PENDING
        row.attempt_count = 0
        row.next_attempt_at = observed
        row.lease_owner = None
        row.lease_expires_at = None
        row.last_error_code = None
        row.last_error_message = None
        row.finalized_at = None
        if row.export_signal_states_json:
            # Preserve delivered signals to avoid duplicate exports; everything else is
            # re-evaluated (empty projections become not_applicable again).
            row.export_signal_states_json = {
                signal: SIGNAL_STATE_DELIVERED
                if state == SIGNAL_STATE_DELIVERED
                else SIGNAL_STATE_PENDING
                for signal, state in row.export_signal_states_json.items()
            }

    session.add(
        AuditLog(
            tenant_id=tenant_id,
            actor=clean_actor,
            action="inbox.dead_letter.requeue",
            object_type="inbox_batch",
            result="success",
            request_id=request_id,
            details_json={
                "app_id": app_id,
                "environment": environment,
                "requested_limit": limit,
                "event_id_count": len(normalized_ids),
                "requeued_count": len(rows),
            },
        )
    )
    return len(rows)
