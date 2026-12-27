"""Query/BFF contracts, bounded aggregation, and authenticated opaque cursors."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from datetime import datetime
from functools import lru_cache
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from androidapm_server.constants import (
    ANR_EVENT,
    ANR_SESSION_FAILURE_EVENTS,
    CRASH_SESSION_FAILURE_EVENTS,
    EVENT_FAMILIES,
    EVIDENCE_AVAILABLE,
    EVIDENCE_EXPIRED,
    EVIDENCE_MISSING,
    EVIDENCE_RETENTION_UNKNOWN,
    HISTORICAL_EVENTS,
    INCIDENT_EVENTS,
    JAVA_CRASH_EVENT,
    LIVE_INCIDENT_EVENTS,
    MAX_IDENTIFIER_BYTES,
    NATIVE_CRASH_EVENT,
    QUERY_STATE_DEGRADED,
    QUERY_STATE_LATE,
    QUERY_STATE_NO_DATA,
    QUERY_STATE_PRESENT,
    QUERY_STATE_UNAVAILABLE,
    QUERY_STATE_UNKNOWN_COVERAGE,
    QUERY_STATE_ZERO,
    SDK_HEALTH_EVENT,
    TOMBSTONE_CRASH_EVENT,
)
from androidapm_server.db.models import InboxEvent, ReleaseDecision
from androidapm_server.db.query import HostIntegrationStateCount, QueryFact, query_bucket_ms
from androidapm_server.domain import IdentityQuality
from androidapm_server.errors import ApiError
from androidapm_server.normalization import field_availability
from androidapm_server.performance_catalog import HOST_INTEGRATION_POINTS, HOST_INTEGRATION_STATES
from androidapm_server.query_auth import QueryPrincipal
from androidapm_server.timeutil import as_utc
from androidapm_server.tokens import b64url_decode, b64url_encode
from androidapm_server.trace_context import trace_link

QUERY_SOURCE = "durable_inbox"
QUERY_CURSOR_VERSION = 1
SESSION_UNAVAILABLE_REASON = "SESSION_ID_NOT_PROVIDED"
OCCURRENCE_UNAVAILABLE_REASON = "OCCURRENCE_IDENTITY_NOT_PROVIDED"
INSTALLATION_UNAVAILABLE_REASON = "INSTALLATION_IDENTITY_NOT_PROVIDED"
SDK_HEALTH_UNAVAILABLE_REASON = "SDK_HEALTH_NOT_PROVIDED"
SESSION_HEALTH_COVERAGE_INCOMPLETE_REASON = "SESSION_HEALTH_COVERAGE_INCOMPLETE"
INCIDENT_CAPTURE_DISABLED_REASON = "INCIDENT_CAPTURE_DISABLED"
INCIDENT_CAPTURE_CAPABILITY_UNKNOWN_REASON = "INCIDENT_CAPTURE_CAPABILITY_UNKNOWN"
HOST_INTEGRATION_NOT_REPORTED_REASON = "HOST_INTEGRATION_NOT_REPORTED"
HOST_INTEGRATION_COVERAGE_INCOMPLETE_REASON = "HOST_INTEGRATION_COVERAGE_INCOMPLETE"


def _to_camel(value: str) -> str:
    """Convert internal snake_case names to stable lowerCamelCase API fields."""
    head, *tail = value.split("_")
    return head + "".join(part.capitalize() for part in tail)


class QueryModel(BaseModel):
    """Base for strict lowerCamelCase Query/BFF request and response models."""

    model_config = ConfigDict(
        alias_generator=_to_camel,
        populate_by_name=True,
        extra="forbid",
    )


class QueryScope(QueryModel):
    """Scope derived exclusively from an authenticated query credential."""

    tenant_id: str
    app_id: str
    environment: str


class QueryWindow(QueryModel):
    """Half-open occurrence-time window used by product queries."""

    from_ms: int
    to_ms: int


class MetricResult(QueryModel):
    """State-bearing metric that never requires a client to infer missingness."""

    state: str
    value: int | float | None = None
    numerator: int | float | None = None
    denominator: int | float | None = None
    sample_count: int
    coverage: float | None = None
    as_of_ms: int
    source: str = QUERY_SOURCE
    reason: str | None = None


class ReleaseMetricSet(QueryModel):
    """First-slice metrics for one occurrence-bound Android release."""

    java_crash_events: MetricResult
    native_crash_events: MetricResult
    native_tombstone_events: MetricResult
    anr_events: MetricResult
    affected_installations: MetricResult
    active_installations: MetricResult
    affected_installation_ratio: MetricResult
    incident_fingerprint_count: MetricResult
    late_ratio: MetricResult
    sdk_drop_rate: MetricResult
    crash_free_sessions: MetricResult
    anr_free_sessions: MetricResult


class ReleaseSlice(QueryModel):
    """One selected release plus exclusions and quality-aware metrics."""

    release_version: str
    state: str
    declared_sample_count: int
    eligible_sample_count: int
    excluded_non_occurrence_count: int
    release_identity_coverage: float | None
    installation_identity_coverage: float | None
    metrics: ReleaseMetricSet


class ReleaseComparison(QueryModel):
    """Simple deltas that remain null whenever either source metric is unavailable."""

    java_crash_event_delta: int | None
    native_crash_event_delta: int | None
    native_tombstone_event_delta: int | None
    anr_event_delta: int | None
    affected_installation_delta: int | None
    affected_installation_ratio_delta: float | None


class ReleaseTrendPoint(QueryModel):
    """Exact occurrence-time incident counts for both compared releases."""

    bucket_start_ms: int
    bucket_end_ms: int
    new_java_crash_events: int | None
    new_anr_events: int | None
    baseline_java_crash_events: int | None
    baseline_anr_events: int | None
    new_native_crash_events: int | None
    baseline_native_crash_events: int | None
    new_native_tombstone_events: int | None
    baseline_native_tombstone_events: int | None
    new_state: str
    baseline_state: str


class ReleaseHealthResponse(QueryModel):
    """Bounded new-versus-baseline health contract for the desktop release flow."""

    request_id: str
    scope: QueryScope
    window: QueryWindow
    new_release: ReleaseSlice
    baseline_release: ReleaseSlice
    comparison: ReleaseComparison
    trend: list[ReleaseTrendPoint]


class FingerprintItem(QueryModel):
    """Aggregate incident fingerprint without raw stack or exception content."""

    fingerprint: str
    event_family: str
    event_count: int
    affected_installation_count: int | None
    first_seen_ms: int
    last_seen_ms: int


class ReleaseSummary(QueryModel):
    """One release version discovered from inbox events in the window."""

    release_version: str
    event_count: int


class ReleaseListResponse(QueryModel):
    """Release discovery result so consoles never guess version identifiers."""

    request_id: str
    scope: QueryScope
    window: QueryWindow
    items: list[ReleaseSummary]


class FingerprintResponse(QueryModel):
    """Bounded top-fingerprint result for one occurrence-bound release."""

    request_id: str
    scope: QueryScope
    window: QueryWindow
    release_version: str
    state: str
    sample_count: int
    fingerprint_coverage: float | None
    installation_reason: str | None = None
    items: list[FingerprintItem]


class IssueDistributionItem(QueryModel):
    """One bounded, low-cardinality Issue breakdown row."""

    label: str
    event_count: int
    affected_installation_count: int | None


class IssueDistributionCoverage(QueryModel):
    """Weighted dimension coverage, including retained events whose values have expired."""

    total_event_count: int
    available_event_count: int
    missing_event_count: int
    expired_event_count: int
    retention_unknown_event_count: int


class IssueDistribution(QueryModel):
    """State-bearing Issue dimension that never invents unavailable resource data."""

    dimension: str
    state: str
    reason: str | None = None
    items: list[IssueDistributionItem]
    coverage: IssueDistributionCoverage | None = None


class IssueTrendPoint(QueryModel):
    """One occurrence-time bucket for a stable incident fingerprint."""

    bucket_start_ms: int
    bucket_end_ms: int
    event_count: int | None
    affected_installation_count: int | None


class IssueDetailResponse(QueryModel):
    """L0 Issue aggregate used by the stable fingerprint detail route."""

    request_id: str
    scope: QueryScope
    window: QueryWindow
    fingerprint: str
    state: str
    reason: str | None = None
    event_family: str | None = None
    event_count: int
    affected_installation_count: int | None
    first_seen_ms: int | None = None
    last_seen_ms: int | None = None
    trend: list[IssueTrendPoint]
    releases: IssueDistribution
    scenes: IssueDistribution
    device_models: IssueDistribution
    android_versions: IssueDistribution


class HostIntegrationSummary(QueryModel):
    """Newest reported state of one host integration point across known runtime sessions."""

    point: str
    label: str
    state: str
    reason: str | None = None
    known_session_count: int
    total_session_count: int
    missing_session_count: int
    coverage: float | None
    latest_snapshot_at_ms: int | None
    state_counts: dict[str, int]


class DataQualityResponse(QueryModel):
    """Quality gates explaining whether a release query is safe to interpret."""

    request_id: str
    scope: QueryScope
    window: QueryWindow
    release_version: str | None
    state: str
    sample_count: int
    protocol_counts: dict[str, int]
    schema_version_counts: dict[str, int]
    inbox_status_counts: dict[str, int]
    release_identity: MetricResult
    installation_identity: MetricResult
    session_identity: MetricResult
    device_model_coverage: MetricResult
    os_version_coverage: MetricResult
    sdk_health: MetricResult
    late_data: MetricResult
    host_integrations: list[HostIntegrationSummary]
    host_integration_invalid_report_count: int
    host_integration_coverage: MetricResult


class SymbolizationSummary(QueryModel):
    """Non-sensitive symbolization state and tool provenance for L1 responses."""

    status: str
    fingerprint: str | None
    tool_name: str | None
    tool_version: str | None
    last_error_code: str | None


class EventSummary(QueryModel):
    """Allow-listed L1 event metadata with no arbitrary raw fields."""

    event_id: str
    trace_id: str | None = None
    span_id: str | None = None
    module: str
    name: str
    event_family: str
    app_version: str | None
    app_build: str | None
    version_code: str | None
    variant: str | None
    release_identity_quality: str
    installation_identity_quality: str
    installation_hmac: str | None
    session_identity_quality: str
    device_model: str | None
    os_version: str | None
    occurrence_timestamp_ms: int
    collection_timestamp_ms: int | None
    received_at: datetime
    timestamp_quality: str
    scene: str | None
    process_name: str | None
    thread_name: str | None
    foreground: bool | None
    incident_fingerprint: str | None
    inbox_status: str
    symbolization: SymbolizationSummary | None


class EventPageResponse(QueryModel):
    """Opaque-cursor event page whose scope and filters are server-bound."""

    request_id: str
    scope: QueryScope
    window: QueryWindow
    items: list[EventSummary]
    next_cursor: str | None


class EventMetadataResponse(QueryModel):
    """One L1 event plus safe normalization state, without raw evidence."""

    raw_available: bool = True
    request_id: str
    scope: QueryScope
    event: EventSummary
    schema_version: str
    protocol: str
    normalization_version: int
    field_states: dict[str, str]


def _validate_audit_reason(value: str, *, max_length: int) -> str:
    """Require a trimmed, printable audit rationale so whitespace cannot bypass min_length."""
    cleaned = value.strip()
    if len(cleaned) < 10 or len(cleaned) > max_length:
        raise ValueError(f"reason must contain 10-{max_length} non-whitespace characters")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError("reason must not contain control characters")
    return cleaned


class RawAccessRequest(QueryModel):
    """Explicit L2 purpose and reason required for an audited raw read."""

    purpose_code: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=10, max_length=512)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _validate_audit_reason(value, max_length=512)


class RawEventResponse(QueryModel):
    """Audited L2 evidence returned only after its audit transaction commits."""

    request_id: str
    scope: QueryScope
    event: EventSummary
    raw_payload: dict[str, Any]
    symbolized_result: dict[str, Any] | None


class ReleaseEvidence(QueryModel):
    """Allow-listed evidence summary attached to a human release decision."""

    release_state: str
    baseline_state: str | None = None
    java_crash_events: int | None = Field(default=None, ge=0)
    native_crash_events: int | None = Field(default=None, ge=0)
    native_tombstone_events: int | None = Field(default=None, ge=0)
    anr_events: int | None = Field(default=None, ge=0)
    affected_installations: int | None = Field(default=None, ge=0)
    active_installations: int | None = Field(default=None, ge=0)
    affected_installation_ratio: float | None = Field(default=None, ge=0, le=1)
    data_quality_state: str
    query_request_id: str = Field(min_length=1, max_length=64)


class ReleaseDecisionRequest(QueryModel):
    """Human-owned release action with a bounded evidence window and rationale."""

    release_version: str = Field(min_length=1, max_length=MAX_IDENTIFIER_BYTES)
    decision: str = Field(min_length=1, max_length=32)
    evidence_from_ms: int = Field(gt=0)
    evidence_to_ms: int = Field(gt=0)
    reason: str = Field(min_length=10, max_length=2_000)
    evidence: ReleaseEvidence

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _validate_audit_reason(value, max_length=2_000)


class ReleaseDecisionResponse(QueryModel):
    """Persisted human decision; the service does not automate the action."""

    id: int
    release_version: str
    decision: str
    actor: str
    evidence_from_ms: int
    evidence_to_ms: int
    reason: str
    evidence: ReleaseEvidence
    created_at: datetime


class ReleaseDecisionListResponse(QueryModel):
    """Recent human decisions within the credential's fixed scope."""

    request_id: str
    scope: QueryScope
    items: list[ReleaseDecisionResponse]


