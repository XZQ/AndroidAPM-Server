"""Live database backlog snapshots and private per-worker Prometheus listeners."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime

from prometheus_client import start_http_server
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from androidapm_server.config import Settings
from androidapm_server.constants import (
    INBOX_STATUS_AWAITING_SYMBOLS,
    INBOX_STATUS_DEAD_LETTER,
    INBOX_STATUS_DELIVERED,
    INBOX_STATUS_PENDING,
    INBOX_STATUS_PROCESSING,
)
from androidapm_server.db.models import InboxEvent
from androidapm_server.db.session import get_session_factory
from androidapm_server.metrics import (
    INBOX_OLDEST_SECONDS,
    INBOX_PENDING,
    INBOX_ROWS,
    INBOX_SNAPSHOT_AVAILABLE,
    INBOX_SNAPSHOT_TIMESTAMP,
    PROCESS_ROLE,
)
from androidapm_server.timeutil import as_utc

INBOX_STATES = (
    INBOX_STATUS_PENDING,
    INBOX_STATUS_PROCESSING,
    INBOX_STATUS_AWAITING_SYMBOLS,
    INBOX_STATUS_DELIVERED,
    INBOX_STATUS_DEAD_LETTER,
)
SNAPSHOT_TIMEOUT_SECONDS = 3


def _mark_snapshot_unavailable() -> None:
    """Signal failed inbox observation without zero-filling backlog gauges."""
    INBOX_SNAPSHOT_AVAILABLE.set(0)
    INBOX_PENDING.set(float("nan"))
    INBOX_OLDEST_SECONDS.set(float("nan"))
    for status in INBOX_STATES:
        INBOX_ROWS.labels(status).set(float("nan"))


async def refresh_inbox_metrics(session: AsyncSession, now: datetime | None = None) -> bool:
    """Observe exact backlog state; failed observations must not look like an empty inbox."""
    observed = now or datetime.now(UTC)
    eligible = or_(
        and_(InboxEvent.status == INBOX_STATUS_PENDING, InboxEvent.next_attempt_at <= observed),
        and_(InboxEvent.status == INBOX_STATUS_PROCESSING, InboxEvent.lease_expires_at <= observed),
    )
    try:
        async with asyncio.timeout(SNAPSHOT_TIMEOUT_SECONDS):
            if session.bind is not None and session.bind.dialect.name == "postgresql":
                await session.execute(
                    text("SELECT set_config('statement_timeout', :budget, true)"),
                    {"budget": str(SNAPSHOT_TIMEOUT_SECONDS * 1000)},
                )
            # Split backlog eligibility from per-status counts so the claimable scan stays
            # on active pending/processing rows via ix_inbox_claim, and the status GROUP BY
            # can execute as an index-only scan without fetching heap timestamps for every
            # retained delivered/dead_letter row.
            status_rows = (
                await session.execute(
                    select(InboxEvent.status, func.count()).group_by(InboxEvent.status)
                )
            ).all()
            backlog_row = (
                await session.execute(
                    select(func.count(), func.min(InboxEvent.received_at)).where(eligible)
                )
            ).one()
    except Exception:
        _mark_snapshot_unavailable()
        return False
    counts = {row[0]: int(row[1]) for row in status_rows}
    pending_count = int(backlog_row[0] or 0)
    oldest_raw = backlog_row[1]
    oldest = as_utc(oldest_raw) if oldest_raw is not None else None
    for status in INBOX_STATES:
        INBOX_ROWS.labels(status).set(counts.get(status, 0))
    INBOX_PENDING.set(pending_count)
    INBOX_OLDEST_SECONDS.set(max(0, (observed - oldest).total_seconds()) if oldest else 0)
    INBOX_SNAPSHOT_TIMESTAMP.set(observed.timestamp())
    INBOX_SNAPSHOT_AVAILABLE.set(1)
    return True


async def _snapshot_loop(interval: float) -> None:
    """Refresh independently of an exporter waiting on the downstream service."""
    factory = get_session_factory()
    while True:
        try:
            async with factory() as session:
                await refresh_inbox_metrics(session)
        except asyncio.CancelledError:
            raise
        except Exception:
            _mark_snapshot_unavailable()
        await asyncio.sleep(interval)


@asynccontextmanager
async def worker_observability(role: str, settings: Settings) -> AsyncIterator[None]:
    """Serve process-local counters on a private listener for the worker lifetime."""
    port = settings.worker_metrics_port if role == "export" else settings.symbolizer_metrics_port
    server = start_http_server(port, addr=settings.metrics_bind)[0] if port else None
    PROCESS_ROLE.labels(role).set(1)
    monitor = asyncio.create_task(_snapshot_loop(settings.metrics_refresh_seconds))
    try:
        yield
    finally:
        monitor.cancel()
        with suppress(asyncio.CancelledError):
            await monitor
        if server is not None:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
