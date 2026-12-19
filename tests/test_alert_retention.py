"""Alert history retention prunes resolved episodes without touching open ones."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from androidapm_server.config import Settings
from androidapm_server.db.base import Base
from androidapm_server.db.maintenance import maintain_once, requeue_dead_letters
from androidapm_server.db.models import (
    AlertDelivery,
    AlertInstance,
    AlertRule,
    AuditLog,
    InboxEvent,
    Tenant,
)


async def _seed(factory: async_sessionmaker, now: datetime) -> dict[str, int]:
    async with factory() as session:
        session.add(Tenant(id="tenant", name="Tenant"))
        rule = AlertRule(
            tenant_id="tenant",
            app_id="app",
            environment="test",
            name="Crash",
            metric="crash.count",
            comparison="gt",
            threshold=0,
            min_samples=1,
            window_seconds=900,
        )
        session.add(rule)
        await session.flush()
        instances = {
            "old_resolved": AlertInstance(
                rule_id=rule.id,
                triggered_at=now - timedelta(days=120),
                resolved_at=now - timedelta(days=100),
                trigger_value=3,
                evidence_json={},
            ),
            "recent_resolved": AlertInstance(
                rule_id=rule.id,
                triggered_at=now - timedelta(days=10),
                resolved_at=now - timedelta(days=5),
                trigger_value=2,
                evidence_json={},
            ),
            "old_open": AlertInstance(
                rule_id=rule.id,
                triggered_at=now - timedelta(days=200),
                resolved_at=None,
                trigger_value=5,
                evidence_json={},
            ),
        }
        session.add_all(instances.values())
        await session.flush()
        ids = {name: instance.id for name, instance in instances.items()}
        for instance in instances.values():
            session.add(
                AlertDelivery(
                    instance_id=instance.id,
                    transition="FIRING",
                    channel="ops",
                    payload_json={},
                    status="DELIVERED",
                )
            )
        rule.active_instance_id = ids["old_open"]
        await session.commit()
    return ids


async def test_retention_prunes_only_old_resolved_episodes_and_their_outbox() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    ids = await _seed(factory, now)
    settings = Settings(_env_file=None, alert_history_retention_days=90)

    await maintain_once(factory, settings, now)

    async with factory() as session:
        remaining = set((await session.scalars(select(AlertInstance.id))).all())
        deliveries = set((await session.scalars(select(AlertDelivery.instance_id))).all())
        audits = (
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "alert.history.prune")
            )
        ).all()
    assert ids["old_resolved"] not in remaining
    assert ids["recent_resolved"] in remaining
    assert ids["old_open"] in remaining
    assert ids["old_resolved"] not in deliveries
    assert ids["recent_resolved"] in deliveries
    assert ids["old_open"] in deliveries
    assert len(audits) == 1
    assert audits[0].tenant_id == "tenant"
    assert audits[0].details_json["count"] == 1

    # A second pass is a no-op: nothing else aged past the retention window.
    await maintain_once(factory, settings, now)
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(AlertInstance)) == 2
    await engine.dispose()


async def test_retention_disabled_keeps_all_alert_history() -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    await _seed(factory, now)
    settings = Settings(_env_file=None, retention_enabled=False)
    await maintain_once(factory, settings, now)
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(AlertInstance)) == 3
    await engine.dispose()


async def test_alert_retention_is_fair_across_tenants() -> None:
    """A high-volume tenant must not starve smaller tenants' expired alert cleanup."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with factory() as session:
        session.add_all([Tenant(id="heavy", name="Heavy"), Tenant(id="small", name="Small")])
        heavy_rule = AlertRule(
            tenant_id="heavy",
            app_id="app",
            environment="test",
            name="HeavyCrash",
            metric="crash.count",
            comparison="gt",
            threshold=0,
            min_samples=1,
            window_seconds=900,
        )
        small_rule = AlertRule(
            tenant_id="small",
            app_id="app",
            environment="test",
            name="SmallCrash",
            metric="crash.count",
            comparison="gt",
            threshold=0,
            min_samples=1,
            window_seconds=900,
        )
        session.add_all([heavy_rule, small_rule])
        await session.flush()
        for _ in range(5):
            session.add(
                AlertInstance(
                    rule_id=heavy_rule.id,
                    triggered_at=now - timedelta(days=120),
                    resolved_at=now - timedelta(days=100),
                    trigger_value=1,
                    evidence_json={},
                )
            )
        for _ in range(3):
            session.add(
                AlertInstance(
                    rule_id=small_rule.id,
                    triggered_at=now - timedelta(days=120),
                    resolved_at=now - timedelta(days=100),
                    trigger_value=1,
                    evidence_json={},
                )
            )
        await session.commit()

    settings = Settings(
        _env_file=None,
        alert_history_retention_days=90,
        retention_batch_size=4,
    )
    await maintain_once(factory, settings, now)

    async with factory() as session:
        audits = (
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "alert.history.prune")
            )
        ).all()
    counts = {row.tenant_id: row.details_json["count"] for row in audits}
    assert counts == {"heavy": 2, "small": 2}
    await engine.dispose()