def scope_for(principal: QueryPrincipal) -> QueryScope:
    """Create a response scope from authenticated storage, never request parameters."""
    return QueryScope(
        tenant_id=principal.tenant_id,
        app_id=principal.app_id,
        environment=principal.environment,
    )


def build_release_health(
    request_id: str,
    principal: QueryPrincipal,
    facts: list[QueryFact],
    new_release: str,
    baseline_release: str,
    from_ms: int,
    to_ms: int,
    late_after_ms: int,
    min_installations: int = 100,
    min_sdk_health_coverage: float = 1.0,
) -> ReleaseHealthResponse:
    """Aggregate two explicit releases without silently choosing a baseline."""
    new_slice = _release_slice(
        facts, new_release, to_ms, late_after_ms, min_installations, min_sdk_health_coverage
    )
    baseline_slice = _release_slice(
        facts, baseline_release, to_ms, late_after_ms, min_installations, min_sdk_health_coverage
    )
    continuity_reason = _installation_continuity_reason(
        [
            fact
            for fact in facts
            if fact.app_version in {new_release, baseline_release} and _occurrence_bound(fact)
        ]
    )
    if continuity_reason:
        for release in (new_slice, baseline_slice):
            if release.eligible_sample_count:
                release.state = QUERY_STATE_UNAVAILABLE
                for field in (
                    "active_installations",
                    "affected_installations",
                    "affected_installation_ratio",
                ):
                    setattr(
                        release.metrics,
                        field,
                        _metric(
                            QUERY_STATE_UNAVAILABLE,
                            to_ms,
                            release.eligible_sample_count,
                            reason=continuity_reason,
                        ),
                    )
    return ReleaseHealthResponse(
        request_id=request_id,
        scope=scope_for(principal),
        window=QueryWindow(from_ms=from_ms, to_ms=to_ms),
        new_release=new_slice,
        baseline_release=baseline_slice,
        comparison=ReleaseComparison(
            java_crash_event_delta=_metric_delta(
                new_slice.metrics.java_crash_events,
                baseline_slice.metrics.java_crash_events,
            ),
            native_crash_event_delta=_metric_delta(
                new_slice.metrics.native_crash_events, baseline_slice.metrics.native_crash_events
            ),
            native_tombstone_event_delta=_metric_delta(
                new_slice.metrics.native_tombstone_events,
                baseline_slice.metrics.native_tombstone_events,
            ),
            anr_event_delta=_metric_delta(
                new_slice.metrics.anr_events,
                baseline_slice.metrics.anr_events,
            ),
            affected_installation_delta=_metric_delta(
                new_slice.metrics.affected_installations,
                baseline_slice.metrics.affected_installations,
            ),
            affected_installation_ratio_delta=_ratio_delta(
                new_slice.metrics.affected_installation_ratio,
                baseline_slice.metrics.affected_installation_ratio,
            ),
        ),
        trend=_release_incident_trend(
            facts,
            new_release,
            baseline_release,
            from_ms,
            to_ms,
        ),
    )


