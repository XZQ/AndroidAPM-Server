"""Local product acceptance: real persistence, fixed scope, RBAC, CSRF, and transitions."""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from androidapm_server import admin
from androidapm_server.alerts import ALERT_RULE_LIMIT, deliver_once, evaluate_scope
from androidapm_server.config import Settings, get_settings
from androidapm_server.db.base import Base
from androidapm_server.db.inbox import insert_batch
from androidapm_server.db.models import (
    AlertDelivery,
    AlertInstance,
    AlertRule,
    AuditLog,
    InboxEvent,
    QueryKey,
    Tenant,
)
from androidapm_server.db.session import get_session
from androidapm_server.domain import ApmEvent, IdentityQuality, IngestMetadata, OccurrenceContext
from androidapm_server.identity import InstallationHmacKeyRing
from androidapm_server.main import create_app
from androidapm_server.normalization import normalize_event
from androidapm_server.performance import percentile
from androidapm_server.performance_catalog import PERFORMANCE_FIELDS
from androidapm_server.query_auth import QueryPrincipal, generate_query_key
from androidapm_server.remote_config import (
    REMOTE_CONFIG_MAX_BYTES,
    generate_signing_keypair,
    verify_envelope,
)

Factory = async_sessionmaker[AsyncSession]
BACKFILL_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/backfill_performance.py"
NOW = datetime.now(UTC)
NOW_MS = int(NOW.timestamp() * 1000)
WINDOW = {
    "newRelease": "2.0.0",
    "baselineRelease": "1.0.0",
    "fromMs": NOW_MS - 3600_000,
    "toMs": NOW_MS + 60_000,
}
HMAC = json.dumps({"v1": base64.b64encode(b"local-test-installation-key-32bytes").decode()})
PRINCIPAL = QueryPrincipal("a", "worker", "app", "local", "admin", None)


