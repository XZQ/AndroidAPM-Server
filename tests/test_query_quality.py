"""Regress missing health and confidence gates with explicit synthetic occurrence facts."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from androidapm_server.db.query import HostIntegrationStateCount, QueryFact
from androidapm_server.query import (
    DataQualityResponse,
    build_data_quality,
    build_issue_detail,
    build_release_health,
    build_top_fingerprints,
)
from androidapm_server.query_auth import QueryPrincipal

PRINCIPAL = QueryPrincipal("tenant", "key", "app", "test", "viewer", None)
NOW = datetime.now(UTC)
TIME = int(NOW.timestamp() * 1000)


def fact(**changes: object) -> QueryFact:
    """Create a complete SDK sample from an occurrence-bound installation."""
    base = QueryFact(
        app_version="new",
        release_identity_quality="OCCURRENCE_BOUND",
        installation_hmac="installation-a",
        installation_hmac_key_version="v1",
        occurrence_timestamp_ms=TIME,
        received_at=NOW,
        incident_fingerprint=None,
        schema_version="3",
        protocol="protobuf",
        inbox_status="pending",
        module="core",
        name="sdk_health",
        scene=None,
        sdk_health_valid=True,
        sdk_drop_count=0,
        sdk_drop_rate=0.0,
        java_crash_capture_available=True,
        native_crash_capture_available=True,
        anr_capture_available=True,
    )
    return replace(base, **changes)


def test_explicit_runtime_session_rates_deduplicate_incidents_and_exclude_tombstones() -> None:
    context = {"session_identity_quality": "OCCURRENCE_BOUND", "session_hmac_key_version": "v1"}
    facts = [
        fact(**context, session_hmac="session-a"),
        fact(**context, session_hmac="session-b"),
        fact(**context, session_hmac="session-a", name="session_start", session_start_valid=True),
        fact(**context, session_hmac="session-b", name="session_start", session_start_valid=True),
        fact(**context, session_hmac="session-a", module="crash", name="native_crash", weight=3),
        fact(**context, session_hmac="session-a", module="crash", name="java_crash"),
        fact(**context, session_hmac="session-b", module="anr", name="anr_detected"),
        fact(module="crash", name="tombstone_crash", weight=8),
    ]
    response = build_release_health(
        "r", PRINCIPAL, facts, "new", "old", TIME - 1, TIME + 1, 1000, 1
    )
    metrics = response.new_release.metrics
    assert metrics.native_crash_events.value == 3 and metrics.native_tombstone_events.value == 8
    assert metrics.crash_free_sessions.state == "PRESENT"
    assert metrics.crash_free_sessions.value == 0.5
    assert (
        metrics.crash_free_sessions.denominator == 2 and metrics.crash_free_sessions.numerator == 1
    )
    assert metrics.anr_free_sessions.value == 0.5
    assert sum(point.new_native_tombstone_events or 0 for point in response.trend) == 8


@pytest.mark.parametrize(
    "case,reason",
    [
        ("legacy", "SESSION_IDENTITY_COVERAGE_INCOMPLETE"),
        ("no_start", "SESSION_START_NOT_IN_WINDOW"),
        ("rotation", "SESSION_KEY_ROTATION_BREAKS_CONTINUITY"),
        ("drops", "SDK_REPORTED_DROPS"),
    ],
)
def test_session_rates_never_invent_coverage(case: str, reason: str) -> None:
    context = {
        "session_identity_quality": "OCCURRENCE_BOUND",
        "session_hmac_key_version": "v1",
        "session_hmac": "s",
    }
    facts = [fact(**context), fact(**context, name="session_start", session_start_valid=True)]
    if case == "legacy":
        facts.append(fact(module="network", name="network_request"))
    elif case == "no_start":
        facts = facts[:1]
    elif case == "rotation":
        facts.append(replace(facts[0], session_hmac_key_version="v2"))
    elif case == "drops":
        facts[0] = replace(facts[0], sdk_drop_count=1, sdk_drop_rate=0.1)
    result = build_release_health("r", PRINCIPAL, facts, "new", "old", TIME - 1, TIME + 1, 1000, 1)
    assert result.new_release.metrics.crash_free_sessions.value is None
    assert result.new_release.metrics.crash_free_sessions.reason == reason


@pytest.mark.parametrize(
    "field,value,affected,reason",
    [
        ("java_crash_capture_available", False, "crash_free_sessions", "INCIDENT_CAPTURE_DISABLED"),
        (
            "native_crash_capture_available",
            False,
            "crash_free_sessions",
            "INCIDENT_CAPTURE_DISABLED",
        ),
        ("anr_capture_available", False, "anr_free_sessions", "INCIDENT_CAPTURE_DISABLED"),
        (
            "java_crash_capture_available",
            None,
            "crash_free_sessions",
            "INCIDENT_CAPTURE_CAPABILITY_UNKNOWN",
        ),
        (
            "native_crash_capture_available",
            None,
            "crash_free_sessions",
            "INCIDENT_CAPTURE_CAPABILITY_UNKNOWN",
        ),
        ("anr_capture_available", None, "anr_free_sessions", "INCIDENT_CAPTURE_CAPABILITY_UNKNOWN"),
    ],
)
def test_session_health_requires_each_actual_capture_channel(
    field: str, value: bool | None, affected: str, reason: str
) -> None:
    """No observed incident must not become 100% when the detector was off or unknown."""
    context = {
        "session_identity_quality": "OCCURRENCE_BOUND",
        "session_hmac_key_version": "v1",
        "session_hmac": "s",
    }
    health = fact(**context, **{field: value})
    start = fact(**context, name="session_start", session_start_valid=True)
    metrics = build_release_health(
        "r", PRINCIPAL, [health, start], "new", "old", TIME - 1, TIME + 1, 1000, 1
    ).new_release.metrics
    gated = getattr(metrics, affected)
    assert gated.value is None and gated.numerator is None and gated.denominator == 1
    assert gated.reason == reason
    unaffected = (
        metrics.anr_free_sessions
        if affected == "crash_free_sessions"
        else metrics.crash_free_sessions
    )
    assert unaffected.state == "PRESENT" and unaffected.value == 1


def test_session_health_requires_health_in_each_runtime_not_just_each_installation() -> None:
    """One runtime's health sample cannot validate a second runtime session."""
    context = {"session_identity_quality": "OCCURRENCE_BOUND", "session_hmac_key_version": "v1"}
    facts = [
        fact(**context, session_hmac="a"),
        fact(**context, session_hmac="a", name="session_start", session_start_valid=True),
        fact(**context, session_hmac="b", name="session_start", session_start_valid=True),
    ]
    metrics = build_release_health(
        "r", PRINCIPAL, facts, "new", "old", TIME - 1, TIME + 1, 1000, 1
    ).new_release.metrics
    for metric in (metrics.crash_free_sessions, metrics.anr_free_sessions):
        assert metric.value is None and metric.denominator == 2
        assert metric.reason == "SESSION_HEALTH_COVERAGE_INCOMPLETE"


