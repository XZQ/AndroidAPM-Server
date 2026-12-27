from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import httpx

from androidapm_server.db.models import InboxEvent, SymbolizationJob
from androidapm_server.otlp.logs import build_logs_request
from androidapm_server.performance_catalog import DIMENSION_FIELDS, PERFORMANCE_FIELDS
from androidapm_server.signoz.assets import find_named_id, load_assets, sync_assets

ROOT = Path(__file__).resolve().parents[1]


def test_checked_in_signoz_assets_have_current_schema_and_stable_names() -> None:
    dashboards = load_assets(ROOT / "deploy" / "signoz" / "dashboards")
    alerts = load_assets(ROOT / "deploy" / "signoz" / "alerts")
    assert dashboards and alerts
    assert all(item["schemaVersion"] == "v6" for item in dashboards)
    assert all(item["schemaVersion"] == "v2alpha1" for item in alerts)
    assert len({item["name"] for item in dashboards}) == len(dashboards)
    assert len({item["alert"] for item in alerts}) == len(alerts)
    # A parse/serialize round trip also rejects trailing or non-JSON content.
    json.dumps(dashboards + alerts)


def test_checked_in_assets_use_exact_runtime_events_and_stay_unrouted() -> None:
    dashboards = load_assets(ROOT / "deploy" / "signoz" / "dashboards")
    alerts = load_assets(ROOT / "deploy" / "signoz" / "alerts")
    rendered_dashboards = json.dumps(dashboards, sort_keys=True)
    rendered_alerts = json.dumps(alerts, sort_keys=True)
    assert "sdk_health_report" not in rendered_dashboards + rendered_alerts
    assert "android.apm.module = 'core' AND android.apm.name = 'sdk_health'" in (
        rendered_dashboards
    )
    assert "android.apm.module = 'crash' AND android.apm.name = 'java_crash'" in (
        rendered_dashboards
    )
    assert "android.apm.module = 'anr' AND android.apm.name = 'anr_detected'" in (
        rendered_dashboards
    )
    assert "android.apm.release_identity_quality = 'OCCURRENCE_BOUND'" in rendered_alerts
    assert {alert["labels"]["production_ready"] for alert in alerts} == {"false"}
    assert all(
        threshold["channels"] == []
        for alert in alerts
        for threshold in alert["condition"]["thresholds"]["spec"]
    )


def test_asset_field_attributes_exist_in_the_exporter_allow_list() -> None:
    """A typo in a dashboard/alert field attribute would silently match nothing."""
    dashboards = load_assets(ROOT / "deploy" / "signoz" / "dashboards")
    alerts = load_assets(ROOT / "deploy" / "signoz" / "alerts")
    rendered = json.dumps(dashboards + alerts, sort_keys=True)
    referenced = set(re.findall(r"android\.apm\.field\.([A-Za-z0-9_.]+)", rendered))
    registered = {field.field for field in (*PERFORMANCE_FIELDS, *DIMENSION_FIELDS)}
    assert referenced, "assets must reference at least one registered field"
    assert referenced <= registered, referenced - registered
    # Derive base attributes directly from build_logs_request() so exporter drift fails tests.
    sample = InboxEvent(
        tenant_id="tenant",
        event_id="evt-1",
        app_id="app",
        environment="test",
        schema_version="3",
        sdk_version="1.0.0",
        protocol="protobuf_envelope_v3",
        scope_identity_quality="AUTHENTICATED",
        release_identity_quality="OCCURRENCE_BOUND",
        installation_identity_quality="OCCURRENCE_BOUND",
        installation_hmac="hmac-value",
        installation_hmac_key_version="v1",
        event_timestamp_ms=1_700_000_000_000,
        occurrence_timestamp_ms=1_700_000_000_000,
        timestamp_quality="OCCURRENCE",
        normalization_version=4,
        incident_fingerprint="fp-1",
        payload_json={
            "module": "crash",
            "name": "java_crash",
            "kind": "ALERT",
            "severity": "FATAL",
            "priority": "CRITICAL",
            "thread_name": "main",
            "scene": "Home",
            "foreground": True,
        },
        payload_sha256="a" * 64,
        normalized_json={"indexed_attributes": {}},
        request_id="req-1",
        received_at=datetime(2026, 12, 27, tzinfo=UTC),
    )
    sample.symbolization_job = SymbolizationJob(
        tenant_id="tenant",
        event_id="evt-1",
        job_type="java",
        status="symbolized",
        input_sha256="b" * 64,
        fingerprint_sha256="c" * 64,
        tool_name="retrace",
        tool_version="1.0",
    )
    exported = build_logs_request([sample])
    base_attributes = {
        attr.key
        for resource_log in exported.resource_logs
        for scope_log in resource_log.scope_logs
        for record in scope_log.log_records
        for attr in record.attributes
        if attr.key.startswith("android.apm.") and not attr.key.startswith("android.apm.field.")
    }
    referenced_base = {
        f"android.apm.{name}"
        for name in re.findall(r"android\.apm\.([a-z][a-z0-9_.]*)", rendered)
        if not name.startswith("field.")
    }
    assert referenced_base <= base_attributes, referenced_base - base_attributes


def test_finds_named_id_inside_api_envelopes() -> None:
    envelope = {"status": "success", "data": {"items": [{"id": "123", "name": "target"}]}}
    assert find_named_id(envelope, "name", "target") == "123"
    assert find_named_id(envelope, "name", "missing") is None


def test_sync_updates_existing_dashboard_and_creates_new_alert() -> None:
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/api/v2/dashboards":
            return httpx.Response(200, json={"data": [{"id": "dashboard-id", "name": "dash"}]})
        if request.method == "GET" and request.url.path == "/api/v2/rules":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(201, json={"status": "success"})

    with httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url="http://signoz",
    ) as client:
        actions = sync_assets(
            client,
            [{"name": "dash", "schemaVersion": "v6", "tags": [], "spec": {}}],
            [{"alert": "alert", "schemaVersion": "v2alpha1"}],
            False,
        )
    assert actions == ["dashboard:dash:update", "alert:alert:create"]
    assert ("PUT", "/api/v2/dashboards/dashboard-id") in requests
    assert ("POST", "/api/v2/rules") in requests
