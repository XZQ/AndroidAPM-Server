"""Seed a bounded synthetic release scenario into an explicitly local SQLite database."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url

from androidapm_server.auth import generate_ingest_key
from androidapm_server.config import get_settings
from androidapm_server.db.inbox import insert_batch
from androidapm_server.db.models import AuditLog, InboxEvent, IngestKey, QueryKey, Tenant
from androidapm_server.db.session import get_session_factory
from androidapm_server.domain import (
    ApmEvent,
    EventKind,
    EventPriority,
    EventSeverity,
    IdentityQuality,
    IngestMetadata,
    OccurrenceContext,
)
from androidapm_server.identity import InstallationHmacKeyRing
from androidapm_server.performance_catalog import (
    DIMENSION_FIELDS,
    EVENT_CATALOG,
    PERFORMANCE_FIELDS,
)
from androidapm_server.query_auth import generate_query_key

ROOT = Path(__file__).resolve().parents[1]
LOCAL_ROOT = (ROOT / ".local").resolve()
TENANT_ID = "local-preview"
TENANT_NAME = "Local Preview"
APP_ID = "com.apm.sample.debug"
ENVIRONMENT = "local"
LEGACY_RELEASE = "1.9.0-legacy"
_INCIDENT_EVENTS = frozenset(
    {
        ("crash", "java_crash"),
        ("anr", "anr_detected"),
        ("crash", "native_crash"),
        ("crash", "tombstone_crash"),
    }
)
# Occurrence must stay inside the default 900s late window so the preview demonstrates
# a fresh release comparison instead of a permanently LATE baseline.
_BUCKET_SECONDS = 10 * 60


async def seed_local_preview() -> tuple[str, str, int, int]:
    """Create short-lived local keys and one deterministic ten-minute release fixture.

    Prior synthetic generations are replaced in the same transaction so repeated runs
    always demonstrate the same scenario instead of accumulating stale buckets. This
    deletes only the script's own ``preview-`` rows in the local-only SQLite database;
    real client batches keep the append-only dedup/replay contract.
    """
    settings = get_settings()
    _assert_local_database(settings.environment, settings.database_url.get_secret_value())
    key_ring = InstallationHmacKeyRing.parse(
        settings.installation_hmac_keys_json.get_secret_value(),
        settings.installation_hmac_active_key_version,
    )
    now = datetime.now(UTC)
    expires_at = now + timedelta(days=1)
    query_id, query_plaintext, query_hash = generate_query_key()
    ingest_id, ingest_plaintext, ingest_hash = generate_ingest_key()
    factory = get_session_factory()
    async with factory() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.id == TENANT_ID))
        if tenant is None:
            session.add(Tenant(id=TENANT_ID, name=TENANT_NAME))
        elif tenant.name != TENANT_NAME or not tenant.active:
            raise RuntimeError("local preview tenant exists with incompatible state")

        session.add_all(
            [
                QueryKey(
                    key_id=query_id,
                    tenant_id=TENANT_ID,
                    key_hash=query_hash,
                    app_id=APP_ID,
                    environment=ENVIRONMENT,
                    role="admin",
                    description="Local Web preview; expires after one day",
                    expires_at=expires_at,
                ),
                IngestKey(
                    key_id=ingest_id,
                    tenant_id=TENANT_ID,
                    key_hash=ingest_hash,
                    app_id=APP_ID,
                    environment=ENVIRONMENT,
                    description="Local Android uploader; expires after one day",
                    expires_at=expires_at,
                    requests_per_minute=600,
                    events_per_minute=30_000,
                ),
                _key_audit(query_id, "query_key.create", "query_key", expires_at),
                _key_audit(ingest_id, "ingest_key.create", "ingest_key", expires_at),
            ]
        )
        await session.flush()

        await session.execute(
            delete(InboxEvent).where(
                InboxEvent.tenant_id == TENANT_ID,
                InboxEvent.event_id.like("preview-%"),
            )
        )
        bucket_epoch = int(now.timestamp()) // _BUCKET_SECONDS * _BUCKET_SECONDS
        occurrence_ms = bucket_epoch * 1_000
        # Identity binds the fixture content hash: any catalog/spec change gets a distinct
        # immutable identity automatically, so reseeding never 409s on altered replay hashes.
        bucket_id = (
            f"v5-{_fixture_digest()}-"
            + datetime.fromtimestamp(bucket_epoch, tz=UTC).strftime("%Y%m%d%H%M")
        )
        result = await insert_batch(
            session,
            _metadata(f"local-preview-{bucket_id}"),
            _fixture_events(bucket_id, occurrence_ms),
            key_ring,
        )
        compatibility = await insert_batch(
            session,
            _metadata(
                f"local-preview-v2-{bucket_id}",
                schema_version="2",
                protocol="protobuf-envelope-v2",
                app_version=LEGACY_RELEASE,
                installation_id=f"synthetic-v2-installation-{bucket_id}",
                release_quality=IdentityQuality.BATCH_DECLARED,
                installation_quality=IdentityQuality.BATCH_DECLARED,
            ),
            [_batch_declared_event(bucket_id, occurrence_ms)],
            key_ring,
        )
        await session.commit()
    return query_plaintext, ingest_plaintext, result.inserted, compatibility.inserted


def _fixture_digest() -> str:
    """Fingerprint the fixture content so identity changes automatically with the catalog.

    The probe uses a fixed bucket/timestamp; identity-derived values (event_id, occurrence
    clock) are excluded or held constant, so the digest only moves when reviewed content
    moves. Reseeding identical content inside one time bucket stays a deduplicated no-op.
    """
    shape = [
        {
            key: value
            for key, value in event.model_dump(mode="json").items()
            if key not in {"event_id", "timestamp"}
        }
        for event in _fixture_events("probe", 1)
    ]
    encoded = json.dumps(shape, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:10]


def _fixture_events(bucket_id: str, timestamp_ms: int) -> list[ApmEvent]:
    """Return an explicit synthetic scenario; values must never be presented as production data."""
    specs: list[tuple[str, str, str, dict[str, object], str, str]] = [
        (
            "baseline-health-a",
            "core",
            "sdk_health",
            {
                "emitCount": 100, "dropCount": 0, "dropRate": 0.0,
                "javaCrashCaptureAvailable": True,
                "nativeCrashCaptureAvailable": True,
                "anrCaptureAvailable": True,
            },
            "1.0.0",
            "baseline-a",
        ),
        (
            "baseline-health-b",
            "core",
            "sdk_health",
            {
                "emitCount": 80, "dropCount": 0, "dropRate": 0.0,
                "javaCrashCaptureAvailable": True,
                "nativeCrashCaptureAvailable": True,
                "anrCaptureAvailable": True,
            },
            "1.0.0",
            "baseline-b",
        ),
        (
            "baseline-crash",
            "crash",
            "java_crash",
            {"stackTrace": "at com.example.checkout.Payment.run(Payment.kt:41)"},
            "1.0.0",
            "baseline-a",
        ),
        (
            "new-health-a",
            "core",
            "sdk_health",
            {
                "emitCount": 120, "dropCount": 1, "dropRate": 0.0083,
                "javaCrashCaptureAvailable": True,
                "nativeCrashCaptureAvailable": True,
                "anrCaptureAvailable": True,
            },
            "2.0.0",
            "new-a",
        ),
        (
            "new-health-b",
            "core",
            "sdk_health",
            {
                "emitCount": 95, "dropCount": 0, "dropRate": 0.0,
                "javaCrashCaptureAvailable": True,
                "nativeCrashCaptureAvailable": True,
                "anrCaptureAvailable": True,
            },
            "2.0.0",
            "new-b",
        ),
        ("new-network", "network", "network_request", {"durationMs": 428.0}, "2.0.0", "new-b"),
        (
            "new-crash-a",
            "crash",
            "java_crash",
            {"stackTrace": "at com.example.checkout.Payment.run(Payment.kt:88)"},
            "2.0.0",
            "new-a",
        ),
        (
            "new-crash-b",
            "crash",
            "java_crash",
            {"stackTrace": "at com.example.checkout.Payment.run(Payment.kt:93)"},
            "2.0.0",
            "new-b",
        ),
        (
            "new-anr",
            "anr",
            "anr_detected",
            {
                "mainThreadStack": "at com.example.checkout.Cart.block(Cart.kt:120)",
                "durationMs": 1_200,
            },
            "2.0.0",
            "new-b",
        ),
        (
            "new-normal-exit",
            "crash",
            "app_exit",
            {"reasonName": "EXIT_SELF", "exitTimestamp": timestamp_ms - 60_000},
            "2.0.0",
            "new-a",
        ),
        (
            "new-crash-exit",
            "crash",
            "app_exit",
            {"reasonName": "CRASH", "exitTimestamp": timestamp_ms - 120_000},
            "2.0.0",
            "new-b",
        ),
    ]
    # Incident contracts carry explicit evidence-bearing specs below; the numeric sweep
    # must not emit placeholder incidents without stacks/backtraces (they would pollute
    # crash counts, fingerprint coverage and session rates).
    grouped: dict[tuple[str, str], dict[str, object]] = {}
    for contract in EVENT_CATALOG:
        if (contract.module, contract.name) not in {
            ("core", "session_start"),
            ("crash", "app_exit"),
            *_INCIDENT_EVENTS,
        }:
            grouped[(contract.module, contract.name)] = {}
    for field in PERFORMANCE_FIELDS:
        if (field.module, field.name) in _INCIDENT_EVENTS:
            continue
        fields = grouped.setdefault((field.module, field.name), {})
        fields[field.field] = (
            0.1 if field.unit == "ratio" else -0.02 if field.unit == "ratio_delta" else 20
        )
        if field.availability_field is not None:
            fields[field.availability_field] = True
        if field.sample_count_field is not None:
            fields[field.sample_count_field] = 20
    for dimension in DIMENSION_FIELDS:
        if (dimension.module, dimension.name) in _INCIDENT_EVENTS:
            continue
        fields = grouped[(dimension.module, dimension.name)]
        fields[dimension.field] = (
            True
            if dimension.field_type == "boolean"
            else int(dimension.allowed_values[0])
            if dimension.field_type == "integer"
            else dimension.allowed_values[0]
        )
    health = grouped[("core", "sdk_health")]
    health.update({"emitCount": 100, "dropCount": 0, "dropRate": 0.0})
    # Per-reason drop breakdowns must not contradict the zero drop counters.
    for key in list(health):
        if key.startswith(("dropReason", "dropPriority")):
            health[key] = 0
    grouped[("network", "network_aggregate")].update(
        {"totalRequests": 100, "errorCount": 5, "successCount": 95}
    )
    grouped[("fps", "fps_stats")].update(
        {"fps": 60, "windowDurationMs": 1000, "frameCount": 60, "jankCount": 3}
    )
    for index, ((module, name), fields) in enumerate(grouped.items()):
        for release in ("1.0.0", "2.0.0"):
            specs.append(
                (
                    f"perf-{index}-{release}",
                    module,
                    name,
                    fields,
                    release,
                    f"perf-installation-{release}",
                )
            )
    for suffix, name in (("native", "native_crash"), ("tombstone", "tombstone_crash")):
        specs.append(
            (
                f"new-{suffix}",
                "crash",
                name,
                {
                    "signal": 11,
                    "signalName": "SIGSEGV",
                    "backtrace": "#00 pc 00001234 /data/app/libsample.so (checkout+8)",
                },
                "2.0.0",
                "new-a",
            )
        )
    trace_id = uuid5(NAMESPACE_URL, f"androidapm.preview.trace/{bucket_id}").hex
    for suffix, span_id, parent_id, start, end in (
        ("root", "b" * 16, "", timestamp_ms, timestamp_ms + 400),
        ("child", "c" * 16, "b" * 16, timestamp_ms + 50, timestamp_ms + 250),
    ):
        specs.append(
            (
                f"trace-{suffix}",
                "trace",
                f"checkout.{suffix}",
                {
                    "traceId": trace_id,
                    "spanId": span_id,
                    **({"parentSpanId": parent_id} if parent_id else {}),
                    "duration_ms": end - start,
                    "startTimestampMs": start,
                    "endTimestampMs": end,
                    "spanSchemaVersion": 2,
                    "status": "OK",
                    "attr_private": "synthetic evidence requires raw audit",
                },
                "2.0.0",
                "new-b",
            )
        )
    specs.append(
        (
            "legacy-span",
            "trace",
            "legacy.checkout",
            {
                "traceId": uuid5(NAMESPACE_URL, f"androidapm.preview.legacy/{bucket_id}").hex,
                "spanId": "e" * 16,
                "duration_ms": 80,
                "status": "OK",
            },
            "2.0.0",
            "new-b",
        )
    )
    installations = {(release, installation) for _, _, _, _, release, installation in specs}
    for index, (release, installation) in enumerate(sorted(installations)):
        specs.append(
            (
                f"session-start-{index}",
                "core",
                "session_start",
                {"session_schema_version": 1, "session_count": 1},
                release,
                installation,
            )
        )
    return [
        _event(
            f"preview-{bucket_id}-{suffix}",
            module,
            name,
            fields,
            release,
            f"preview-{installation}",
            timestamp_ms,
        )
        for suffix, module, name, fields, release, installation in specs
    ]


def _event(
    event_id: str,
    module: str,
    name: str,
    fields: dict[str, object],
    release: str,
    installation_id: str,
    timestamp_ms: int,
) -> ApmEvent:
    """Build one V3-shaped occurrence event for the local scenario."""
    incident = (module, name) in {
        ("crash", "java_crash"),
        ("anr", "anr_detected"),
        ("crash", "native_crash"),
        ("crash", "tombstone_crash"),
    }
    return ApmEvent(
        timestamp=timestamp_ms,
        event_id=event_id,
        module=module,
        name=name,
        kind=EventKind.ALERT if incident else EventKind.METRIC,
        severity=EventSeverity.ERROR if module in {"crash", "anr"} else EventSeverity.INFO,
        priority=EventPriority.CRITICAL if incident else EventPriority.NORMAL,
        process_name=APP_ID,
        thread_name="main",
        scene="CheckoutActivity",
        foreground=True,
        fields=fields,
        occurrence=OccurrenceContext(
            service_version=release,
            version_code=release.replace(".", ""),
            app_build=f"preview-build-{release}",
            variant="debug",
            installation_id=installation_id,
            session_id=str(
                uuid5(NAMESPACE_URL, f"androidapm.local/{timestamp_ms}/{release}/{installation_id}")
            ),
            device_model="Example/PreviewPhone",
            os_version="14/API 34",
        ),
    )


def _batch_declared_event(bucket_id: str, timestamp_ms: int) -> ApmEvent:
    """Create one V2 compatibility fact that is visibly excluded from production release ratios."""
    return ApmEvent(
        timestamp=timestamp_ms,
        event_id=f"preview-{bucket_id}-v2-compatibility",
        module="crash",
        name="java_crash",
        kind=EventKind.ALERT,
        severity=EventSeverity.ERROR,
        priority=EventPriority.CRITICAL,
        process_name=APP_ID,
        thread_name="main",
        scene="LegacyUpload",
        foreground=True,
        fields={"stackTrace": "at com.example.legacy.Upload.run(Upload.kt:1)"},
    )


def _metadata(
    request_id: str,
    *,
    schema_version: str = "3",
    protocol: str = "protobuf-envelope-v3",
    app_version: str | None = None,
    installation_id: str | None = None,
    release_quality: IdentityQuality = IdentityQuality.ABSENT,
    installation_quality: IdentityQuality = IdentityQuality.ABSENT,
) -> IngestMetadata:
    """Build authenticated local metadata; V3 event identity remains occurrence-bound."""
    return IngestMetadata(
        request_id=request_id,
        tenant_id=TENANT_ID,
        app_id=APP_ID,
        environment=ENVIRONMENT,
        schema_version=schema_version,
        sdk_version="local-preview",
        app_version=app_version,
        protocol=protocol,
        release_identity_quality=release_quality,
        installation_identity_quality=installation_quality,
        installation_id=installation_id,
    )


def _key_audit(key_id: str, action: str, object_type: str, expires_at: datetime) -> AuditLog:
    """Record local credential creation without retaining the plaintext key."""
    return AuditLog(
        tenant_id=TENANT_ID,
        actor="local-preview-script",
        action=action,
        object_type=object_type,
        object_id=key_id,
        result="success",
        details_json={
            "app_id": APP_ID,
            "environment": ENVIRONMENT,
            "expires_at": expires_at.isoformat(),
            "synthetic_preview": True,
        },
    )


def _assert_local_database(environment: str, database_url: str) -> None:
    """Refuse to seed anything except the repository's ignored local SQLite directory."""
    url = make_url(database_url)
    database = url.database
    if environment.lower() != "local" or url.get_backend_name() != "sqlite" or not database:
        raise RuntimeError("local preview seeding requires APM_ENVIRONMENT=local and SQLite")
    database_path = Path(database).resolve()
    try:
        database_path.relative_to(LOCAL_ROOT)
    except ValueError as error:
        raise RuntimeError("local preview SQLite database must stay under .local") from error