def data_quality(
    facts: list[QueryFact],
    *,
    host_state_counts: list[HostIntegrationStateCount] | None = None,
    started_sessions: int = 0,
    invalid_host_reports: int = 0,
) -> DataQualityResponse:
    """Build one data-quality response with optional host integration evidence."""
    return build_data_quality(
        "r",
        PRINCIPAL,
        facts,
        "new",
        TIME - 1,
        TIME + 1,
        1000,
        host_state_counts=host_state_counts or [],
        started_sessions=started_sessions,
        invalid_host_reports=invalid_host_reports,
    )


def test_host_integration_counts_newest_state_per_started_session_and_point() -> None:
    """SQL already keeps the newest valid report per session; sums must stay per state."""
    counts = [
        HostIntegrationStateCount(0, 4, 1, TIME - 10),
        HostIntegrationStateCount(0, 2, 1, TIME - 20),
        HostIntegrationStateCount(6, 0, 1, TIME - 30),
    ]
    quality_response = data_quality(
        [fact()], host_state_counts=counts, started_sessions=3, invalid_host_reports=2
    )
    assert quality_response.host_integration_invalid_report_count == 2
    network = quality_response.host_integrations[0]
    assert network.label == "Network" and network.state == "UNKNOWN_COVERAGE"
    assert network.reason == "HOST_INTEGRATION_COVERAGE_INCOMPLETE"
    assert (network.known_session_count, network.missing_session_count) == (2, 1)
    assert network.coverage == pytest.approx(2 / 3)
    assert network.state_counts == {"REGISTRATION_ACTIVE": 1, "REGISTRATION_ACTIVE_AND_OBSERVED": 1}
    assert network.latest_snapshot_at_ms == TIME - 10
    io = quality_response.host_integrations[6]
    assert io.state == "UNKNOWN_COVERAGE" and io.state_counts == {"MODULE_INACTIVE": 1}
    battery = quality_response.host_integrations[5]
    assert battery.state == "UNAVAILABLE" and battery.reason == "HOST_INTEGRATION_NOT_REPORTED"
    assert battery.state_counts == {} and battery.latest_snapshot_at_ms is None
    coverage = quality_response.host_integration_coverage
    assert coverage.state == "UNKNOWN_COVERAGE" and coverage.denominator == 21
    assert coverage.numerator == 3 and coverage.coverage == pytest.approx(3 / 21)