async def test_requeue_dead_letters_preserves_delivered_signals_skips_pruned_and_audits() -> None:
    """Dead-letter replay resets failed signals only, skips pruned rows, and records an audit."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)

    def _row(
        event_id: str,
        *,
        tenant_id: str = "tenant-a",
        status: str = "dead_letter",
        raw_pruned_at: datetime | None = None,
        signals: dict[str, str] | None = None,
    ) -> InboxEvent:
        return InboxEvent(
            tenant_id=tenant_id,
            event_id=event_id,
            app_id="app",
            environment="staging",
            schema_version="3",
            sdk_version="1.0",
            app_version="1.0.0",
            protocol="protobuf_envelope_v3",
            event_timestamp_ms=1_700_000_000_000,
            occurrence_timestamp_ms=1_700_000_000_000,
            payload_json={"module": "crash", "name": "java_crash"},
            payload_sha256=f"sha-{event_id}",
            request_id=f"req-{event_id}",
            status=status,
            attempt_count=5,
            lease_owner="stale-worker",
            lease_expires_at=now - timedelta(minutes=5),
            last_error_code="otlp_503",
            last_error_message="backend down",
            finalized_at=now - timedelta(hours=1),
            raw_pruned_at=raw_pruned_at,
            export_signal_states_json=signals or {},
        )

    async with factory() as session:
        session.add_all([Tenant(id="tenant-a", name="A"), Tenant(id="tenant-b", name="B")])
        session.add_all(
            [
                _row(
                    "ev-requeue",
                    signals={"logs": "delivered", "metrics": "failed", "traces": "not_applicable"},
                ),
                _row("ev-pruned", raw_pruned_at=now - timedelta(minutes=10)),
                _row("ev-other-tenant", tenant_id="tenant-b"),
            ]
        )
        await session.commit()

    async with factory() as session:
        count = await requeue_dead_letters(
            session,
            tenant_id="tenant-a",
            actor="admin-cli:ops",
            app_id="app",
            environment="staging",
            limit=10,
            now=now,
        )
        await session.commit()

    assert count == 1
    async with factory() as session:
        requeued = await session.scalar(
            select(InboxEvent).where(InboxEvent.event_id == "ev-requeue")
        )
        pruned = await session.scalar(
            select(InboxEvent).where(InboxEvent.event_id == "ev-pruned")
        )
        other = await session.scalar(
            select(InboxEvent).where(InboxEvent.event_id == "ev-other-tenant")
        )
        audit = await session.scalar(
            select(AuditLog).where(AuditLog.action == "inbox.dead_letter.requeue")
        )
    assert requeued is not None
    assert requeued.status == "pending"
    assert requeued.attempt_count == 0
    assert requeued.lease_owner is None
    assert requeued.finalized_at is None
    assert requeued.last_error_code is None
    # Delivered signals are preserved; failed and empty projections are re-evaluated.
    assert requeued.export_signal_states_json == {
        "logs": "delivered",
        "metrics": "pending",
        "traces": "pending",
    }
    assert pruned is not None and pruned.status == "dead_letter"
    assert other is not None and other.status == "dead_letter"
    assert audit is not None
    assert audit.tenant_id == "tenant-a"
    assert audit.actor == "admin-cli:ops"
    assert audit.details_json["requeued_count"] == 1
    await engine.dispose()


@pytest.mark.parametrize(
    "event_ids",
    [[], ["   "], ["ev-a", "  "], [f"ev-{i}" for i in range(101)]],
    ids=["empty-list", "all-blank", "mixed-blank", "over-limit"],
)
async def test_requeue_rejects_degenerate_event_id_lists_without_touching_rows(
    event_ids: list[str],
) -> None:
    """An explicit but degenerate event-id list must fail, never widen to a scope-wide replay."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Tenant(id="tenant-a", name="A"))
        session.add(
            InboxEvent(
                tenant_id="tenant-a",
                event_id="ev-a",
                app_id="app",
                environment="staging",
                schema_version="3",
                sdk_version="1.0",
                app_version="1.0.0",
                protocol="protobuf_envelope_v3",
                event_timestamp_ms=1_700_000_000_000,
                occurrence_timestamp_ms=1_700_000_000_000,
                payload_json={"module": "crash", "name": "java_crash"},
                payload_sha256="sha-ev-a",
                request_id="req-ev-a",
                status="dead_letter",
                attempt_count=5,
                export_signal_states_json={"logs": "failed"},
            )
        )
        await session.commit()
    async with factory() as session:
        with pytest.raises(ValueError):
            await requeue_dead_letters(
                session, tenant_id="tenant-a", actor="admin-cli:ops", event_ids=event_ids
            )
        await session.rollback()
    async with factory() as session:
        row = await session.scalar(select(InboxEvent).where(InboxEvent.event_id == "ev-a"))
        assert row is not None
        assert row.status == "dead_letter"
        assert row.attempt_count == 5
        audits = (
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "inbox.dead_letter.requeue")
            )
        ).all()
        assert audits == []
    await engine.dispose()
