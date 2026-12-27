import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { AlertTriangle, ArrowRight, RefreshCw } from "lucide-react";
import { Link, useOutletContext } from "react-router-dom";

import { ApiFailure, getDataQuality, getFingerprints, getReleaseHealth, getReleases } from "../../api";
import { StateBadge } from "../../components/StateBadge";
import { formatDateTime, formatPercent, shortId } from "../../format";
import type { DataQuality, Fingerprints, QueryState, ReleaseHealth } from "../../types";
import type { ConsoleContextValue } from "../context";
import { useRequestGuard } from "../useRequestGuard";
import { ErrorPanel, LoadingPanel, MetricTile, PageHeader, SectionHeading } from "../Primitives";
import { TrendChart } from "../TrendChart";

const TRUST_STATE_ORDER: QueryState[] = ["ERROR", "UNAVAILABLE", "UNKNOWN_COVERAGE", "NO_DATA", "DEGRADED", "LATE"];

export function OverviewPage() {
  const consoleContext = useOutletContext<ConsoleContextValue>();
  const { filters, setFilters, releasePinned = false, setReleasePinned, handleFailure, session } = consoleContext;
  const [health, setHealth] = useState<ReleaseHealth | null>(null);
  const [quality, setQuality] = useState<DataQuality | null>(null);
  const [fingerprints, setFingerprints] = useState<Fingerprints | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [newRelease, setNewRelease] = useState(filters.newRelease);
  const [baselineRelease, setBaselineRelease] = useState(filters.baselineRelease);
  const controllerRef = useRef<AbortController | null>(null);
  const begin = useRequestGuard();

  useEffect(() => {
    setNewRelease(filters.newRelease);
    setBaselineRelease(filters.baselineRelease);
  }, [filters.newRelease, filters.baselineRelease]);

  const load = useCallback(async () => {
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    const current = begin();
    setHealth(null); setQuality(null); setFingerprints(null);
    setLoading(true);
    setError(null);
    // Discover real release versions only before the user explicitly pins a release;
    // a manually entered brand-new 0-event release must remain inspectable.
    if (!releasePinned) {
      const discovery = await Promise.allSettled([getReleases(filters, controller.signal)]);
      if (!current() || controller.signal.aborted) return;
      if (discovery[0].status === "rejected" && discovery[0].reason instanceof ApiFailure && discovery[0].reason.status === 401) {
        setError(handleFailure(discovery[0].reason, "总览证据查询失败"));
        setLoading(false);
        return;
      }
      if (discovery[0].status === "fulfilled") {
        const found = discovery[0].value.items.map((item) => item.releaseVersion);
        if (found.length > 0 && !found.includes(filters.newRelease)) {
          const next = found[0] ?? filters.newRelease;
          const baseline = found.includes(filters.baselineRelease) && filters.baselineRelease !== next
            ? filters.baselineRelease
            : (found.find((version) => version !== next) ?? `${next}-baseline`);
          setFilters((currentFilters) => (
            currentFilters.newRelease === next && currentFilters.baselineRelease === baseline
              ? currentFilters
              : { ...currentFilters, newRelease: next, baselineRelease: baseline }
          ));
          setNewRelease(next);
          setBaselineRelease(baseline);
          setLoading(false);
          return;
        }
      }
    }
    const results = await Promise.allSettled([
      getReleaseHealth(filters, controller.signal),
      getDataQuality(filters, controller.signal),
      getFingerprints(filters, controller.signal),
    ]);
    const [healthResult, qualityResult, fingerprintResult] = results;
    if (!current() || controller.signal.aborted) return;
    const failure = results.find((result) => result.status === "rejected");
    if (failure?.status === "rejected") {
      setError(handleFailure(failure.reason, "总览证据查询失败"));
      setLoading(false);
      return;
    }
    if (healthResult.status === "fulfilled") setHealth(healthResult.value);
    if (qualityResult.status === "fulfilled") setQuality(qualityResult.value);
    if (fingerprintResult.status === "fulfilled") setFingerprints(fingerprintResult.value);
    setLoading(false);
  }, [begin, filters, handleFailure, releasePinned, setFilters]);

  useEffect(() => {
    void load();
    return () => { controllerRef.current?.abort(); };
  }, [load]);

  function applyRelease(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const next = newRelease.trim();
    const baseline = baselineRelease.trim();
    if (next === "" || baseline === "" || next === baseline) return;
    setReleasePinned?.(true);
    setFilters((current) => ({ ...current, newRelease: next, baselineRelease: baseline }));
  }

  const appPath = `/apps/${encodeURIComponent(session.scope.appId)}`;
  if (loading && health === null) return <LoadingPanel label="正在计算可信发布结论…" />;
  if (error !== null && health === null) return <ErrorPanel message={error} onRetry={() => void load()} />;
  if (health === null) return null;

  const evidenceStates = [health.newRelease.state, health.baselineRelease.state, quality?.state ?? "UNAVAILABLE"];
  const riskState: QueryState =
    TRUST_STATE_ORDER.find((state) => evidenceStates.includes(state))
    ?? (evidenceStates.every((state) => state === "ZERO") ? "ZERO" : "PRESENT");
  const topIssues = fingerprints?.items.slice(0, 5) ?? [];
  return (
    <div className="console-page">
      <PageHeader
        eyebrow="总览 / 发布诊断"
        title="应用总览"
        description={`${health.newRelease.releaseVersion} 与 ${health.baselineRelease.releaseVersion} 的 occurrence-time 可信对比`}
        actions={
          <button className="console-button secondary" type="button" onClick={() => void load()} disabled={loading}>
            <RefreshCw size={15} /> 刷新
          </button>
        }
      />

      <form className="release-compare-bar" onSubmit={applyRelease}>
        <label>当前版本<input value={newRelease} onChange={(event) => setNewRelease(event.target.value)} /></label>
        <span>对比</span>
        <label>基线版本<input value={baselineRelease} onChange={(event) => setBaselineRelease(event.target.value)} /></label>
        <button
          className="console-button primary"
          type="submit"
          disabled={!newRelease.trim() || !baselineRelease.trim() || newRelease.trim() === baselineRelease.trim()}
        >
          应用对比
        </button>
        <small>范围：{formatDateTime(filters.fromMs)} — {formatDateTime(filters.toMs)}</small>
      </form>

      <section className={`trust-banner trust-${riskState.toLowerCase()}`}>
        <AlertTriangle size={19} aria-hidden="true" />
        <div>
          <strong>数据可信度：<StateBadge state={riskState} /></strong>
          <span>
            版本身份 {formatPercent(quality?.releaseIdentity.coverage ?? null)} · 安装身份 {formatPercent(quality?.installationIdentity.coverage ?? null)} · 会话率按标准身份与质量门槛计算
          </span>
        </div>
        <Link to={`${appPath}/quality`}>查看数据质量 <ArrowRight size={14} /></Link>
      </section>

      <section className="console-metric-row" aria-label="发布关键指标">
        <MetricTile label="Java Crash" metric={health.newRelease.metrics.javaCrashEvents} delta={health.comparison.javaCrashEventDelta} />
        <MetricTile label="Native Crash" metric={health.newRelease.metrics.nativeCrashEvents} delta={health.comparison.nativeCrashEventDelta} />
        <MetricTile label="历史 Tombstone" metric={health.newRelease.metrics.nativeTombstoneEvents} delta={health.comparison.nativeTombstoneEventDelta} />
        <MetricTile label="ANR" metric={health.newRelease.metrics.anrEvents} delta={health.comparison.anrEventDelta} />
        <MetricTile label="受影响安装" metric={health.newRelease.metrics.affectedInstallations} delta={health.comparison.affectedInstallationDelta} />
        <MetricTile label="活跃安装" metric={health.newRelease.metrics.activeInstallations} />
        <MetricTile label="安装影响率" metric={health.newRelease.metrics.affectedInstallationRatio} kind="ratio" delta={health.comparison.affectedInstallationRatioDelta} />
        <MetricTile label="SDK 丢弃率" metric={health.newRelease.metrics.sdkDropRate} kind="ratio" />
        <MetricTile label="Crash-free Sessions" metric={health.newRelease.metrics.crashFreeSessions} kind="ratio" />
        <MetricTile label="ANR-free Sessions" metric={health.newRelease.metrics.anrFreeSessions} kind="ratio" />
      </section>

      <div className="overview-grid">
        <section className="console-panel trend-panel">
          <SectionHeading title="Crash / ANR 发生趋势" meta={<span>观测事件数 · 缺失数据保留空白</span>} />
          <TrendChart
            timestamps={health.trend.map((point) => point.bucketStartMs)}
            series={[
              { label: `${filters.newRelease} Java Crash`, color: "#52d9ba", values: health.trend.map((point) => point.newJavaCrashEvents) },
              { label: `${filters.newRelease} Native Crash`, color: "#e57373", values: health.trend.map((point) => point.newNativeCrashEvents ?? null) },
              { label: `${filters.newRelease} ANR`, color: "#ffb84d", values: health.trend.map((point) => point.newAnrEvents) },
              { label: `${filters.baselineRelease} Java Crash`, color: "#63758a", values: health.trend.map((point) => point.baselineJavaCrashEvents) },
              { label: `${filters.baselineRelease} Native Crash`, color: "#a56b7a", values: health.trend.map((point) => point.baselineNativeCrashEvents ?? null) },
              { label: `${filters.baselineRelease} ANR`, color: "#c99a5b", values: health.trend.map((point) => point.baselineAnrEvents) },
            ]}
            summary={`当前版本 Java Crash ${health.newRelease.metrics.javaCrashEvents.value ?? "不可用"}，Native Crash ${health.newRelease.metrics.nativeCrashEvents.value ?? "不可用"}，ANR ${health.newRelease.metrics.anrEvents.value ?? "不可用"}；基线 Java Crash ${health.baselineRelease.metrics.javaCrashEvents.value ?? "不可用"}`}
          />
        </section>
        <aside className="console-panel release-proof">
          <SectionHeading title="结论依据" />
          <dl>
            <div><dt>当前版本状态</dt><dd><StateBadge state={health.newRelease.state} /></dd></div>
            <div><dt>基线版本状态</dt><dd><StateBadge state={health.baselineRelease.state} /></dd></div>
            <div><dt>发生时合格样本</dt><dd>{health.newRelease.eligibleSampleCount} / {health.newRelease.declaredSampleCount}</dd></div>
            <div><dt>Request</dt><dd title={health.requestId}>{shortId(health.requestId, 7)}</dd></div>
            <div><dt>Source</dt><dd>durable_inbox</dd></div>
          </dl>
          <p>会话率需要窗口内标准 session_start、完整发生时身份与 SDK-health 覆盖；旧客户端缺失时显示不可用。</p>
        </aside>
      </div>

      <section className="console-panel">
        <SectionHeading title="Top Issues" meta={<Link to={`${appPath}/issues`}>查看全部 <ArrowRight size={14} /></Link>} />
        {topIssues.length === 0 ? (
          <p className="table-empty">当前窗口没有合格的 Crash / ANR 指纹。</p>
        ) : (
          <div className="console-table-wrap">
            <table className="console-table">
              <thead><tr><th>问题类型</th><th>指纹</th><th>事件</th><th>影响安装</th><th>首次 / 最近</th><th><span className="sr-only">操作</span></th></tr></thead>
              <tbody>
                {topIssues.map((item) => (
                  <tr key={item.fingerprint}>
                    <td><strong>{item.eventFamily}</strong></td>
                    <td><code>{shortId(item.fingerprint, 9)}</code></td>
                    <td>{item.eventCount}</td>
                    <td>{item.affectedInstallationCount ?? "—"}</td>
                    <td>{formatDateTime(item.firstSeenMs)}<small>{formatDateTime(item.lastSeenMs)}</small></td>
                    <td><Link aria-label={`查看 ${item.eventFamily} 详情`} to={`${appPath}/issues/${encodeURIComponent(item.fingerprint)}`}><ArrowRight size={16} /></Link></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