def test_host_integration_full_coverage_and_empty_windows_keep_explicit_states() -> None:
    counts = [HostIntegrationStateCount(point, 4, 1, TIME) for point in range(7)]
    complete = data_quality([fact()], host_state_counts=counts, started_sessions=1)
    assert all(item.state == "PRESENT" for item in complete.host_integrations)
    assert complete.host_integration_coverage.state == "PRESENT"
    assert complete.host_integration_coverage.value == 1

    # Sessions that never started in the window cannot carry host integration evidence.
    unreported = data_quality([fact()])
    assert all(
        item.state == "UNAVAILABLE" and item.reason == "SESSION_ID_NOT_PROVIDED"
        for item in unreported.host_integrations
    )
    assert unreported.host_integration_coverage.state == "UNAVAILABLE"

    empty = data_quality([])
    assert all(item.state == "NO_DATA" for item in empty.host_integrations)
    assert empty.host_integration_coverage.state == "NO_DATA"


def test_issue_resource_distributions_are_weighted_and_keep_missing_coverage() -> None:
    facts = [
        fact(
            module="crash",
            name="native_crash",
            incident_fingerprint="f" * 64,
            device_model="Example/Model",
            os_version="14/API 34",
            weight=7,
        ),
        fact(module="crash", name="native_crash", incident_fingerprint="f" * 64, weight=3),
    ]
    detail = build_issue_detail("r", PRINCIPAL, facts, "f" * 64, TIME - 1, TIME + 1)
    assert detail.event_family == "NATIVE_CRASH"
    assert detail.device_models.state == "DEGRADED"
    assert detail.device_models.items[0].event_count == 7
    assert detail.android_versions.coverage.missing_event_count == 3


@pytest.mark.parametrize(
    ("scene_state", "reason", "counter"),
    [
        ("EXPIRED", "SCENE_EVIDENCE_EXPIRED", "expired_event_count"),
        ("MISSING", "SCENE_NOT_PROVIDED", "missing_event_count"),
        ("RETENTION_UNKNOWN", "SCENE_RETENTION_UNKNOWN", "retention_unknown_event_count"),
    ],
)
def test_entirely_unavailable_scene_uses_its_actual_evidence_state(
    scene_state: str, reason: str, counter: str
) -> None:
    facts = [
        fact(
            module="crash",
            name="java_crash",
            incident_fingerprint="f" * 64,
            scene_state=scene_state,
            weight=7,
        )
    ]
    detail = build_issue_detail("r", PRINCIPAL, facts, "f" * 64, TIME - 1, TIME + 1)
    assert detail.event_count == 7
    assert detail.scenes.state == "UNAVAILABLE" and detail.scenes.reason == reason
    assert detail.scenes.items == [] and detail.scenes.coverage is not None
    assert detail.scenes.coverage.total_event_count == 7
    assert getattr(detail.scenes.coverage, counter) == 7