@pytest_asyncio.fixture
async def product() -> AsyncIterator[tuple[AsyncClient, Factory, dict[str, str], Settings]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    keys = {}
    async with factory() as session:
        session.add_all([Tenant(id="a", name="A"), Tenant(id="b", name="B")])
        for label, tenant, role in (
            ("admin", "a", "admin"),
            ("viewer", "a", "viewer"),
            ("investigator", "a", "investigator"),
            ("other", "b", "admin"),
        ):
            key_id, secret, hashed = generate_query_key()
            keys[label] = secret
            session.add(
                QueryKey(
                    key_id=key_id,
                    tenant_id=tenant,
                    key_hash=hashed,
                    app_id="app",
                    environment="local",
                    role=role,
                )
            )
        await session.commit()
    private, public = generate_signing_keypair()
    settings = Settings(
        _env_file=None,
        environment="test",
        installation_hmac_keys_json=HMAC,
        web_session_hmac_key_b64=base64.b64encode(b"web-test-key-material-32bytesxxxx").decode(),
        remote_config_signing_private_key_b64=private,
        notification_channels_json='{"test":{"url":"http://127.0.0.1:9999/hook"}}',
    )
    keys["public"] = public

    async def override_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app = create_app()
    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[get_settings] = lambda: settings
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, factory, keys, settings
    await engine.dispose()


def auth(keys: dict[str, str], role: str = "admin") -> dict[str, str]:
    return {"Authorization": f"Bearer {keys[role]}"}


async def emit(
    factory: Factory,
    *,
    tenant: str = "a",
    module: str = "launch",
    name: str = "cold_start",
    values: list[dict[str, Any]] | None = None,
    release: str = "2.0.0",
    at: datetime = NOW,
) -> None:
    key_ring = InstallationHmacKeyRing.parse(HMAC, "v1")
    async with factory() as session:
        count = await session.scalar(select(func.count()).select_from(AuditLog))
        events = [
            ApmEvent(
                timestamp=int(at.timestamp() * 1000),
                event_id=f"{tenant}-{module}-{count}-{index}-{release}",
                module=module,
                name=name,
                kind="METRIC",
                severity="INFO",
                priority="NORMAL",
                process_name="app",
                thread_name="main",
                fields=fields,
                occurrence=OccurrenceContext(
                    service_version=release,
                    version_code="1",
                    app_build="build",
                    variant="debug",
                    installation_id="installation",
                ),
            )
            for index, fields in enumerate(values or [{"launchDurationMs": 120}])
        ]
        await insert_batch(
            session,
            IngestMetadata(
                request_id="test",
                tenant_id=tenant,
                app_id="app",
                environment="local",
                schema_version="3",
                sdk_version="test",
                protocol="protobuf_v3",
            ),
            events,
            key_ring,
        )
        session.add(
            AuditLog(
                tenant_id=tenant,
                actor="test",
                action="fixture",
                object_type="event",
                result="success",
                details_json={},
            )
        )
        await session.commit()


@pytest.mark.parametrize("field", PERFORMANCE_FIELDS, ids=lambda field: field.id)
def test_every_reviewed_numeric_contract_normalizes_without_raw_indexing(field: Any) -> None:
    event = ApmEvent(
        timestamp=NOW_MS,
        event_id="contract",
        module=field.module,
        name=field.name,
        kind="METRIC",
        severity="INFO",
        priority="NORMAL",
        process_name="app",
        thread_name="main",
        fields={field.field: 0, "url": "https://secret/path"},
    )
    normalized = normalize_event(event).normalized_json
    assert normalized["registered_fields"][field.field] == 0
    assert "url" not in normalized["indexed_attributes"]
    assert percentile([100, 200, 300, 400], 0.95) == 385


async def test_performance_real_rows_quantiles_missing_zero_and_tenant_scope(product: Any) -> None:
    client, factory, keys, _ = product
    await emit(factory, values=[{"launchDurationMs": value} for value in (100, 200, 300, 400)])
    await emit(factory, release="1.0.0", values=[{"launchDurationMs": 100}])
    await emit(factory, tenant="b", values=[{"launchDurationMs": 99999}])
    response = await client.get(
        "/v1/query/performance", params=WINDOW, headers=auth(keys, "viewer")
    )
    assert response.status_code == 200, response.text
    metric = response.json()["metrics"][0]
    assert metric["current"]["sampleCount"] == 4
    assert metric["current"]["p95"] == 385
    assert metric["p95Delta"] == 285
    assert all(point["current"]["p95"] is None for point in response.json()["trend"][:-2])
    assert "installation" not in response.text and "99999" not in response.text
    assert (
        await client.get(
            "/v1/query/performance", params={**WINDOW, "tenantId": "b"}, headers=auth(keys)
        )
    ).status_code == 400
    await emit(factory, values=[{"launchDurationMs": 0}, {}, {"launchDurationMs": -1}])
    response = await client.get("/v1/query/performance", params=WINDOW, headers=auth(keys))
    observation = response.json()["metrics"][0]["current"]
    assert observation["state"] == "DEGRADED"
    assert observation["missingCount"] == 1 and observation["invalidCount"] == 1
    assert observation["minimum"] == 0


async def test_admin_keys_revoke_never_expose_hash_audit_secret_or_other_scope(
    product: Any,
) -> None:
    client, factory, keys, _ = product
    payload = {"kind": "query", "role": "viewer", "description": "test", "expiresDays": 1}
    for role in ("viewer", "investigator"):
        assert (
            await client.post("/v1/manage/keys", json=payload, headers=auth(keys, role))
        ).status_code == 403
    created = await client.post("/v1/manage/keys", json=payload, headers=auth(keys))
    assert created.status_code == 201, created.text
    value = created.json()
    assert (await client.get("/v1/manage/keys", headers=auth(keys, "other"))).json()["items"][0][
        "id"
    ] != value["id"]
    listed = await client.get("/v1/manage/keys", headers=auth(keys))
    assert value["secret"] not in listed.text and "key_hash" not in listed.text
    assert (
        await client.post(
            f"/v1/manage/keys/query/{value['id']}/revoke", headers=auth(keys, "other")
        )
    ).status_code == 404
    assert (
        await client.post(f"/v1/manage/keys/query/{value['id']}/revoke", headers=auth(keys))
    ).status_code == 200
    assert (
        await client.get(
            "/v1/manage/settings", headers={"Authorization": f"Bearer {value['secret']}"}
        )
    ).status_code == 401
    async with factory() as session:
        audits = (await session.scalars(select(AuditLog))).all()
        assert all(value["secret"] not in json.dumps(row.details_json) for row in audits)


async def test_web_management_csrf_and_scoped_audit(product: Any) -> None:
    client, _, keys, _ = product
    assert (
        await client.post("/v1/web/session", json={"queryKey": keys["admin"]})
    ).status_code == 200
    path = "/v1/manage/settings"
    assert (await client.put(path, json={"displayName": "Sample"})).status_code == 403
    csrf = client.cookies.get("androidapm_csrf")
    assert (
        await client.put(path, json={"displayName": "Sample"}, headers={"X-Apm-Csrf-Token": csrf})
    ).status_code == 200
    assert (await client.get(path)).json()["displayName"] == "Sample"
    assert any(
        item["action"] == "app.settings.update"
        for item in (await client.get("/v1/manage/audit")).json()["items"]
    )


async def test_signed_publish_and_rollback_are_new_revisions(product: Any) -> None:
    client, factory, keys, _ = product
    for payload in ({"apm.enabled": True}, {"apm.enabled": False}):
        assert (
            await client.post("/v1/manage/configs", json={"payload": payload}, headers=auth(keys))
        ).status_code == 201
    rolled = await client.post("/v1/manage/configs", json={"sourceRevision": 1}, headers=auth(keys))
    assert rolled.json()["revision"] == 3
    configs = (await client.get("/v1/manage/configs", headers=auth(keys))).json()
    assert configs["publicKey"] == keys["public"]
    assert configs["items"][0]["payload"] == {"apm.enabled": True}
    from androidapm_server.db.models import RemoteConfigVersion
    from androidapm_server.remote_config import SignedConfig

    async with factory() as session:
        row = await session.scalar(
            select(RemoteConfigVersion).where(RemoteConfigVersion.revision == 3)
        )
        signed = SignedConfig(
            row.revision,
            row.issued_at.replace(tzinfo=UTC),
            row.expires_at.replace(tzinfo=UTC),
            row.rollout_basis_points,
            row.payload_json,
            row.key_id,
            row.signature_b64,
        )
        verify_envelope(keys["public"], signed.envelope())
    assert (
        await client.post(
            "/v1/manage/configs", json={"sourceRevision": 1}, headers=auth(keys, "other")
        )
    ).status_code == 404


async def test_alert_firing_dedup_unknown_recovery_ack_and_retry_outbox(product: Any) -> None:
    client, factory, keys, settings = product
    rule = {
        "name": "Crash",
        "metric": "crash.count",
        "threshold": 0,
        "windowSeconds": 60,
        "channel": "test",
    }
    created = await client.post("/v1/alerts/rules", json=rule, headers=auth(keys))
    assert created.status_code == 201, created.text
    await emit(factory, module="crash", name="app_exit", values=[{"reasonCode": 1}])
    await client.post("/v1/alerts/evaluate", headers=auth(keys))
    assert (await client.get("/v1/alerts", headers=auth(keys))).json()["instances"] == []
    await emit(
        factory, module="crash", name="java_crash", values=[{"stackTrace": "at app.fn(Main.kt:1)"}]
    )
    for _ in range(2):
        assert (await client.post("/v1/alerts/evaluate", headers=auth(keys))).status_code == 200
    state = (await client.get("/v1/alerts", headers=auth(keys))).json()
    assert len(state["instances"]) == len(state["deliveries"]) == 1
    instance_id = state["instances"][0]["id"]
    assert (
        await client.post(
            f"/v1/alerts/instances/{instance_id}/acknowledge", headers=auth(keys, "other")
        )
    ).status_code == 404
    assert (
        await client.post(f"/v1/alerts/instances/{instance_id}/acknowledge", headers=auth(keys))
    ).status_code == 200
    async with factory() as session:
        await evaluate_scope(session, settings, PRINCIPAL, NOW + timedelta(minutes=5))
        await session.commit()
    state = (await client.get("/v1/alerts", headers=auth(keys))).json()
    assert state["rules"][0]["state"] == "INSUFFICIENT_DATA"
    assert state["instances"][0]["resolvedAt"] is None
    await emit(factory, at=NOW + timedelta(minutes=5))
    async with factory() as session:
        await evaluate_scope(session, settings, PRINCIPAL, NOW + timedelta(minutes=5, seconds=1))
        await session.commit()
    state = (await client.get("/v1/alerts", headers=auth(keys))).json()
    assert state["instances"][0]["resolvedAt"] is not None
    assert len(state["deliveries"]) == 2
    async with factory() as session:
        await session.execute(
            update(AlertDelivery).values(next_attempt_at=NOW - timedelta(seconds=1))
        )
        await session.commit()
    attempts: list[str] = []

    def transport(request: httpx.Request) -> httpx.Response:
        attempts.append(request.headers["Idempotency-Key"])
        return httpx.Response(503 if len(attempts) == 1 else 204)

    async with AsyncClient(transport=httpx.MockTransport(transport)) as outbound:
        assert await deliver_once(factory, settings, outbound)
        async with factory() as session:
            delivery = await session.get(AlertDelivery, 1)
            assert delivery.status == "RETRY" and delivery.attempt_count == 1
            delivery.next_attempt_at = NOW - timedelta(seconds=1)
            await session.commit()
        assert await deliver_once(factory, settings, outbound)
    assert attempts[0] == attempts[1]
    async with factory() as session:
        assert (await session.get(AlertDelivery, 1)).status == "DELIVERED"
        assert (await session.scalar(select(func.count()).select_from(AlertInstance))) == 1


async def test_invalid_channel_map_fails_one_row_without_aborting_delivery(product: Any) -> None:
    """A malformed channel map must not escape deliver_once after the claim committed.

    Regression: the ApiError(503) used to abort the whole cycle, leaving the claimed
    row in SENDING until lease expiry and skipping every other pending notification;
    each cycle then burned one attempt until RETRY_EXHAUSTED. The row must instead
    fail closed as CHANNEL_UNCONFIGURED while later rows still deliver.
    """
    client, factory, keys, settings = product
    created = await client.post(
        "/v1/alerts/rules",
        json={"name": "Crash", "metric": "crash.count", "threshold": 0, "channel": "test"},
        headers=auth(keys),
    )
    assert created.status_code == 201, created.text
    await emit(
        factory, module="crash", name="java_crash", values=[{"stackTrace": "at app.fn(Main.kt:1)"}]
    )
    assert (await client.post("/v1/alerts/evaluate", headers=auth(keys))).status_code == 200
    async with factory() as session:
        instance = await session.scalar(select(AlertInstance))
        assert instance is not None
        session.add(
            AlertDelivery(
                instance_id=instance.id,
                transition="RESOLVED",
                channel="test",
                status="PENDING",
                next_attempt_at=NOW - timedelta(seconds=1),
                payload_json={"probe": "second-row"},
            )
        )
        await session.execute(
            update(AlertDelivery)
            .where(AlertDelivery.transition == "FIRING")
            .values(next_attempt_at=NOW - timedelta(seconds=1))
        )
        await session.commit()
    settings.notification_channels_json = SecretStr("{not-json")
    requests: list[httpx.Request] = []

    def transport(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(204)

    async with AsyncClient(transport=httpx.MockTransport(transport)) as outbound:
        # Both rows are processed inside one call sequence; neither raises.
        assert await deliver_once(factory, settings, outbound)
        assert await deliver_once(factory, settings, outbound)
        assert not await deliver_once(factory, settings, outbound)
    assert requests == []
    async with factory() as session:
        rows = (await session.scalars(select(AlertDelivery).order_by(AlertDelivery.id))).all()
        assert [row.status for row in rows] == ["FAILED", "FAILED"]
        assert all(row.last_error == "CHANNEL_UNCONFIGURED" for row in rows)
        assert all(row.lease_owner is None and row.lease_expires_at is None for row in rows)
    # Once the operator fixes the map, a fresh transition still delivers normally.
    settings.notification_channels_json = SecretStr('{"test":{"url":"http://127.0.0.1:9999/hook"}}')
    async with factory() as session:
        # Re-arm one failed row in place; the unique (instance, transition, channel)
        # constraint forbids inserting a second FIRING row for the same episode.
        row = await session.get(AlertDelivery, 1)
        assert row is not None
        row.status, row.attempt_count = "PENDING", 0
        row.next_attempt_at = NOW - timedelta(seconds=1)
        await session.commit()
    async with AsyncClient(transport=httpx.MockTransport(transport)) as outbound:
        assert await deliver_once(factory, settings, outbound)
    assert len(requests) == 1
    async with factory() as session:
        row = await session.get(AlertDelivery, 1)
        assert row is not None and row.status == "DELIVERED"


async def test_count_alerts_stay_evaluable_when_window_exceeds_row_budget(product: Any) -> None:
    """Count metrics aggregate in SQL; a busy window must not silently stop alerting."""
    client, factory, keys, settings = product
    settings.query_max_rows = 2
    rule = {"name": "Crash", "metric": "crash.count", "threshold": 0, "windowSeconds": 3600}
    assert (await client.post("/v1/alerts/rules", json=rule, headers=auth(keys))).status_code == 201
    await emit(
        factory,
        module="crash",
        name="java_crash",
        values=[{"stackTrace": "at app.fn(Main.kt:1)"}] * 2,
    )
    await emit(factory, values=[{"launchDurationMs": 120}] * 3)
    assert (await client.post("/v1/alerts/evaluate", headers=auth(keys))).status_code == 200
    state = (await client.get("/v1/alerts", headers=auth(keys))).json()
    assert state["rules"][0]["state"] == "FIRING"
    assert state["rules"][0]["lastValue"] == 2
    assert state["rules"][0]["lastSampleCount"] == 5
    assert len(state["instances"]) == 1


async def test_p95_alert_rule_still_fails_closed_over_row_budget(product: Any) -> None:
    client, factory, keys, settings = product
    settings.query_max_rows = 1
    rule = {
        "name": "Launch",
        "metric": "launch.cold_start.launchDurationMs.p95",
        "threshold": 100,
        "windowSeconds": 3600,
    }
    assert (await client.post("/v1/alerts/rules", json=rule, headers=auth(keys))).status_code == 201
    await emit(factory, values=[{"launchDurationMs": 120}, {"launchDurationMs": 130}])
    blocked = await client.post("/v1/alerts/evaluate", headers=auth(keys))
    assert blocked.status_code == 422
    assert blocked.json()["code"] == "query_row_limit"


async def test_p95_alert_filters_by_event_and_isolated_budget_preserves_sibling_rules(
    product: Any,
) -> None:
    """A p95 rule scans only its own event, and background isolation preserves sibling rules."""
    from androidapm_server.alerts import evaluate_scope

    client, factory, keys, settings = product
    settings.query_max_rows = 2
    p95_rule = {
        "name": "Launch P95",
        "metric": "launch.cold_start.launchDurationMs.p95",
        "threshold": 100,
        "windowSeconds": 3600,
    }
    count_rule = {
        "name": "Crash Count",
        "metric": "crash.count",
        "threshold": 0,
        "windowSeconds": 3600,
    }
    resp_count = await client.post("/v1/alerts/rules", json=count_rule, headers=auth(keys))
    resp_p95 = await client.post("/v1/alerts/rules", json=p95_rule, headers=auth(keys))
    assert resp_count.status_code == 201 and resp_p95.status_code == 201
    # 5 unrelated network events must not trip the Launch P95 rule's row budget of 2.
    await emit(factory, module="network", name="network_request", values=[{"durationMs": 50}] * 5)
    await emit(factory, values=[{"launchDurationMs": 120}, {"launchDurationMs": 130}])
    assert (await client.post("/v1/alerts/evaluate", headers=auth(keys))).status_code == 200
    # Overflow Launch P95 itself and add a crash; isolated evaluation must still fire Crash Count.
    await emit(factory, values=[{"launchDurationMs": 140}])
    await emit(
        factory,
        module="crash",
        name="java_crash",
        values=[{"stackTrace": "at app.fn(Main.kt:1)"}],
    )
    async with factory() as session:
        evaluated = await evaluate_scope(
            session,
            settings,
            PRINCIPAL,
            isolate_budget_errors=True,
        )
        await session.commit()
    assert evaluated == 1
    state = (await client.get("/v1/alerts", headers=auth(keys))).json()
    by_name = {rule["name"]: rule for rule in state["rules"]}
    assert by_name["Crash Count"]["state"] == "FIRING"


async def test_manual_evaluate_isolates_budget_blocked_p95_like_the_background_loop(
    product: Any,
) -> None:
    """The admin trigger must not roll back sibling count rules on one blocked p95 window."""
    client, factory, keys, settings = product
    settings.query_max_rows = 2
    for rule in (
        {"name": "Crash Count", "metric": "crash.count", "threshold": 0, "windowSeconds": 3600},
        {
            "name": "Launch P95",
            "metric": "launch.cold_start.launchDurationMs.p95",
            "threshold": 100,
            "windowSeconds": 3600,
        },
    ):
        created = await client.post("/v1/alerts/rules", json=rule, headers=auth(keys))
        assert created.status_code == 201
    await emit(factory, values=[{"launchDurationMs": 120}] * 3)
    await emit(
        factory,
        module="crash",
        name="java_crash",
        values=[{"stackTrace": "at app.fn(Main.kt:1)"}],
    )
    response = await client.post("/v1/alerts/evaluate", headers=auth(keys))
    assert response.status_code == 200
    assert response.json() == {"evaluated": 1}
    state = (await client.get("/v1/alerts", headers=auth(keys))).json()
    by_name = {rule["name"]: rule for rule in state["rules"]}
    assert by_name["Crash Count"]["state"] == "FIRING"
    assert by_name["Launch P95"]["state"] == "NO_DATA"


async def test_alerts_read_tolerates_malformed_channels_and_edit_resets_sample_count(
    product: Any,
) -> None:
    client, factory, keys, settings = product
    rule = {"name": "Crash", "metric": "crash.count", "threshold": 5, "windowSeconds": 3600}
    created = await client.post("/v1/alerts/rules", json=rule, headers=auth(keys))
    assert created.status_code == 201
    rule_id = created.json()["id"]
    await emit(factory, values=[{"launchDurationMs": 120}] * 2)
    assert (await client.post("/v1/alerts/evaluate", headers=auth(keys))).status_code == 200
    edited = await client.put(
        f"/v1/alerts/rules/{rule_id}",
        json={**rule, "threshold": 10},
        headers=auth(keys),
    )
    assert edited.status_code == 200
    assert edited.json()["lastSampleCount"] == 0
    settings.notification_channels_json = SecretStr("{not-json")
    readable = await client.get("/v1/alerts", headers=auth(keys))
    assert readable.status_code == 200
    assert readable.json()["channels"] == []


async def test_signed_alert_thresholds_respect_metric_unit_bounds(product: Any) -> None:
    client, _factory, keys, _settings = product
    ratio_ok = await client.post(
        "/v1/alerts/rules",
        json={
            "name": "Heap shrink",
            "metric": "gc_monitor.memory_churn.heapGrowth.p95",
            "comparison": "lt",
            "threshold": -0.25,
            "windowSeconds": 3600,
        },
        headers=auth(keys),
    )
    assert ratio_ok.status_code == 201
    status_ok = await client.post(
        "/v1/alerts/rules",
        json={
            "name": "Transport error sentinel",
            "metric": "network.network_error.statusCode.p95",
            "comparison": "lt",
            "threshold": -1,
            "windowSeconds": 3600,
        },
        headers=auth(keys),
    )
    assert status_ok.status_code == 201
    neg_count = await client.post(
        "/v1/alerts/rules",
        json={
            "name": "Invalid negative count",
            "metric": "crash.count",
            "threshold": -1,
            "windowSeconds": 3600,
        },
        headers=auth(keys),
    )
    assert neg_count.status_code == 422


async def test_count_alert_release_scope_ignores_other_and_batch_declared_releases(
    product: Any,
) -> None:
    client, factory, keys, _ = product
    rule = {
        "name": "Crash",
        "metric": "crash.count",
        "threshold": 0,
        "windowSeconds": 3600,
        "releaseVersion": "2.0.0",
    }
    assert (await client.post("/v1/alerts/rules", json=rule, headers=auth(keys))).status_code == 201
    await emit(
        factory, module="crash", name="java_crash", values=[{"stackTrace": "at app.fn(Main.kt:1)"}]
    )
    await emit(
        factory,
        module="crash",
        name="java_crash",
        values=[{"stackTrace": "at app.fn(Main.kt:1)"}] * 2,
        release="3.0.0",
    )
    async with factory() as session:
        await insert_batch(
            session,
            IngestMetadata(
                request_id="v2-declared",
                tenant_id="a",
                app_id="app",
                environment="local",
                schema_version="2",
                sdk_version="test",
                protocol="protobuf_v2",
                app_version="2.0.0",
                installation_id="installation",
            ),
            [
                ApmEvent(
                    timestamp=NOW_MS,
                    event_id="batch-declared-crash",
                    module="crash",
                    name="java_crash",
                    kind="ALERT",
                    severity="FATAL",
                    priority="CRITICAL",
                    process_name="app",
                    thread_name="main",
                    fields={"stackTrace": "at app.fn(Main.kt:1)"},
                )
            ],
            InstallationHmacKeyRing.parse(HMAC, "v1"),
        )
        await session.commit()
    assert (await client.post("/v1/alerts/evaluate", headers=auth(keys))).status_code == 200
    state = (await client.get("/v1/alerts", headers=auth(keys))).json()
    assert state["rules"][0]["lastValue"] == 1
    assert state["rules"][0]["lastSampleCount"] == 1


async def test_alert_rule_limit_is_enforced(product: Any) -> None:
    client, factory, keys, _ = product
    async with factory() as session:
        for index in range(ALERT_RULE_LIMIT):
            session.add(
                AlertRule(
                    tenant_id="a",
                    app_id="app",
                    environment="local",
                    name=f"rule-{index}",
                    metric="crash.count",
                    comparison="gt",
                    threshold=1,
                    min_samples=1,
                    window_seconds=900,
                )
            )
        await session.commit()
    blocked = await client.post(
        "/v1/alerts/rules",
        json={"name": "overflow", "metric": "crash.count", "threshold": 0, "windowSeconds": 60},
        headers=auth(keys),
    )
    assert blocked.status_code == 422
    assert blocked.json()["code"] == "alert_rule_limit"


async def test_cli_audits_are_visible_in_scoped_management_trail(
    product: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CLI credential/config actions must not disappear from the scoped audit UI."""
    client, factory, keys, settings = product
    monkeypatch.setattr(admin, "get_session_factory", lambda: factory)
    monkeypatch.setattr(admin, "get_settings", lambda: settings)
    await admin.create_ci_key(
        argparse.Namespace(
            tenant_id="a",
            tenant_name="A",
            app_id="app",
            description="CI pipeline",
            expires_days=None,
        )
    )
    payload_file = tmp_path / "payload.json"
    payload_file.write_text('{"flag": true}', encoding="utf-8")
    revision = await admin.publish_config(
        argparse.Namespace(
            tenant_id="a",
            app_id="app",
            environment="local",
            payload=payload_file,
            expires_hours=24,
            rollout_basis_points=10_000,
            created_by="local-admin-cli",
        )
    )
    assert revision == 1

    audit = (await client.get("/v1/manage/audit", headers=auth(keys))).json()["items"]
    actions = {(item["action"], item["objectType"]) for item in audit}
    assert ("credential.create", "ci_key") in actions
    assert ("config.publish", "remote_config") in actions


async def test_tenant_wide_cli_audits_stay_visible_to_every_scoped_admin(product: Any) -> None:
    """A CLI requeue without --app-id must not vanish from each app admin's audit trail."""
    client, factory, keys, _ = product
    async with factory() as session:
        session.add_all(
            [
                AuditLog(
                    tenant_id="a",
                    actor="admin-cli:ops",
                    action="inbox.dead_letter.requeue",
                    object_type="inbox_batch",
                    result="success",
                    details_json={"app_id": None, "environment": "local", "requeued_count": 3},
                ),
                AuditLog(
                    tenant_id="a",
                    actor="admin-cli:ops",
                    action="inbox.dead_letter.requeue",
                    object_type="inbox_batch",
                    result="success",
                    details_json={"app_id": None, "environment": None, "requeued_count": 1},
                ),
                AuditLog(
                    tenant_id="a",
                    actor="someone",
                    action="credential.create",
                    object_type="query_key",
                    result="success",
                    details_json={"app_id": "other-app", "environment": "local"},
                ),
            ]
        )
        await session.commit()
    items = (await client.get("/v1/manage/audit", headers=auth(keys))).json()["items"]
    assert [item["actor"] for item in items].count("admin-cli:ops") == 2
    assert all(item["actor"] != "someone" for item in items)


async def test_cli_publish_config_enforces_the_web_payload_limit(
    product: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Both publish paths must bound what every client later downloads."""
    _, factory, _, settings = product
    monkeypatch.setattr(admin, "get_session_factory", lambda: factory)
    monkeypatch.setattr(admin, "get_settings", lambda: settings)
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps({"blob": "x" * REMOTE_CONFIG_MAX_BYTES}), encoding="utf-8")
    with pytest.raises(ValueError, match="exceeds"):
        await admin.publish_config(
            argparse.Namespace(
                tenant_id="a",
                app_id="app",
                environment="local",
                payload=payload_file,
                expires_hours=24,
                rollout_basis_points=10_000,
                created_by="local-admin-cli",
            )
        )
    async with factory() as session:
        assert (
            await session.scalar(select(AuditLog).where(AuditLog.action == "config.publish"))
            is None
        )


async def test_cli_requeue_rejects_a_blank_actor_before_touching_rows(
    product: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty operator must not pass the audit guard as ``admin-cli:``."""
    _, factory, _, settings = product
    monkeypatch.setattr(admin, "get_session_factory", lambda: factory)
    monkeypatch.setattr(admin, "get_settings", lambda: settings)
    with pytest.raises(ValueError, match="actor"):
        await admin.requeue_dead_letters(
            argparse.Namespace(
                tenant_id="a",
                actor="   ",
                app_id="app",
                environment="local",
                event_ids=None,
                limit=10,
            )
        )
    async with factory() as session:
        assert (
            await session.scalar(
                select(AuditLog).where(AuditLog.action == "inbox.dead_letter.requeue")
            )
            is None
        )


async def test_performance_unknown_gc_sentinels_never_make_zero_and_limits(product: Any) -> None:
    client, factory, keys, settings = product
    await emit(
        factory,
        module="gc_monitor",
        name="memory_churn",
        values=[
            {
                "allocationRateKiBPerSec": 0,
                "allocationRateAvailable": False,
            }
        ],
    )
    response = await client.get("/v1/query/performance", params=WINDOW, headers=auth(keys))
    gc = next(
        item for item in response.json()["metrics"] if item["field"] == "allocationRateKiBPerSec"
    )
    assert gc["current"]["state"] == "UNAVAILABLE" and gc["current"]["p95"] is None
    settings.query_max_rows = 1
    await emit(factory)
    response = await client.get("/v1/query/performance", params=WINDOW, headers=auth(keys))
    assert response.status_code == 422 and response.json()["code"] == "query_row_limit"


async def test_finite_large_observations_do_not_overflow_the_response(product: Any) -> None:
    client, factory, keys, _ = product
    await emit(factory, values=[{"launchDurationMs": 1e308}, {"launchDurationMs": 1e308}])
    response = await client.get("/v1/query/performance", params=WINDOW, headers=auth(keys))
    assert response.status_code == 200, response.text
    observation = response.json()["metrics"][0]["current"]
    assert observation["mean"] == observation["p95"] == 1e308


async def test_silence_keeps_episodes_and_utc_timestamps_without_delivering(product: Any) -> None:
    client, factory, keys, settings = product
    definition = {"name": "Muted", "metric": "crash.count", "threshold": 0, "channel": "test"}
    rule = (await client.post("/v1/alerts/rules", json=definition, headers=auth(keys))).json()
    response = await client.post(
        f"/v1/alerts/rules/{rule['id']}/silence", json={"minutes": 60}, headers=auth(keys)
    )
    assert response.status_code == 200
    assert datetime.fromisoformat(response.json()["silenceUntil"]).utcoffset() == timedelta(0)
    await emit(factory, module="crash", name="java_crash")
    async with factory() as session:
        await evaluate_scope(session, settings, PRINCIPAL, NOW + timedelta(seconds=1))
        await session.commit()
    state = (await client.get("/v1/alerts", headers=auth(keys))).json()
    assert state["rules"][0]["state"] == "FIRING"
    assert datetime.fromisoformat(state["rules"][0]["evaluatedAt"]).utcoffset() == timedelta(0)
    assert datetime.fromisoformat(state["instances"][0]["triggeredAt"]).utcoffset() == timedelta(0)
    assert state["deliveries"][0]["status"] == "SUPPRESSED"
    assert (
        await client.put(
            f"/v1/alerts/rules/{rule['id']}",
            json={**definition, "threshold": 100},
            headers=auth(keys),
        )
    ).status_code == 409
    await client.post(
        f"/v1/alerts/rules/{rule['id']}/silence", json={"minutes": 0}, headers=auth(keys)
    )
    async with AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204))) as out:
        assert not await deliver_once(factory, settings, out)
    assert len(state["instances"]) == 1


async def test_alert_counts_ignore_batch_declared_events_even_without_a_release(
    product: Any,
) -> None:
    """Legacy batch-declared uploads must neither fire nor pad an unscoped alert rule."""
    client, factory, keys, settings = product
    await client.post(
        "/v1/alerts/rules",
        json={"name": "Scoped population", "metric": "crash.count", "threshold": 0},
        headers=auth(keys),
    )
    legacy = ApmEvent(
        timestamp=NOW_MS,
        event_id="legacy-batch-crash",
        module="crash",
        name="java_crash",
        kind="ALERT",
        severity="ERROR",
        priority="CRITICAL",
        process_name="app",
        thread_name="main",
        fields={"stackTrace": "at legacy.Upload.run(Upload.kt:1)"},
    )
    async with factory() as session:
        await insert_batch(
            session,
            IngestMetadata(
                request_id="legacy",
                tenant_id="a",
                app_id="app",
                environment="local",
                schema_version="2",
                sdk_version="test",
                app_version="2.0.0",
                protocol="protobuf_envelope_v2",
                release_identity_quality=IdentityQuality.BATCH_DECLARED,
                installation_identity_quality=IdentityQuality.BATCH_DECLARED,
                installation_id="legacy-installation",
            ),
            [legacy],
            InstallationHmacKeyRing.parse(HMAC, "v1"),
        )
        await session.commit()
    async with factory() as session:
        await evaluate_scope(session, settings, PRINCIPAL, NOW + timedelta(seconds=1))
        await session.commit()
    state = (await client.get("/v1/alerts", headers=auth(keys))).json()
    assert state["rules"][0]["state"] == "INSUFFICIENT_DATA" and state["instances"] == []
    await emit(factory, module="crash", name="java_crash")
    async with factory() as session:
        await evaluate_scope(session, settings, PRINCIPAL, NOW + timedelta(seconds=1))
        await session.commit()
    state = (await client.get("/v1/alerts", headers=auth(keys))).json()
    assert state["rules"][0]["state"] == "FIRING"
    assert state["rules"][0]["lastSampleCount"] == 1


async def test_disabling_a_firing_rule_closes_its_episode_without_a_notification(
    product: Any,
) -> None:
    """A disabled rule is never evaluated again, so its open episode must not linger."""
    client, factory, keys, settings = product
    definition = {"name": "Retired", "metric": "crash.count", "threshold": 0, "channel": "test"}
    rule = (await client.post("/v1/alerts/rules", json=definition, headers=auth(keys))).json()
    await emit(factory, module="crash", name="java_crash")
    async with factory() as session:
        await evaluate_scope(session, settings, PRINCIPAL, NOW + timedelta(seconds=1))
        await session.commit()
    firing = (await client.get("/v1/alerts", headers=auth(keys))).json()
    assert len(firing["deliveries"]) == 1 and firing["deliveries"][0]["transition"] == "FIRING"
    instance_id = firing["instances"][0]["id"]

    disabled = await client.put(
        f"/v1/alerts/rules/{rule['id']}",
        json={**definition, "enabled": False},
        headers=auth(keys),
    )
    assert disabled.status_code == 200 and disabled.json()["activeInstanceId"] is None
    async with factory() as session:
        instance = await session.get(AlertInstance, instance_id)
        assert instance is not None and instance.resolved_at is not None
        assert instance.evidence_json["resolvedBy"] == "RULE_DISABLED"
    retired = (await client.get("/v1/alerts", headers=auth(keys))).json()
    assert len(retired["deliveries"]) == 1
    # With no open episode the definition is editable again without re-enabling the rule.
    edited = await client.put(
        f"/v1/alerts/rules/{rule['id']}",
        json={**definition, "enabled": False, "threshold": 5},
        headers=auth(keys),
    )
    assert edited.status_code == 200 and edited.json()["threshold"] == 5


@pytest.mark.parametrize("stolen", [False, True], ids=["expired-lease", "new-owner"])
async def test_outbox_completion_cannot_overwrite_a_lost_lease(product: Any, stolen: bool) -> None:
    client, factory, keys, settings = product
    await client.post(
        "/v1/alerts/rules",
        json={"name": "Fenced", "metric": "crash.count", "threshold": 0, "channel": "test"},
        headers=auth(keys),
    )
    await emit(factory, module="crash", name="java_crash")
    async with factory() as session:
        await evaluate_scope(session, settings, PRINCIPAL, NOW + timedelta(seconds=1))
        await session.execute(
            update(AlertDelivery).values(next_attempt_at=NOW - timedelta(seconds=1))
        )
        await session.commit()

    async def transport(_: httpx.Request) -> httpx.Response:
        async with factory() as session:
            changes = (
                {"lease_owner": "replacement-owner"}
                if stolen
                else {"lease_expires_at": datetime.now(UTC) - timedelta(seconds=1)}
            )
            await session.execute(update(AlertDelivery).values(**changes))
            await session.commit()
        return httpx.Response(204)

    async with AsyncClient(transport=httpx.MockTransport(transport)) as out:
        assert await deliver_once(factory, settings, out)
    async with factory() as session:
        row = await session.scalar(select(AlertDelivery))
        assert row is not None and row.status == "SENDING" and row.delivered_at is None
        if stolen:
            assert row.lease_owner == "replacement-owner"


@pytest.mark.parametrize("value", ["", "  "])
def test_empty_signing_environment_is_unconfigured(value: str) -> None:
    assert (
        Settings(
            _env_file=None, remote_config_signing_private_key_b64=value
        ).remote_config_signing_private_key_b64
        is None
    )


async def test_historical_projection_upgrade_preserves_identity_and_expired_evidence(
    product: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = importlib.util.spec_from_file_location("product_backfill", BACKFILL_SCRIPT)
    assert spec is not None and spec.loader is not None
    backfill_performance = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backfill_performance)

    _, factory, _, _ = product
    await emit(factory, values=[{"launchDurationMs": 123}, {"launchDurationMs": 456}])
    async with factory() as session:
        rows = (await session.scalars(select(InboxEvent).order_by(InboxEvent.id))).all()
        snapshot = {
            key: getattr(rows[0], key)
            for key in (
                "payload_json",
                "payload_sha256",
                "event_id",
                "occurrence_timestamp_ms",
                "received_at",
            )
        }
        for row in rows:
            row.normalization_version = 2
            row.normalized_json = {"registered_fields": {}, "field_states": {}}
        rows[1].raw_pruned_at = NOW
        await session.commit()
    monkeypatch.setattr(backfill_performance, "get_session_factory", lambda: factory)
    assert await backfill_performance.backfill() == 1
    assert await backfill_performance.backfill() == 0
    async with factory() as session:
        rows = (await session.scalars(select(InboxEvent).order_by(InboxEvent.id))).all()
        assert rows[0].normalization_version == 4
        assert rows[0].normalized_json["registered_fields"]["launchDurationMs"] == 123
        assert all(getattr(rows[0], key) == value for key, value in snapshot.items())
        assert rows[1].normalization_version == 2
        assert rows[1].normalized_json["registered_fields"] == {}


@pytest.mark.parametrize("live_lease", [False, True])
async def test_outbox_crashed_final_attempt_is_not_sent_again(
    product: Any, live_lease: bool
) -> None:
    """A consumed attempt survives crashes; an active final owner is never fenced out early."""
    client, factory, keys, settings = product
    await client.post(
        "/v1/alerts/rules",
        json={"name": "Bounded", "metric": "crash.count", "threshold": 0, "channel": "test"},
        headers=auth(keys),
    )
    await emit(factory, module="crash", name="java_crash")
    async with factory() as session:
        await evaluate_scope(session, settings, PRINCIPAL, NOW + timedelta(seconds=1))
        await session.execute(
            update(AlertDelivery).values(
                status="SENDING",
                attempt_count=settings.notification_max_attempts,
                lease_owner="crashed-final-owner",
                lease_expires_at=datetime.now(UTC) + timedelta(seconds=60 if live_lease else -60),
                next_attempt_at=NOW - timedelta(seconds=1),
            )
        )
        await session.commit()
    requests: list[httpx.Request] = []

    def transport(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(204)

    async with AsyncClient(transport=httpx.MockTransport(transport)) as outbound:
        assert await deliver_once(factory, settings, outbound) is (not live_lease)
    assert requests == []
    async with factory() as session:
        row = await session.scalar(select(AlertDelivery))
        assert row is not None
        assert row.attempt_count == settings.notification_max_attempts
        assert row.status == ("SENDING" if live_lease else "FAILED")
        assert row.lease_owner == ("crashed-final-owner" if live_lease else None)
        if not live_lease:
            assert row.last_error == "RETRY_EXHAUSTED"


async def test_dead_letter_requeue_endpoint_enforces_admin_scope_and_audits(
    product: Any,
) -> None:
    client, factory, keys, _ = product
    await emit(factory, module="crash", name="java_crash", values=[{"stackTrace": "at a.B(C:1)"}])
    async with factory() as session:
        await session.execute(
            update(InboxEvent).values(
                status="dead_letter",
                attempt_count=4,
                last_error_code="otlp_timeout",
                export_signal_states_json={"logs": "delivered", "metrics": "failed"},
            )
        )
        await session.commit()

    forbidden = await client.post(
        "/v1/manage/dead-letters/requeue",
        json={"limit": 10},
        headers=auth(keys, "investigator"),
    )
    assert forbidden.status_code == 403

    response = await client.post(
        "/v1/manage/dead-letters/requeue",
        json={"limit": 10},
        headers=auth(keys, "admin"),
    )
    assert response.status_code == 200
    assert response.json() == {"requeuedCount": 1}

    async with factory() as session:
        row = await session.scalar(select(InboxEvent))
    assert row is not None
    assert row.status == "pending"
    assert row.attempt_count == 0
    assert row.export_signal_states_json == {"logs": "delivered", "metrics": "pending"}

    audit = (await client.get("/v1/manage/audit", headers=auth(keys, "admin"))).json()["items"]
    assert any(item["action"] == "inbox.dead_letter.requeue" for item in audit)


async def test_dead_letter_requeue_rejects_empty_or_blank_event_ids(product: Any) -> None:
    """A targeted replay request with degenerate eventIds must 422, not requeue the whole scope."""
    client, factory, keys, _ = product
    await emit(factory, module="crash", name="java_crash", values=[{"stackTrace": "at a.B(C:1)"}])
    async with factory() as session:
        await session.execute(update(InboxEvent).values(status="dead_letter", attempt_count=4))
        await session.commit()

    for body in ({"eventIds": []}, {"eventIds": ["   "]}, {"eventIds": ["real-id", " "]}):
        response = await client.post(
            "/v1/manage/dead-letters/requeue",
            json=body,
            headers=auth(keys, "admin"),
        )
        assert response.status_code == 422, body

    async with factory() as session:
        row = await session.scalar(select(InboxEvent))
    assert row is not None
    assert row.status == "dead_letter"
    assert row.attempt_count == 4


async def test_cli_requeue_dead_letters_uses_the_shared_session_factory(
    product: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admin CLI wrapper must call the zero-argument cached session factory."""
    _, factory, _, settings = product
    await emit(factory, module="crash", name="java_crash", values=[{"stackTrace": "at a.B(C:1)"}])
    async with factory() as session:
        await session.execute(update(InboxEvent).values(status="dead_letter", attempt_count=4))
        await session.commit()
    monkeypatch.setattr(admin, "get_session_factory", lambda: factory)
    monkeypatch.setattr(admin, "get_settings", lambda: settings)
    count = await admin.requeue_dead_letters(
        argparse.Namespace(
            tenant_id="a",
            actor="operator",
            app_id="app",
            environment="local",
            event_ids=None,
            limit=10,
        )
    )
    assert count == 1
    async with factory() as session:
        row = await session.scalar(select(InboxEvent))
    assert row is not None
    assert row.status == "pending"