def main() -> None:
    """Seed the scenario and write development secrets only to ignored local files."""
    query_key, ingest_key, inserted, compatibility_inserted = asyncio.run(seed_local_preview())
    LOCAL_ROOT.mkdir(exist_ok=True)
    credentials_path = LOCAL_ROOT / "local-credentials.json"
    credentials_path.write_text(
        json.dumps(
            {
                "queryKey": query_key,
                "ingestKey": ingest_key,
                "appId": APP_ID,
                "environment": ENVIRONMENT,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    properties = [
        "# Local debug only; contains a short-lived ingest key. Never commit this file.",
        "apm.collector.endpoint=http://127.0.0.1:8080/v1/events",
        f"apm.collector.key={ingest_key}",
        f"apm.collector.appId={APP_ID}",
        f"apm.collector.environment={ENVIRONMENT}",
    ]
    settings = get_settings()
    if settings.remote_config_signing_private_key_b64 is not None:
        key = Ed25519PrivateKey.from_private_bytes(
            base64.b64decode(settings.remote_config_signing_private_key_b64.get_secret_value())
        )
        public = base64.b64encode(
            key.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw
            )
        ).decode()
        properties += [
            "apm.config.endpoint=http://127.0.0.1:8080/v1/config",
            f"apm.config.publicKey={public}",
            f"apm.config.keyId={settings.remote_config_public_key_id}",
        ]
    (LOCAL_ROOT / "apm-collector.properties").write_text(
        "\n".join(properties) + "\n", encoding="utf-8"
    )
    print("Local synthetic preview prepared.")
    print(f"New V3 fixture rows: {inserted}; new V2 compatibility rows: {compatibility_inserted}")
    print(f"Short-lived local credentials: {credentials_path}")
    print(f"Android debug configuration: {LOCAL_ROOT / 'apm-collector.properties'}")


if __name__ == "__main__":
    main()