def build_top_fingerprints(
    request_id: str,
    principal: QueryPrincipal,
    facts: list[QueryFact],
    release_version: str,
    from_ms: int,
    to_ms: int,
    limit: int,
) -> FingerprintResponse:
    """Aggregate exact Crash/ANR fingerprints while keeping all raw evidence private."""
    declared = [fact for fact in facts if fact.app_version == release_version]
    eligible = [fact for fact in declared if _occurrence_bound(fact)]
    continuity_reason = _installation_continuity_reason(eligible)
    incidents = [fact for fact in eligible if (fact.module, fact.name) in INCIDENT_EVENTS]
    fingerprinted = [fact for fact in incidents if fact.incident_fingerprint is not None]
    grouped: dict[tuple[str, str], list[QueryFact]] = defaultdict(list)
    for fact in fingerprinted:
        fingerprint = fact.incident_fingerprint
        if fingerprint is not None:
            grouped[(fingerprint, _event_family(fact.module, fact.name))].append(fact)
    items = [
        FingerprintItem(
            fingerprint=fingerprint,
            event_family=event_family,
            event_count=_sample_count(group),
            affected_installation_count=_installation_count(group, continuity_reason),
            first_seen_ms=min(fact.occurrence_timestamp_ms for fact in group),
            last_seen_ms=max(
                fact.last_occurrence_timestamp_ms or fact.occurrence_timestamp_ms for fact in group
            ),
        )
        for (fingerprint, event_family), group in grouped.items()
    ]
    items.sort(key=lambda item: (-item.event_count, -item.last_seen_ms, item.fingerprint))
    coverage = _sample_count(fingerprinted) / _sample_count(incidents) if incidents else None
    if not declared:
        state = QUERY_STATE_NO_DATA
    elif not eligible:
        state = QUERY_STATE_UNAVAILABLE
    elif not incidents:
        state = QUERY_STATE_ZERO
    elif not fingerprinted:
        state = QUERY_STATE_UNAVAILABLE
    elif _sample_count(fingerprinted) < _sample_count(incidents):
        state = QUERY_STATE_DEGRADED
    else:
        state = QUERY_STATE_PRESENT
    if continuity_reason and incidents:
        state = QUERY_STATE_DEGRADED
    return FingerprintResponse(
        request_id=request_id,
        scope=scope_for(principal),
        window=QueryWindow(from_ms=from_ms, to_ms=to_ms),
        release_version=release_version,
        state=state,
        sample_count=_sample_count(incidents),
        fingerprint_coverage=coverage,
        installation_reason=continuity_reason,
        items=items[:limit],
    )


def build_issue_detail(
    request_id: str,
    principal: QueryPrincipal,
    facts: list[QueryFact],
    fingerprint: str,
    from_ms: int,
    to_ms: int,
) -> IssueDetailResponse:
    """Aggregate one stable fingerprint without exposing L1/L2 event content."""
    declared = [
        fact
        for fact in facts
        if fact.incident_fingerprint == fingerprint and (fact.module, fact.name) in INCIDENT_EVENTS
    ]
    eligible = [fact for fact in declared if _occurrence_bound(fact)]
    if not declared:
        state = QUERY_STATE_NO_DATA
        reason = "FINGERPRINT_NOT_FOUND"
    elif not eligible:
        state = QUERY_STATE_UNAVAILABLE
        reason = OCCURRENCE_UNAVAILABLE_REASON
    else:
        state = QUERY_STATE_PRESENT
        reason = None

    continuity_reason = _installation_continuity_reason(eligible)
    if eligible and continuity_reason:
        state, reason = QUERY_STATE_UNAVAILABLE, continuity_reason

    families = {_event_family(fact.module, fact.name) for fact in eligible}
    event_family = next(iter(families)) if len(families) == 1 else "MIXED" if families else None
    release_distribution = _issue_distribution(
        "release",
        eligible,
        lambda fact: fact.app_version,
        unavailable_reason=OCCURRENCE_UNAVAILABLE_REASON,
        continuity_reason=continuity_reason,
    )
    scene_distribution = _issue_distribution(
        "scene",
        eligible,
        lambda fact: fact.scene,
        unavailable_reason="SCENE_NOT_PROVIDED",
        state_for=lambda fact: (
            fact.scene_state or (EVIDENCE_AVAILABLE if fact.scene else EVIDENCE_MISSING)
        ),
        continuity_reason=continuity_reason,
    )
    unavailable_resource = _issue_distribution(
        "device_model",
        eligible,
        lambda fact: fact.device_model,
        unavailable_reason="STANDARD_DEVICE_RESOURCE_NOT_PROVIDED",
        continuity_reason=continuity_reason,
    )
    unavailable_os = _issue_distribution(
        "android_version",
        eligible,
        lambda fact: fact.os_version,
        unavailable_reason="STANDARD_OS_RESOURCE_NOT_PROVIDED",
        continuity_reason=continuity_reason,
    )
    return IssueDetailResponse(
        request_id=request_id,
        scope=scope_for(principal),
        window=QueryWindow(from_ms=from_ms, to_ms=to_ms),
        fingerprint=fingerprint,
        state=state,
        reason=reason,
        event_family=event_family,
        event_count=_sample_count(eligible),
        affected_installation_count=_installation_count(eligible, continuity_reason),
        first_seen_ms=min((fact.occurrence_timestamp_ms for fact in eligible), default=None),
        last_seen_ms=max(
            (
                fact.last_occurrence_timestamp_ms or fact.occurrence_timestamp_ms
                for fact in eligible
            ),
            default=None,
        ),
        trend=_issue_trend(eligible, from_ms, to_ms, continuity_reason=continuity_reason),
        releases=release_distribution,
        scenes=scene_distribution,
        device_models=unavailable_resource,
        android_versions=unavailable_os,
    )


def _issue_distribution(
    dimension: str,
    facts: list[QueryFact],
    value_for: Callable[[QueryFact], str | None],
    *,
    unavailable_reason: str,
    state_for: Callable[[QueryFact], str] | None = None,
    continuity_reason: str | None = None,
) -> IssueDistribution:
    """Build a deterministic top-10 aggregate for one allow-listed Issue dimension."""
    grouped: dict[str, list[QueryFact]] = defaultdict(list)
    counts: Counter[str] = Counter()
    for fact in facts:
        label = value_for(fact)
        availability = (
            state_for(fact) if state_for else EVIDENCE_AVAILABLE if label else EVIDENCE_MISSING
        )
        counts[availability] += fact.weight
        if label and availability == EVIDENCE_AVAILABLE:
            grouped[str(label)].append(fact)
    items = [
        IssueDistributionItem(
            label=label,
            event_count=_sample_count(group),
            affected_installation_count=_installation_count(group, continuity_reason),
        )
        for label, group in grouped.items()
    ]
    items.sort(key=lambda item: (-item.event_count, item.label))
    unavailable_count = (
        counts[EVIDENCE_EXPIRED] + counts[EVIDENCE_MISSING] + counts[EVIDENCE_RETENTION_UNKNOWN]
    )
    coverage_reason = (
        "SCENE_RETENTION_UNKNOWN"
        if counts[EVIDENCE_RETENTION_UNKNOWN]
        else "SCENE_EVIDENCE_EXPIRED"
        if counts[EVIDENCE_EXPIRED]
        else unavailable_reason
    )
    if not facts:
        state = QUERY_STATE_NO_DATA
        reason = None
    elif not items:
        state = QUERY_STATE_UNAVAILABLE
        reason = coverage_reason
    elif unavailable_count:
        state = QUERY_STATE_DEGRADED
        reason = coverage_reason
    else:
        state = QUERY_STATE_PRESENT
        reason = None
    return IssueDistribution(
        dimension=dimension,
        state=state,
        reason=reason,
        items=items[:10],
        coverage=IssueDistributionCoverage(
            total_event_count=_sample_count(facts),
            available_event_count=counts[EVIDENCE_AVAILABLE],
            missing_event_count=counts[EVIDENCE_MISSING],
            expired_event_count=counts[EVIDENCE_EXPIRED],
            retention_unknown_event_count=counts[EVIDENCE_RETENTION_UNKNOWN],
        ),
    )