@pytest.mark.parametrize(
    "changes",
    [
        {"sdk_drop_rate": None},
        {"sdk_drop_count": None},
        {"sdk_health_valid": None},
        {"sdk_health_valid": False},
        {"sdk_drop_rate": float("nan")},
        {"sdk_drop_rate": -1},
    ],
)
def test_missing_invalid_or_empty_health_cannot_be_zero(changes: dict[str, object]) -> None:
    facts = [fact(**changes)]
    result = build_release_health("r", PRINCIPAL, facts, "new", "old", TIME - 1, TIME + 1, 1000, 1)
    quality = data_quality(facts)
    assert result.new_release.metrics.sdk_drop_rate.state == "UNAVAILABLE"
    assert result.new_release.metrics.sdk_drop_rate.value is None
    assert result.new_release.metrics.affected_installation_ratio.value is None
    assert quality.sdk_health.state == "UNAVAILABLE"
    assert quality.sdk_health.value is None


@pytest.mark.parametrize(
    "case,reason",
    [
        ("missing", "SDK_HEALTH_NOT_PROVIDED"),
        ("drops", "SDK_REPORTED_DROPS"),
        ("late", "LATE_DATA_PRESENT"),
        ("coverage", "SDK_HEALTH_INSTALLATION_COVERAGE_INCOMPLETE"),
        ("sample", "INSUFFICIENT_INSTALLATION_SAMPLE"),
    ],
)
def test_ratio_requires_all_quality_gates(case: str, reason: str) -> None:
    facts = [fact()]
    if case == "missing":
        facts = [fact(module="crash", name="java_crash")]
    elif case == "drops":
        facts = [fact(sdk_drop_count=1, sdk_drop_rate=0.05)]
    elif case == "late":
        facts = [fact(received_at=NOW + timedelta(hours=1))]
    elif case == "coverage":
        facts.append(fact(module="crash", name="java_crash", installation_hmac="b"))
    result = build_release_health(
        "r", PRINCIPAL, facts, "new", "old", TIME - 1, TIME + 1, 1000, 2 if case == "sample" else 1
    )
    ratio = result.new_release.metrics.affected_installation_ratio
    assert ratio.value is None
    assert ratio.reason == reason
    assert result.comparison.affected_installation_ratio_delta is None
    assert result.new_release.metrics.java_crash_events.value is not None


def test_complete_healthy_sample_can_report_real_zero() -> None:
    result = build_release_health(
        "r", PRINCIPAL, [fact()], "new", "old", TIME - 1, TIME + 1, 1000, 1
    )
    assert result.new_release.metrics.sdk_drop_rate.state == "ZERO"
    assert result.new_release.metrics.affected_installation_ratio.state == "ZERO"
    assert result.new_release.metrics.affected_installation_ratio.value == 0


@pytest.mark.parametrize("declared_only", [False, True])
def test_missing_release_trends_never_fabricate_zero(declared_only: bool) -> None:
    facts = (
        [fact(release_identity_quality="BATCH_DECLARED", schema_version="2")]
        if declared_only
        else []
    )
    result = build_release_health("r", PRINCIPAL, facts, "new", "old", TIME - 1, TIME + 1, 1000)
    assert result.new_release.metrics.java_crash_events.value is None
    assert result.trend[0].new_java_crash_events is None
    assert result.trend[0].new_anr_events is None
    assert result.trend[0].new_state == ("UNAVAILABLE" if declared_only else "NO_DATA")
    assert result.trend[0].baseline_java_crash_events is None
    assert result.trend[0].baseline_state == "NO_DATA"


def test_release_trend_preserves_observed_zero_missing_bucket_and_incident_count() -> None:
    facts = [
        fact(occurrence_timestamp_ms=TIME - 120_000),
        fact(module="crash", name="java_crash", weight=3),
    ]
    result = build_release_health(
        "r", PRINCIPAL, facts, "new", "old", TIME - 120_000, TIME + 60_000, 1000
    )
    assert [point.new_java_crash_events for point in result.trend] == [0, None, 3]
    assert [point.new_state for point in result.trend] == ["ZERO", "NO_DATA", "PRESENT"]
    assert all(point.baseline_java_crash_events is None for point in result.trend)
    issue = build_issue_detail("r", PRINCIPAL, [], "missing", TIME - 120_000, TIME + 60_000)
    assert all(
        point.event_count is None and point.affected_installation_count is None
        for point in issue.trend
    )


