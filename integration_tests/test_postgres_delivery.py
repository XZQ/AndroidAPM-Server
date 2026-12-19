from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from androidapm_server.artifacts import ArtifactIdentity, StagedArtifact, inspect_native_elf
from androidapm_server.constants import ARTIFACT_TYPE_JAVA_MAPPING
from androidapm_server.db.artifacts import register_artifact
from androidapm_server.db.inbox import insert_batch
from androidapm_server.db.leases import lease_write_time
from androidapm_server.db.models import InboxEvent, ReleaseDecision, SymbolArtifact, Tenant
from androidapm_server.db.query import summarize_host_integrations
from androidapm_server.db.worker import claim_batch, mark_delivered
from androidapm_server.domain import ApmEvent, IngestMetadata, OccurrenceContext
from androidapm_server.errors import ApiError
from androidapm_server.identity import InstallationHmacKeyRing
from androidapm_server.query_auth import QueryPrincipal

POSTGRES_URL = os.environ.get("APM_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="APM_TEST_POSTGRES_URL is required")


@pytest.mark.asyncio
async def test_linux_toolchain_fixture_has_verified_unstripped_elf_identity(
    tmp_path: Path,
) -> None:
    output = tmp_path / "native-fixture"
    await asyncio.to_thread(
        subprocess.run,
        ["/usr/bin/cc", "-g", "-Wl,--build-id=sha1", "-x", "c", "-", "-o", str(output)],
        input=b"int sample(void) { return 42; } int main(void) { return sample(); }",
        check=True,
    )
    identity = await inspect_native_elf(output)
    assert identity.abi == "x86_64"
    assert len(identity.build_id) == 40


@pytest_asyncio.fixture
async def factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    assert POSTGRES_URL is not None
    engine = create_async_engine(POSTGRES_URL, pool_pre_ping=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    yield session_factory
    await engine.dispose()


def event(event_id: str, *, name: str = "postgres") -> ApmEvent:
    return ApmEvent(
        timestamp=1_700_000_000_000,
        event_id=event_id,
        module="integration",
        name=name,
        kind="METRIC",
        severity="INFO",
        priority="NORMAL",
        process_name="integration",
        thread_name="test",
    )


def metadata(tenant_id: str, request_id: str) -> IngestMetadata:
    return IngestMetadata(
        request_id=request_id,
        tenant_id=tenant_id,
        app_id="integration.test",
        environment="ci",
        schema_version="1",
        sdk_version="test",
        protocol="protobuf",
    )


@pytest.mark.asyncio
async def test_postgres_accepts_full_protocol_release_identity(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant = f"width-{uuid.uuid4().hex}"
    value = "v" * 256
    try:
        async with factory() as session:
            session.add(Tenant(id=tenant, name="Synthetic width"))
            await session.flush()
            meta = metadata(tenant, "width").model_copy(
                update={"app_version": value, "app_build": value, "variant": value}
            )
            await insert_batch(session, meta, [event("width")])
            session.add(
                SymbolArtifact(
                    tenant_id=tenant,
                    artifact_type=ARTIFACT_TYPE_JAVA_MAPPING,
                    app_id=meta.app_id,
                    version_code="42",
                    app_build=value,
                    variant=value,
                    abi="",
                    build_id="",
                    checksum_sha256="a" * 64,
                    size_bytes=1,
                    storage_key="synthetic-width",
                    uploaded_by="test",
                )
            )
            session.add(
                ReleaseDecision(
                    tenant_id=tenant,
                    app_id=meta.app_id,
                    environment=meta.environment,
                    release_version=value,
                    decision="continue",
                    actor="test",
                    evidence_from_ms=1,
                    evidence_to_ms=2,
                    reason="synthetic width test",
                    evidence_json={},
                )
            )
            await session.commit()
        async with factory() as session:
            row = await session.scalar(select(InboxEvent).where(InboxEvent.tenant_id == tenant))
            assert row is not None and (row.app_version, row.app_build, row.variant) == (
                value,
                value,
                value,
            )
    finally:
        async with factory() as session:
            for model in (ReleaseDecision, SymbolArtifact, InboxEvent):
                await session.execute(delete(model).where(model.tenant_id == tenant))
            await session.execute(delete(Tenant).where(Tenant.id == tenant))
            await session.commit()


@pytest.mark.asyncio
async def test_concurrent_artifact_identity_has_one_fact_and_detects_conflict(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant_id = f"integration-{uuid.uuid4().hex}"
    async with factory() as session:
        session.add(Tenant(id=tenant_id, name="Integration"))
        await session.commit()
    identity = ArtifactIdentity(
        ARTIFACT_TYPE_JAVA_MAPPING,
        tenant_id,
        "integration.test",
        "42",
        "build-1",
        "release",
    )

    async def submit(checksum: str) -> tuple[bool, bool]:
        async with factory() as session:
            registration = await register_artifact(
                session,
                identity,
                StagedArtifact(Path("unused"), checksum, 100),
                identity.storage_key(checksum, "txt"),
                "integration-ci",
            )
            await session.commit()
            return registration.inserted, registration.conflict

    same = await asyncio.gather(submit("a" * 64), submit("a" * 64))
    assert sorted(same) == [(False, False), (True, False)]
    conflict = await submit("b" * 64)
    assert conflict == (False, True)
    async with factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(SymbolArtifact)
            .where(SymbolArtifact.tenant_id == tenant_id)
        )
        await session.execute(delete(SymbolArtifact).where(SymbolArtifact.tenant_id == tenant_id))
        await session.execute(delete(Tenant).where(Tenant.id == tenant_id))
        await session.commit()
    assert count == 1


@pytest.mark.asyncio
async def test_concurrent_duplicate_insert_has_one_postgres_fact(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant_id = f"integration-{uuid.uuid4().hex}"

    async def submit(request_id: str) -> int:
        async with factory() as session:
            result = await insert_batch(session, metadata(tenant_id, request_id), [event("same")])
            await session.commit()
            return result.inserted

    inserted = await asyncio.gather(submit("one"), submit("two"))
    async with factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(InboxEvent).where(InboxEvent.tenant_id == tenant_id)
        )
        await session.execute(delete(InboxEvent).where(InboxEvent.tenant_id == tenant_id))
        await session.commit()
    assert sorted(inserted) == [0, 1]
    assert count == 1


@pytest.mark.asyncio
async def test_concurrent_conflicting_insert_rejects_loser(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant_id = f"integration-{uuid.uuid4().hex}"

    async def submit(request_id: str, name: str) -> int | str:
        async with factory() as session:
            try:
                result = await insert_batch(
                    session,
                    metadata(tenant_id, request_id),
                    [event("same", name=name)],
                )
                await session.commit()
                return result.inserted
            except ApiError as error:
                await session.rollback()
                return error.code

    outcomes = await asyncio.gather(submit("one", "first"), submit("two", "second"))
    async with factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(InboxEvent).where(InboxEvent.tenant_id == tenant_id)
        )
        await session.execute(delete(InboxEvent).where(InboxEvent.tenant_id == tenant_id))
        await session.commit()
    assert sorted(outcomes, key=str) == [1, "event_id_conflict"]
    assert count == 1


@pytest.mark.asyncio
async def test_skip_locked_assigns_distinct_rows_to_concurrent_owners(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant_id = f"integration-{uuid.uuid4().hex}"
    async with factory() as session:
        await insert_batch(
            session,
            metadata(tenant_id, "seed"),
            [event("one"), event("two")],
        )
        await session.commit()

    first_session = factory()
    second_session = factory()
    try:
        first = await claim_batch(first_session, "owner-one", 1, 60, datetime.now(UTC))
        second = await claim_batch(second_session, "owner-two", 1, 60, datetime.now(UTC))
        assert len(first) == len(second) == 1
        assert first[0].id != second[0].id
        await first_session.commit()
        await second_session.commit()
    finally:
        await first_session.close()
        await second_session.close()
    async with factory() as session:
        await session.execute(delete(InboxEvent).where(InboxEvent.tenant_id == tenant_id))
        await session.commit()


@pytest.mark.asyncio
async def test_lease_expiry_is_fenced_by_database_clock_not_host_clock(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production fencing must use clock_timestamp(), never the worker host clock."""
    tenant_id = f"integration-{uuid.uuid4().hex}"
    async with factory() as session:
        await insert_batch(session, metadata(tenant_id, "fencing"), [event("fenced")])
        await session.commit()
    async with factory() as session:
        claimed = await claim_batch(session, "owner-one", 1, 60)
        assert len(claimed) == 1
        row_id = claimed[0].id
        await session.commit()

    # Expire the lease on the database clock, then skew the worker host clock far
    # into the past. A host-clock implementation would admit the stale owner.
    async with factory() as session:
        await session.execute(
            update(InboxEvent)
            .where(InboxEvent.id == row_id)
            .values(lease_expires_at=text("clock_timestamp() - interval '1 second'"))
        )
        await session.commit()

    class SkewedDatetime:
        @staticmethod
        def now(tz: object = None) -> datetime:
            return datetime(2020, 1, 1, tzinfo=UTC)

    monkeypatch.setattr("androidapm_server.db.leases.datetime", SkewedDatetime)
    async with factory() as session:
        assert not isinstance(lease_write_time(session), datetime)
        assert await mark_delivered(session, "owner-one", [row_id]) == 0
    async with factory() as session:
        reclaimed = await claim_batch(session, "owner-two", 1, 60)
        assert len(reclaimed) == 1 and reclaimed[0].id == row_id
        await session.commit()
    async with factory() as session:
        assert await mark_delivered(session, "owner-one", [row_id]) == 0
        assert await mark_delivered(session, "owner-two", [row_id]) == 1
    async with factory() as session:
        await session.execute(delete(InboxEvent).where(InboxEvent.tenant_id == tenant_id))
        await session.commit()


@pytest.mark.asyncio
async def test_postgres_reduces_host_integration_reports_in_sql(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """The window-function reduction must match the SQLite regression on real PostgreSQL."""
    tenant = f"host-{uuid.uuid4().hex}"
    started = "5b3bd3a7-08ea-4f07-9a47-e04ecaeef009"
    never_started = "b67f341b-d22d-4978-8a40-a036ae61cb16"
    key_ring = InstallationHmacKeyRing.parse(
        json.dumps({"v1": base64.b64encode(b"k" * 32).decode()}), "v1"
    )
    base_ms = 1_700_000_000_000

    def core(
        event_id: str, name: str, fields: dict[str, object], session_id: str, *, ms: int = base_ms
    ) -> ApmEvent:
        return ApmEvent(
            timestamp=ms,
            event_id=event_id,
            module="core",
            name=name,
            kind="METRIC",
            severity="INFO",
            priority="NORMAL",
            process_name="integration",
            thread_name="test",
            fields=fields,
            occurrence=OccurrenceContext(
                service_version="7.0.0",
                version_code="7",
                app_build="build-7",
                variant="release",
                installation_id="installation-1",
                session_id=session_id,
            ),
        )

    try:
        async with factory() as session:
            session.add(Tenant(id=tenant, name="Synthetic host integration"))
            await session.commit()
        async with factory() as session:
            await insert_batch(
                session,
                metadata(tenant, "host-integration"),
                [
                    core(
                        "start",
                        "session_start",
                        {"session_schema_version": 1, "session_count": 1},
                        started,
                    ),
                    core(
                        "older",
                        "host_integration",
                        {"integration_point": 0, "integration_state": 1},
                        started,
                        ms=base_ms - 5_000,
                    ),
                    core(
                        "newest",
                        "host_integration",
                        {"integration_point": 0, "integration_state": 4},
                        started,
                    ),
                    core(
                        "unregistered",
                        "host_integration",
                        {"integration_point": 9, "integration_state": 4},
                        started,
                    ),
                    core(
                        "no-start",
                        "host_integration",
                        {"integration_point": 1, "integration_state": 4},
                        never_started,
                    ),
                ],
                key_ring,
            )
            await session.commit()
        principal = QueryPrincipal(tenant, "key", "integration.test", "ci", "viewer", None)
        async with factory() as session:
            counts, started_sessions, invalid = await summarize_host_integrations(
                session, principal, base_ms - 60_000, base_ms + 60_000
            )
        assert started_sessions == 1 and invalid == 1
        assert [(count.point, count.state, count.session_count) for count in counts] == [(0, 4, 1)]
        assert counts[0].latest_snapshot_at_ms == base_ms
    finally:
        async with factory() as session:
            await session.execute(delete(InboxEvent).where(InboxEvent.tenant_id == tenant))
            await session.execute(delete(Tenant).where(Tenant.id == tenant))
            await session.commit()