def _issue_trend(
    facts: list[QueryFact],
    from_ms: int,
    to_ms: int,
    *,
    continuity_reason: str | None = None,
) -> list[IssueTrendPoint]:
    """Keep unobserved Issue buckets missing, rather than fabricating zero observations."""
    window_ms = to_ms - from_ms
    bucket_ms = query_bucket_ms(from_ms, to_ms)
    bucket_count = (window_ms + bucket_ms - 1) // bucket_ms
    grouped: dict[int, list[QueryFact]] = defaultdict(list)
    for fact in facts:
        bucket_index = (fact.occurrence_timestamp_ms - from_ms) // bucket_ms
        if 0 <= bucket_index < bucket_count:
            grouped[bucket_index].append(fact)
    points: list[IssueTrendPoint] = []
    for index in range(bucket_count):
        group = grouped[index]
        bucket_start = from_ms + index * bucket_ms
        points.append(
            IssueTrendPoint(
                bucket_start_ms=bucket_start,
                bucket_end_ms=min(bucket_start + bucket_ms, to_ms),
                event_count=_sample_count(group) if group else None,
                affected_installation_count=(
                    _installation_count(group, continuity_reason) if group else None
                ),
            )
        )
    return points


def _release_incident_trend(
    facts: list[QueryFact],
    new_release: str,
    baseline_release: str,
    from_ms: int,
    to_ms: int,
) -> list[ReleaseTrendPoint]:
    """Count observed incidents; a bucket needs occurrence evidence to report zero."""
    window_ms = to_ms - from_ms
    bucket_ms = query_bucket_ms(from_ms, to_ms)
    bucket_count = (window_ms + bucket_ms - 1) // bucket_ms
    grouped: dict[int, list[QueryFact]] = defaultdict(list)
    for fact in facts:
        if fact.app_version not in {new_release, baseline_release}:
            continue
        bucket_index = (fact.occurrence_timestamp_ms - from_ms) // bucket_ms
        if 0 <= bucket_index < bucket_count:
            grouped[bucket_index].append(fact)
    points: list[ReleaseTrendPoint] = []
    for index in range(bucket_count):
        new_java, new_anr, new_native, new_tombstone, new_state = _bucket_incidents(
            grouped[index], new_release
        )
        baseline_java, baseline_anr, baseline_native, baseline_tombstone, baseline_state = (
            _bucket_incidents(grouped[index], baseline_release)
        )
        bucket_start = from_ms + index * bucket_ms
        points.append(
            ReleaseTrendPoint(
                bucket_start_ms=bucket_start,
                bucket_end_ms=min(bucket_start + bucket_ms, to_ms),
                new_java_crash_events=new_java,
                new_anr_events=new_anr,
                baseline_java_crash_events=baseline_java,
                baseline_anr_events=baseline_anr,
                new_native_crash_events=new_native,
                baseline_native_crash_events=baseline_native,
                new_native_tombstone_events=new_tombstone,
                baseline_native_tombstone_events=baseline_tombstone,
                new_state=new_state,
                baseline_state=baseline_state,
            )
        )
    return points


def _bucket_incidents(
    facts: list[QueryFact], release: str
) -> tuple[int | None, int | None, int | None, int | None, str]:
    """Distinguish absent, declared-only and observed zero counts for one release bucket."""
    declared = [fact for fact in facts if fact.app_version == release]
    eligible = [fact for fact in declared if _occurrence_bound(fact)]
    if not declared:
        return None, None, None, None, QUERY_STATE_NO_DATA
    if not eligible:
        return None, None, None, None, QUERY_STATE_UNAVAILABLE
    java = sum(
        fact.weight for fact in eligible if (fact.module, fact.name) == JAVA_CRASH_EVENT
    )
    anr = sum(
        fact.weight for fact in eligible if (fact.module, fact.name) == ANR_EVENT
    )
    native = sum(
        fact.weight for fact in eligible if (fact.module, fact.name) == NATIVE_CRASH_EVENT
    )
    tombstone = sum(
        fact.weight for fact in eligible if (fact.module, fact.name) == TOMBSTONE_CRASH_EVENT
    )
    state = QUERY_STATE_PRESENT if java or anr or native or tombstone else QUERY_STATE_ZERO
    if len(eligible) < len(declared):
        state = QUERY_STATE_DEGRADED
    return java, anr, native, tombstone, state


def build_data_quality(
    request_id: str,
    principal: QueryPrincipal,
    facts: list[QueryFact],
    release_version: str | None,
    from_ms: int,
    to_ms: int,
    late_after_ms: int,
    *,
    host_state_counts: Sequence[HostIntegrationStateCount],
    started_sessions: int,
    invalid_host_reports: int,
) -> DataQualityResponse:
    """Explain identity, SDK-health, late-data, host-integration, and inbox coverage."""
    selected = (
        [fact for fact in facts if fact.app_version == release_version]
        if release_version is not None
        else facts
    )
    sample_count = _sample_count(selected)
    occurrence_count = sum(fact.weight for fact in selected if _occurrence_bound(fact))
    installation_count = sum(
        fact.weight
        for fact in selected
        if _occurrence_bound(fact) and fact.installation_hmac is not None
    )
    sdk_facts = [fact for fact in selected if (fact.module, fact.name) == SDK_HEALTH_EVENT]
    dropped = [
        fact
        for fact in sdk_facts
        if (fact.sdk_drop_count is not None and fact.sdk_drop_count > 0)
        or (fact.sdk_drop_rate is not None and fact.sdk_drop_rate > 0)
    ]
    late_count = sum(fact.weight for fact in selected if _is_late(fact, late_after_ms))
    release_metric = _coverage_metric(
        occurrence_count,
        sample_count,
        to_ms,
        OCCURRENCE_UNAVAILABLE_REASON,
    )
    installation_metric = _coverage_metric(
        installation_count,
        occurrence_count,
        to_ms,
        INSTALLATION_UNAVAILABLE_REASON,
    )
    if not selected:
        sdk_metric = _metric(QUERY_STATE_NO_DATA, to_ms, 0)
        late_metric = _metric(QUERY_STATE_NO_DATA, to_ms, 0)
        state = QUERY_STATE_NO_DATA
    else:
        sdk_metric = _sdk_health_metric(sdk_facts, to_ms)
        late_metric = _metric(
            QUERY_STATE_LATE if late_count else QUERY_STATE_ZERO,
            to_ms,
            sample_count,
            value=late_count / sample_count,
            numerator=late_count,
            denominator=sample_count,
        )
        if occurrence_count == 0:
            state = QUERY_STATE_UNAVAILABLE
        elif occurrence_count < sample_count or installation_count < occurrence_count or dropped:
            state = QUERY_STATE_DEGRADED
        elif late_count:
            state = QUERY_STATE_LATE
        elif sdk_metric.state == QUERY_STATE_UNAVAILABLE:
            state = QUERY_STATE_UNAVAILABLE
        else:
            state = QUERY_STATE_PRESENT
    continuity_reason = _installation_continuity_reason(selected)
    if continuity_reason and selected:
        state = QUERY_STATE_UNAVAILABLE
        installation_metric = _metric(
            QUERY_STATE_UNAVAILABLE, to_ms, sample_count, reason=continuity_reason
        )
    session_continuity_reason = _session_continuity_reason(selected)
    host_integrations, host_coverage = build_host_integrations(
        host_state_counts,
        started_sessions,
        bool(selected),
        to_ms,
        session_continuity_reason=session_continuity_reason,
    )
    return DataQualityResponse(
        request_id=request_id,
        scope=scope_for(principal),
        window=QueryWindow(from_ms=from_ms, to_ms=to_ms),
        release_version=release_version,
        state=state,
        sample_count=sample_count,
        protocol_counts=dict(sorted(_fact_counts(selected, lambda fact: fact.protocol).items())),
        schema_version_counts=dict(
            sorted(_fact_counts(selected, lambda fact: fact.schema_version).items())
        ),
        inbox_status_counts=dict(
            sorted(_fact_counts(selected, lambda fact: fact.inbox_status).items())
        ),
        release_identity=release_metric,
        installation_identity=installation_metric,
        session_identity=_coverage_metric(
            sum(fact.weight for fact in selected if _occurrence_bound(fact) and fact.session_hmac),
            occurrence_count,
            to_ms,
            SESSION_UNAVAILABLE_REASON,
        ),
        device_model_coverage=_coverage_metric(
            sum(fact.weight for fact in selected if _occurrence_bound(fact) and fact.device_model),
            occurrence_count,
            to_ms,
            "STANDARD_DEVICE_RESOURCE_NOT_PROVIDED",
        ),
        os_version_coverage=_coverage_metric(
            sum(fact.weight for fact in selected if _occurrence_bound(fact) and fact.os_version),
            occurrence_count,
            to_ms,
            "STANDARD_OS_RESOURCE_NOT_PROVIDED",
        ),
        sdk_health=sdk_metric,
        late_data=late_metric,
        host_integrations=host_integrations,
        host_integration_invalid_report_count=invalid_host_reports,
        host_integration_coverage=host_coverage,
    )