@pytest.mark.parametrize("different_release", [False, True])
def test_rotated_hmac_does_not_double_count_or_compare_distinct_epochs(
    different_release: bool,
) -> None:
    facts = [
        fact(),
        fact(
            installation_hmac="rotated-same-installation",
            installation_hmac_key_version="v2",
            app_version="old" if different_release else "new",
        ),
    ]
    result = build_release_health("r", PRINCIPAL, facts, "new", "old", TIME - 1, TIME + 1, 1000, 1)
    assert result.new_release.metrics.active_installations.value is None
    assert (
        result.new_release.metrics.active_installations.reason
        == "INSTALLATION_HMAC_CONTINUITY_BREAK"
    )
    assert result.comparison.affected_installation_delta is None
    assert result.comparison.affected_installation_ratio_delta is None
    assert result.new_release.metrics.java_crash_events.value == 0


def test_rotation_is_explicit_in_issue_distributions_trend_and_quality() -> None:
    facts = [
        fact(module="crash", name="java_crash", incident_fingerprint="fp"),
        fact(
            module="crash",
            name="java_crash",
            incident_fingerprint="fp",
            installation_hmac="rotated",
            installation_hmac_key_version="v2",
        ),
    ]
    issue = build_issue_detail("r", PRINCIPAL, facts, "fp", TIME - 1, TIME + 1)
    assert issue.event_count == 2
    assert issue.affected_installation_count is None
    assert issue.reason == "INSTALLATION_HMAC_CONTINUITY_BREAK"
    assert all(point.affected_installation_count is None for point in issue.trend)
    assert all(item.affected_installation_count is None for item in issue.releases.items)
    fingerprints = build_top_fingerprints("r", PRINCIPAL, facts, "new", TIME - 1, TIME + 1, 10)
    assert fingerprints.items[0].affected_installation_count is None
    assert fingerprints.installation_reason == issue.reason
    quality = data_quality(facts)
    assert quality.installation_identity.reason == issue.reason


def test_native_and_tombstone_counts_stay_present_when_min_installations_gate_fails() -> None:
    """Exact native/tombstone counts must match java/anr semantics when ratio gates fail."""
    facts = [
        fact(module="crash", name="native_crash", incident_fingerprint="nat-1"),
        fact(module="crash", name="tombstone_crash", incident_fingerprint="tomb-1"),
        fact(module="core", name="sdk_health", sdk_health_valid=True, sdk_drop_count=0),
    ]
    result = build_release_health(
        "r",
        PRINCIPAL,
        facts,
        "new",
        "old",
        TIME - 1,
        TIME + 1,
        1000,
        min_installations=100,
    )
    metrics = result.new_release.metrics
    assert result.new_release.state == "UNAVAILABLE"
    assert metrics.affected_installation_ratio.reason == "INSUFFICIENT_INSTALLATION_SAMPLE"
    assert metrics.java_crash_events.value == 0
    assert metrics.native_crash_events.state == "PRESENT"
    assert metrics.native_crash_events.value == 1
    assert metrics.native_tombstone_events.state == "PRESENT"
    assert metrics.native_tombstone_events.value == 1


def test_host_integration_reports_unavailable_when_session_hmac_key_rotates() -> None:
    """Cross-epoch session HMAC rotation must fail closed for host integration coverage."""
    facts = [
        fact(
            session_identity_quality="OCCURRENCE_BOUND",
            session_hmac="sess-1",
            session_hmac_key_version="v1",
            name="session_start",
            session_start_valid=True,
        ),
        fact(
            session_identity_quality="OCCURRENCE_BOUND",
            session_hmac="sess-2",
            session_hmac_key_version="v2",
            name="host_integration",
        ),
    ]
    quality = build_data_quality(
        "r",
        PRINCIPAL,
        facts,
        "new",
        TIME - 1,
        TIME + 1,
        1_000,
        host_state_counts=[HostIntegrationStateCount(0, 1, 1, TIME)],
        started_sessions=1,
        invalid_host_reports=0,
    )
    assert quality.host_integration_coverage.state == "UNAVAILABLE"
    assert quality.host_integration_coverage.reason == "SESSION_KEY_ROTATION_BREAKS_CONTINUITY"
    assert all(
        item.state == "UNAVAILABLE" and item.reason == "SESSION_KEY_ROTATION_BREAKS_CONTINUITY"
        for item in quality.host_integrations
    )