def build_host_integrations(
    state_counts: Sequence[HostIntegrationStateCount],
    started_sessions: int,
    has_samples: bool,
    as_of_ms: int,
    *,
    session_continuity_reason: str | None = None,
) -> tuple[list[HostIntegrationSummary], MetricResult]:
    """Summarize SQL-reduced host integration evidence; silence is never a verdict.

    Each count is the number of started sessions whose newest valid report for that
    point recorded that state. Missing integration evidence keeps the point unavailable
    or its coverage unknown; it never claims the host wired or failed to wire a module.
    When the session HMAC key rotates inside the window, sessions started under one
    epoch cannot be joined to snapshots under another, so host integration stays
    explicitly UNAVAILABLE instead of silently under-reporting coverage.
    """
    if has_samples and session_continuity_reason is not None:
        items = [
            HostIntegrationSummary(
                point=point,
                label=label,
                state=QUERY_STATE_UNAVAILABLE,
                reason=session_continuity_reason,
                known_session_count=0,
                total_session_count=0,
                missing_session_count=0,
                coverage=None,
                latest_snapshot_at_ms=None,
                state_counts={},
            )
            for point, label in HOST_INTEGRATION_POINTS
        ]
        coverage_metric = _metric(
            QUERY_STATE_UNAVAILABLE,
            as_of_ms,
            0,
            reason=session_continuity_reason,
        )
        return items, coverage_metric
    state_names = {int(value): name for value, name in HOST_INTEGRATION_STATES}
    by_point: dict[int, list[HostIntegrationStateCount]] = defaultdict(list)
    for count in state_counts:
        by_point[count.point].append(count)
    items = []
    for point, label in HOST_INTEGRATION_POINTS:
        reported = by_point.get(int(point), [])
        known = sum(count.session_count for count in reported)
        state, reason = _host_integration_state(has_samples, known, started_sessions)
        per_state: dict[str, int] = defaultdict(int)
        for count in reported:
            per_state[state_names[count.state]] += count.session_count
        items.append(
            HostIntegrationSummary(
                point=point,
                label=label,
                state=state,
                reason=reason,
                known_session_count=known,
                total_session_count=started_sessions,
                missing_session_count=started_sessions - known,
                coverage=known / started_sessions if started_sessions else None,
                latest_snapshot_at_ms=max(
                    (count.latest_snapshot_at_ms for count in reported), default=None
                ),
                state_counts=dict(sorted(per_state.items())),
            )
        )
    known_pairs = sum(count.session_count for count in state_counts)
    expected = started_sessions * len(HOST_INTEGRATION_POINTS)
    coverage_metric = _metric(QUERY_STATE_NO_DATA, as_of_ms, 0)
    if has_samples:
        state, reason = _host_integration_state(has_samples, known_pairs, expected)
        coverage_metric = _metric(
            state,
            as_of_ms,
            expected,
            value=known_pairs / expected if known_pairs else None,
            numerator=known_pairs,
            denominator=expected,
            coverage=known_pairs / expected if expected else None,
            reason=reason,
        )
    return items, coverage_metric


def _host_integration_state(has_samples: bool, known: int, expected: int) -> tuple[str, str | None]:
    """Pick the evidence state of host integration reports from their share of the expected ones."""
    if not has_samples:
        return QUERY_STATE_NO_DATA, None
    if expected == 0:
        return QUERY_STATE_UNAVAILABLE, SESSION_UNAVAILABLE_REASON
    if known == 0:
        return QUERY_STATE_UNAVAILABLE, HOST_INTEGRATION_NOT_REPORTED_REASON
    if known < expected:
        return QUERY_STATE_UNKNOWN_COVERAGE, HOST_INTEGRATION_COVERAGE_INCOMPLETE_REASON
    return QUERY_STATE_PRESENT, None


def event_summary(event: InboxEvent) -> EventSummary:
    """Project a durable event to the explicit L1 allow-list."""
    payload = event.payload_json
    normalized = event.normalized_json
    symbol_job = event.symbolization_job
    symbolization = None
    if symbol_job is not None:
        symbolization = SymbolizationSummary(
            status=symbol_job.status,
            fingerprint=symbol_job.fingerprint_sha256,
            tool_name=symbol_job.tool_name,
            tool_version=symbol_job.tool_version,
            last_error_code=symbol_job.last_error_code,
        )
    trace_id, span_id = trace_link(payload.get("fields"))
    return EventSummary(
        event_id=event.event_id,
        trace_id=trace_id,
        span_id=span_id,
        module=_string_value(payload, "module") or "",
        name=_string_value(payload, "name") or "",
        event_family=_string_value(normalized, "event_family") or "UNREGISTERED",
        app_version=event.app_version,
        app_build=event.app_build,
        version_code=event.version_code,
        variant=event.variant,
        release_identity_quality=event.release_identity_quality,
        installation_identity_quality=event.installation_identity_quality,
        installation_hmac=event.installation_hmac,
        session_identity_quality=event.session_identity_quality,
        device_model=event.device_model,
        os_version=event.os_version,
        occurrence_timestamp_ms=event.occurrence_timestamp_ms,
        collection_timestamp_ms=event.collection_timestamp_ms,
        received_at=as_utc(event.received_at),
        timestamp_quality=event.timestamp_quality,
        scene=_string_value(payload, "scene"),
        process_name=_string_value(payload, "process_name", "processName"),
        thread_name=_string_value(payload, "thread_name", "threadName"),
        foreground=_bool_value(payload, "foreground"),
        incident_fingerprint=event.incident_fingerprint,
        inbox_status=event.status,
        symbolization=symbolization,
    )


def field_states(event: InboxEvent) -> dict[str, str]:
    """Report retention-aware availability, including rows pruned before state tracking."""
    return field_availability(event.normalized_json, raw_pruned=event.raw_pruned_at is not None)


def decision_response(decision: ReleaseDecision) -> ReleaseDecisionResponse:
    """Convert a durable decision and its allow-listed evidence back to the API model."""
    return ReleaseDecisionResponse(
        id=decision.id,
        release_version=decision.release_version,
        decision=decision.decision,
        actor=decision.actor,
        evidence_from_ms=decision.evidence_from_ms,
        evidence_to_ms=decision.evidence_to_ms,
        reason=decision.reason,
        evidence=ReleaseEvidence.model_validate(decision.evidence_json),
        created_at=as_utc(decision.created_at),
    )


def cursor_filter_hash(
    principal: QueryPrincipal,
    from_ms: int,
    to_ms: int,
    release_version: str | None,
    module: str | None,
    name: str | None,
    fingerprint: str | None,
) -> str:
    """Bind an event cursor to scope, window, and every active filter."""
    value = {
        "tenant": principal.tenant_id,
        "app": principal.app_id,
        "environment": principal.environment,
        "from": from_ms,
        "to": to_ms,
        "release": release_version,
        "module": module,
        "name": name,
        "fingerprint": fingerprint,
    }
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def encode_cursor(
    timestamp_ms: int,
    row_id: int,
    filter_hash: str,
    key_b64: str,
) -> str:
    """Create an integrity-protected URL-safe cursor with no authorization semantics."""
    key = _cursor_key(key_b64)
    payload = json.dumps(
        {"v": QUERY_CURSOR_VERSION, "t": timestamp_ms, "i": row_id, "f": filter_hash},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    signature = hmac.new(key, payload, hashlib.sha256).digest()
    return f"{b64url_encode(payload)}.{b64url_encode(signature)}"


def decode_cursor(cursor: str, filter_hash: str, key_b64: str) -> tuple[int, int]:
    """Verify a cursor signature and reject reuse under a different scoped query."""
    key = _cursor_key(key_b64)
    try:
        encoded_payload, encoded_signature = cursor.split(".", maxsplit=1)
        payload = b64url_decode(encoded_payload)
        signature = b64url_decode(encoded_signature)
        expected = hmac.new(key, payload, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("signature mismatch")
        value = json.loads(payload)
        if not isinstance(value, dict):
            raise ValueError("payload is not an object")
        version = value.get("v")
        timestamp_ms = value.get("t")
        row_id = value.get("i")
        bound_filter = value.get("f")
        if (
            version != QUERY_CURSOR_VERSION
            or not isinstance(timestamp_ms, int)
            or isinstance(timestamp_ms, bool)
            or not isinstance(row_id, int)
            or isinstance(row_id, bool)
            or timestamp_ms <= 0
            or row_id <= 0
            or not isinstance(bound_filter, str)
            or not hmac.compare_digest(bound_filter, filter_hash)
        ):
            raise ValueError("cursor payload is invalid")
    except (
        ValueError,
        TypeError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        binascii.Error,
    ) as error:
        raise ApiError(400, "invalid_cursor", "The pagination cursor is invalid") from error
    return timestamp_ms, row_id


def _release_slice(
    facts: list[QueryFact],
    release_version: str,
    as_of_ms: int,
    late_after_ms: int,
    min_installations: int,
    min_sdk_health_coverage: float,
) -> ReleaseSlice:
    """Build quality-gated metrics for one explicit release value."""
    declared = [fact for fact in facts if fact.app_version == release_version]
    eligible = [fact for fact in declared if _occurrence_bound(fact)]
    incidents = [fact for fact in eligible if (fact.module, fact.name) in LIVE_INCIDENT_EVENTS]
    java_count = sum(
        fact.weight for fact in incidents if (fact.module, fact.name) == JAVA_CRASH_EVENT
    )
    anr_count = sum(
        fact.weight for fact in incidents if (fact.module, fact.name) == ANR_EVENT
    )
    native_count = sum(
        fact.weight for fact in eligible if (fact.module, fact.name) == NATIVE_CRASH_EVENT
    )
    tombstone_count = sum(
        fact.weight for fact in eligible if (fact.module, fact.name) == TOMBSTONE_CRASH_EVENT
    )
    active_installations = {
        fact.installation_hmac for fact in eligible if fact.installation_hmac is not None
    }
    affected_installations = {
        fact.installation_hmac for fact in incidents if fact.installation_hmac is not None
    }
    installation_eligible = sum(
        fact.weight for fact in eligible if fact.installation_hmac is not None
    )
    release_coverage = _sample_count(eligible) / _sample_count(declared) if declared else None
    installation_coverage = installation_eligible / _sample_count(eligible) if eligible else None
    late_count = sum(fact.weight for fact in eligible if _is_late(fact, late_after_ms))
    sdk_facts = [fact for fact in eligible if (fact.module, fact.name) == SDK_HEALTH_EVENT]
    dropped = [
        fact
        for fact in sdk_facts
        if (fact.sdk_drop_count is not None and fact.sdk_drop_count > 0)
        or (fact.sdk_drop_rate is not None and fact.sdk_drop_rate > 0)
    ]
    quality_state, quality_reason = _release_quality_state(
        declared,
        eligible,
        installation_eligible,
        dropped,
        late_count,
    )
    java_metric = _count_metric(
        java_count, _sample_count(eligible), as_of_ms, quality_state, quality_reason
    )
    native_metric = _count_metric(
        native_count, _sample_count(eligible), as_of_ms, quality_state, quality_reason
    )
    tombstone_metric = _count_metric(
        tombstone_count, _sample_count(eligible), as_of_ms, quality_state, quality_reason
    )
    anr_metric = _count_metric(
        anr_count, _sample_count(eligible), as_of_ms, quality_state, quality_reason
    )
    if not declared:
        active_metric = _metric(QUERY_STATE_NO_DATA, as_of_ms, 0)
        affected_metric = _metric(QUERY_STATE_NO_DATA, as_of_ms, 0)
        ratio_metric = _metric(QUERY_STATE_NO_DATA, as_of_ms, 0)
    elif not eligible:
        active_metric = _metric(
            QUERY_STATE_UNAVAILABLE,
            as_of_ms,
            _sample_count(declared),
            reason=OCCURRENCE_UNAVAILABLE_REASON,
        )
        affected_metric = active_metric.model_copy()
        ratio_metric = active_metric.model_copy()
    elif installation_eligible == 0:
        active_metric = _metric(
            QUERY_STATE_UNAVAILABLE,
            as_of_ms,
            _sample_count(eligible),
            reason=INSTALLATION_UNAVAILABLE_REASON,
        )
        affected_metric = active_metric.model_copy()
        ratio_metric = active_metric.model_copy()
    else:
        install_state = (
            QUERY_STATE_DEGRADED
            if installation_eligible < _sample_count(eligible)
            else QUERY_STATE_PRESENT
        )
        active_count = len(active_installations)
        affected_count = len(affected_installations)
        active_metric = _metric(
            QUERY_STATE_ZERO if active_count == 0 else install_state,
            as_of_ms,
            _sample_count(eligible),
            value=active_count,
            coverage=installation_coverage,
        )
        affected_metric = _metric(
            QUERY_STATE_ZERO
            if affected_count == 0 and install_state == QUERY_STATE_PRESENT
            else install_state,
            as_of_ms,
            _sample_count(incidents),
            value=affected_count,
            coverage=(
                sum(fact.weight for fact in incidents if fact.installation_hmac is not None)
                / _sample_count(incidents)
                if incidents
                else 1.0
            ),
        )
        if install_state == QUERY_STATE_DEGRADED:
            ratio_metric = _metric(
                QUERY_STATE_DEGRADED,
                as_of_ms,
                _sample_count(eligible),
                numerator=affected_count,
                denominator=active_count,
                coverage=installation_coverage,
                reason="INSTALLATION_IDENTITY_COVERAGE_INCOMPLETE",
            )
        elif active_count == 0:
            ratio_metric = _metric(
                QUERY_STATE_NO_DATA,
                as_of_ms,
                _sample_count(eligible),
                numerator=affected_count,
                denominator=0,
            )
        else:
            ratio = affected_count / active_count
            ratio_metric = _metric(
                QUERY_STATE_ZERO if affected_count == 0 else QUERY_STATE_PRESENT,
                as_of_ms,
                _sample_count(eligible),
                value=ratio,
                numerator=affected_count,
                denominator=active_count,
                coverage=1.0,
            )
    fingerprints = {fact.incident_fingerprint for fact in incidents if fact.incident_fingerprint}
    fingerprint_coverage = (
        sum(fact.weight for fact in incidents if fact.incident_fingerprint is not None)
        / _sample_count(incidents)
        if incidents
        else None
    )
    if not incidents and eligible:
        fingerprint_metric = _metric(QUERY_STATE_ZERO, as_of_ms, _sample_count(eligible), value=0)
    elif incidents and not fingerprints:
        fingerprint_metric = _metric(
            QUERY_STATE_UNAVAILABLE,
            as_of_ms,
            _sample_count(incidents),
            reason="INCIDENT_FINGERPRINT_NOT_PROVIDED",
        )
    elif incidents:
        fingerprint_metric = _metric(
            QUERY_STATE_DEGRADED if fingerprint_coverage != 1.0 else QUERY_STATE_PRESENT,
            as_of_ms,
            _sample_count(incidents),
            value=len(fingerprints),
            coverage=fingerprint_coverage,
        )
    else:
        fingerprint_metric = _metric(
            quality_state, as_of_ms, _sample_count(declared), reason=quality_reason
        )
    late_metric = (
        _metric(QUERY_STATE_NO_DATA, as_of_ms, 0)
        if not declared
        else _metric(
            QUERY_STATE_UNAVAILABLE,
            as_of_ms,
            _sample_count(declared),
            reason=OCCURRENCE_UNAVAILABLE_REASON,
        )
        if not eligible
        else _metric(
            QUERY_STATE_LATE if late_count else QUERY_STATE_ZERO,
            as_of_ms,
            _sample_count(eligible),
            value=late_count / _sample_count(eligible),
            numerator=late_count,
            denominator=_sample_count(eligible),
        )
    )
    sdk_metric = _sdk_health_metric(sdk_facts, as_of_ms)
    if not declared:
        sdk_metric = _metric(QUERY_STATE_NO_DATA, as_of_ms, 0)
    valid_sdk_installations = {
        fact.installation_hmac
        for fact in sdk_facts
        if _valid_sdk_health(fact) and fact.installation_hmac is not None
    }
    sdk_coverage = (
        len(valid_sdk_installations) / len(active_installations) if active_installations else None
    )
    sdk_metric.coverage = sdk_coverage
    gate_state, gate_reason = quality_state, quality_reason
    if gate_state == QUERY_STATE_PRESENT:
        if sdk_metric.state not in {QUERY_STATE_PRESENT, QUERY_STATE_ZERO}:
            gate_state, gate_reason = sdk_metric.state, sdk_metric.reason
        elif sdk_coverage is None or sdk_coverage < min_sdk_health_coverage:
            gate_state, gate_reason = (
                QUERY_STATE_UNKNOWN_COVERAGE,
                "SDK_HEALTH_INSTALLATION_COVERAGE_INCOMPLETE",
            )
        elif len(active_installations) < min_installations:
            gate_state, gate_reason = QUERY_STATE_UNAVAILABLE, "INSUFFICIENT_INSTALLATION_SAMPLE"
    if gate_state != QUERY_STATE_PRESENT and eligible:
        ratio_metric = _metric(
            gate_state,
            as_of_ms,
            _sample_count(eligible),
            numerator=len(affected_installations),
            denominator=len(active_installations),
            coverage=installation_coverage,
            reason=gate_reason,
        )
        quality_state = gate_state
    crash_sessions, anr_sessions = _session_metrics(
        declared, eligible, as_of_ms, gate_state, gate_reason
    )
    return ReleaseSlice(
        release_version=release_version,
        state=quality_state,
        declared_sample_count=_sample_count(declared),
        eligible_sample_count=_sample_count(eligible),
        excluded_non_occurrence_count=_sample_count(declared) - _sample_count(eligible),
        release_identity_coverage=release_coverage,
        installation_identity_coverage=installation_coverage,
        metrics=ReleaseMetricSet(
            java_crash_events=java_metric,
            native_crash_events=native_metric,
            native_tombstone_events=tombstone_metric,
            anr_events=anr_metric,
            affected_installations=affected_metric,
            active_installations=active_metric,
            affected_installation_ratio=ratio_metric,
            incident_fingerprint_count=fingerprint_metric,
            late_ratio=late_metric,
            sdk_drop_rate=sdk_metric,
            crash_free_sessions=crash_sessions,
            anr_free_sessions=anr_sessions,
        ),
    )


def _session_metrics(
    declared: list[QueryFact],
    eligible: list[QueryFact],
    as_of_ms: int,
    gate_state: str,
    gate_reason: str | None,
) -> tuple[MetricResult, MetricResult]:
    """Count explicitly started SDK runtime sessions; never infer sessions from other events."""
    runtime = [fact for fact in eligible if (fact.module, fact.name) not in HISTORICAL_EVENTS]
    known = [
        fact
        for fact in runtime
        if fact.session_hmac is not None
        and fact.session_identity_quality == IdentityQuality.OCCURRENCE_BOUND.value
    ]
    starts = {
        (fact.session_hmac_key_version, fact.session_hmac)
        for fact in known
        if fact.session_start_valid
    }
    observed = {(fact.session_hmac_key_version, fact.session_hmac) for fact in known}
    coverage = _sample_count(known) / _sample_count(runtime) if runtime else None
    reason: str | None = None
    state = QUERY_STATE_PRESENT
    if not declared:
        state = QUERY_STATE_NO_DATA
    elif not known:
        state, reason = QUERY_STATE_UNAVAILABLE, SESSION_UNAVAILABLE_REASON
    elif len({fact.session_hmac_key_version for fact in known}) > 1:
        state, reason = QUERY_STATE_UNAVAILABLE, "SESSION_KEY_ROTATION_BREAKS_CONTINUITY"
    elif coverage != 1 or _sample_count(eligible) != _sample_count(declared):
        state, reason = QUERY_STATE_UNKNOWN_COVERAGE, "SESSION_IDENTITY_COVERAGE_INCOMPLETE"
    elif not starts or observed - starts:
        state, reason = QUERY_STATE_UNKNOWN_COVERAGE, "SESSION_START_NOT_IN_WINDOW"
    elif gate_state != QUERY_STATE_PRESENT:
        state, reason = gate_state, gate_reason
    failures = (
        {
            (fact.session_hmac_key_version, fact.session_hmac)
            for fact in known
            if (fact.module, fact.name) in CRASH_SESSION_FAILURE_EVENTS
        },
        {
            (fact.session_hmac_key_version, fact.session_hmac)
            for fact in known
            if (fact.module, fact.name) in ANR_SESSION_FAILURE_EVENTS
        },
    )
    health = [fact for fact in known if (fact.module, fact.name) == SDK_HEALTH_EVENT]
    health_sessions = {(fact.session_hmac_key_version, fact.session_hmac) for fact in health}
    capture_channels = (
        [
            value
            for fact in health
            for value in (fact.java_crash_capture_available, fact.native_crash_capture_available)
        ],
        [fact.anr_capture_available for fact in health],
    )
    results = []
    for affected, channels in zip(failures, capture_channels, strict=True):
        metric_state, metric_reason = state, reason
        if state == QUERY_STATE_PRESENT:
            # "No incident observed" is not crash-free when the detector was off or unreported.
            if health_sessions != starts or any(not _valid_sdk_health(fact) for fact in health):
                metric_state = QUERY_STATE_UNKNOWN_COVERAGE
                metric_reason = SESSION_HEALTH_COVERAGE_INCOMPLETE_REASON
            elif any(channel is False for channel in channels):
                metric_state = QUERY_STATE_UNAVAILABLE
                metric_reason = INCIDENT_CAPTURE_DISABLED_REASON
            elif not channels or any(channel is None for channel in channels):
                metric_state = QUERY_STATE_UNKNOWN_COVERAGE
                metric_reason = INCIDENT_CAPTURE_CAPABILITY_UNKNOWN_REASON
        denominator = len(starts)
        numerator = denominator - len(affected & starts)
        computable = metric_state == QUERY_STATE_PRESENT and denominator > 0
        results.append(
            _metric(
                metric_state,
                as_of_ms,
                _sample_count(runtime),
                value=numerator / denominator if computable else None,
                numerator=numerator if computable else None,
                denominator=denominator if denominator else None,
                coverage=coverage,
                reason=metric_reason,
            )
        )
    return results[0], results[1]


def _valid_sdk_health(fact: QueryFact) -> bool:
    """Require reported, valid fields and a non-empty emission sample for a real zero."""
    return (
        fact.sdk_health_valid is True
        and fact.sdk_drop_count is not None
        and fact.sdk_drop_count >= 0
        and fact.sdk_drop_rate is not None
        and 0 <= fact.sdk_drop_rate <= 1
    )


def _sdk_health_metric(facts: list[QueryFact], as_of_ms: int) -> MetricResult:
    """Never convert absent/invalid SDK counters or denominators into zero loss."""
    if not facts:
        return _metric(QUERY_STATE_UNAVAILABLE, as_of_ms, 0, reason=SDK_HEALTH_UNAVAILABLE_REASON)
    if not all(_valid_sdk_health(fact) for fact in facts):
        return _metric(
            QUERY_STATE_UNAVAILABLE,
            as_of_ms,
            _sample_count(facts),
            reason="SDK_HEALTH_FIELDS_OR_SAMPLE_INVALID",
        )
    dropped = any((fact.sdk_drop_count or 0) > 0 or (fact.sdk_drop_rate or 0) > 0 for fact in facts)
    return _metric(
        QUERY_STATE_DEGRADED if dropped else QUERY_STATE_ZERO,
        as_of_ms,
        _sample_count(facts),
        value=max(fact.sdk_drop_rate for fact in facts if fact.sdk_drop_rate is not None),
        reason="SDK_REPORTED_DROPS" if dropped else None,
    )


def _release_quality_state(
    declared: list[QueryFact],
    eligible: list[QueryFact],
    installation_eligible: int,
    dropped: list[QueryFact],
    late_count: int,
) -> tuple[str, str | None]:
    """Choose a deterministic quality state with missing identity taking precedence."""
    if not declared:
        return QUERY_STATE_NO_DATA, None
    if not eligible:
        return QUERY_STATE_UNAVAILABLE, OCCURRENCE_UNAVAILABLE_REASON
    if _sample_count(eligible) < _sample_count(declared):
        return QUERY_STATE_DEGRADED, "RELEASE_IDENTITY_COVERAGE_INCOMPLETE"
    if installation_eligible < _sample_count(eligible):
        return QUERY_STATE_DEGRADED, "INSTALLATION_IDENTITY_COVERAGE_INCOMPLETE"
    if dropped:
        return QUERY_STATE_DEGRADED, "SDK_REPORTED_DROPS"
    if late_count:
        return QUERY_STATE_LATE, "LATE_DATA_PRESENT"
    return QUERY_STATE_PRESENT, None


def _count_metric(
    count: int,
    sample_count: int,
    as_of_ms: int,
    quality_state: str,
    reason: str | None,
) -> MetricResult:
    """Keep count values visible when degraded, but never manufacture unavailable counts."""
    if quality_state in {QUERY_STATE_NO_DATA, QUERY_STATE_UNAVAILABLE}:
        return _metric(quality_state, as_of_ms, sample_count, reason=reason)
    state = (
        quality_state
        if quality_state != QUERY_STATE_PRESENT
        else (QUERY_STATE_ZERO if count == 0 else QUERY_STATE_PRESENT)
    )
    return _metric(state, as_of_ms, sample_count, value=count, reason=reason)


def _coverage_metric(
    numerator: int,
    denominator: int,
    as_of_ms: int,
    missing_reason: str,
) -> MetricResult:
    """Represent coverage without treating a missing denominator as zero health."""
    if denominator == 0:
        return _metric(QUERY_STATE_NO_DATA, as_of_ms, 0)
    if numerator == 0:
        return _metric(
            QUERY_STATE_UNAVAILABLE,
            as_of_ms,
            denominator,
            numerator=0,
            denominator=denominator,
            coverage=0.0,
            reason=missing_reason,
        )
    coverage = numerator / denominator
    return _metric(
        QUERY_STATE_PRESENT if numerator == denominator else QUERY_STATE_DEGRADED,
        as_of_ms,
        denominator,
        value=coverage,
        numerator=numerator,
        denominator=denominator,
        coverage=coverage,
        reason=None if numerator == denominator else "IDENTITY_COVERAGE_INCOMPLETE",
    )


def _metric(
    state: str,
    as_of_ms: int,
    sample_count: int,
    *,
    value: int | float | None = None,
    numerator: int | float | None = None,
    denominator: int | float | None = None,
    coverage: float | None = None,
    reason: str | None = None,
) -> MetricResult:
    """Build one uniform metric response."""
    return MetricResult(
        state=state,
        value=value,
        numerator=numerator,
        denominator=denominator,
        sample_count=sample_count,
        coverage=coverage,
        as_of_ms=as_of_ms,
        reason=reason,
    )


def _metric_delta(new: MetricResult, baseline: MetricResult) -> int | None:
    """Return an integer delta only when both metric values are concrete integers."""
    if type(new.value) is not int or type(baseline.value) is not int:
        return None
    return new.value - baseline.value


def _ratio_delta(new: MetricResult, baseline: MetricResult) -> float | None:
    """Return a ratio delta only when both gated ratios are available."""
    if new.state not in {QUERY_STATE_PRESENT, QUERY_STATE_ZERO} or baseline.state not in {
        QUERY_STATE_PRESENT,
        QUERY_STATE_ZERO,
    }:
        return None
    if new.value is None or baseline.value is None:
        return None
    if isinstance(new.value, bool) or isinstance(baseline.value, bool):
        return None
    return float(new.value) - float(baseline.value)


def _installation_continuity_reason(facts: list[QueryFact]) -> str | None:
    """HMAC epochs cannot be joined without a separately authorized alias mechanism."""
    identified = [fact for fact in facts if fact.installation_hmac is not None]
    if any(fact.installation_hmac_key_version is None for fact in identified):
        return "INSTALLATION_HMAC_VERSION_MISSING"
    if len({fact.installation_hmac_key_version for fact in identified}) > 1:
        return "INSTALLATION_HMAC_CONTINUITY_BREAK"
    return None


def _session_continuity_reason(facts: list[QueryFact]) -> str | None:
    """Detect session HMAC key rotation so cross-epoch joins never under-report coverage."""
    session_versions = {
        fact.session_hmac_key_version
        for fact in facts
        if _occurrence_bound(fact)
        and fact.session_identity_quality == IdentityQuality.OCCURRENCE_BOUND.value
        and fact.session_hmac is not None
        and fact.session_hmac_key_version is not None
    }
    if len(session_versions) > 1:
        return "SESSION_KEY_ROTATION_BREAKS_CONTINUITY"
    return None


def _installation_count(facts: list[QueryFact], continuity_reason: str | None) -> int | None:
    """Count distinct pseudonyms only within one verified key epoch and complete identity."""
    if continuity_reason:
        return None
    if any(fact.installation_hmac is None for fact in facts):
        return None
    return len({fact.installation_hmac for fact in facts})


def _sample_count(facts: list[QueryFact]) -> int:
    """Count original events represented by the SQL projection."""
    return sum(fact.weight for fact in facts)


def _fact_counts(facts: list[QueryFact], value_for: Callable[[QueryFact], str]) -> Counter[str]:
    """Preserve exact event counts in low-cardinality quality distributions."""
    counts: Counter[str] = Counter()
    for fact in facts:
        counts[value_for(fact)] += fact.weight
    return counts


def _occurrence_bound(fact: QueryFact) -> bool:
    """Return whether a release identity was frozen when the event occurred."""
    return fact.release_identity_quality == IdentityQuality.OCCURRENCE_BOUND.value


def _is_late(fact: QueryFact, late_after_ms: int) -> bool:
    """Compare receive time to occurrence time without mixing either query axis."""
    if fact.late is not None:
        return fact.late
    if fact.received_at is None:
        return False
    received_ms = int(as_utc(fact.received_at).timestamp() * 1_000)
    return received_ms - fact.occurrence_timestamp_ms > late_after_ms


def _event_family(module: str, name: str) -> str:
    """Map only exact product events; crash-module membership alone is insufficient."""
    return EVENT_FAMILIES.get((module, name), "UNREGISTERED")


def _string_value(value: dict[str, Any], *keys: str) -> str | None:
    """Read the first string from compatible durable field spellings."""
    for key in keys:
        item = value.get(key)
        if isinstance(item, str):
            return item
    return None


def _bool_value(value: dict[str, Any], key: str) -> bool | None:
    """Read a real boolean without coercing arbitrary raw values."""
    item = value.get(key)
    return item if isinstance(item, bool) else None


@lru_cache(maxsize=4)
def _decode_cursor_key(value: str) -> bytes:
    """Decode the dedicated cursor key once per configured value."""
    return base64.b64decode(value, validate=True)


def _cursor_key(value: str) -> bytes:
    """Decode a dedicated cursor HMAC key and fail closed when it is absent or weak."""
    try:
        key = _decode_cursor_key(value)
    except (ValueError, binascii.Error) as error:
        raise ApiError(
            503,
            "query_cursor_unavailable",
            "Query pagination is not configured",
            True,
        ) from error
    if len(key) < 32:
        raise ApiError(
            503,
            "query_cursor_unavailable",
            "Query pagination is not configured",
            True,
        )
    return key
