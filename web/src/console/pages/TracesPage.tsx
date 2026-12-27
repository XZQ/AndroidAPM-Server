import { useCallback } from "react";
import { Link, useLocation, useOutletContext, useParams } from "react-router-dom";
import { ApiFailure } from "../../api";
import { StateBadge } from "../../components/StateBadge";
import { formatDateTime, formatNumber, shortId } from "../../format";
import { canInvestigate } from "../../permissions";
import { getTrace, getTraces } from "../../productApi";
import type { SpanObservation } from "../../productTypes";
import type { ConsoleContextValue } from "../context";
import { EmptyPanel, ErrorPanel, LoadingPanel, PageHeader, SectionHeading } from "../Primitives";
import { useProductRead } from "../useProductRead";

const formatDurationMs = (value: number | null) => value === null ? "—" : `${formatNumber(value, 3)} ms`;

const formatSpanRef = (value: string | null) => shortId(value, 6);

const COVERAGE_LABELS: Record<string, string> = {
  UNKNOWN_COMPLETENESS: "完整性未知",
  COMPLETE: "完整",
};
const RELATION_LABELS: Record<string, string> = {
  ROOT: "根节点",
  CHILD: "子节点",
  ORPHAN: "孤立节点",
  DUPLICATE: "重复节点",
  CYCLE: "循环引用",
  INVALID_PARENT: "父节点异常",
};
const TIMING_LABELS: Record<string, string> = {
  AVAILABLE: "起止可用",
  UNAVAILABLE: "起止缺失",
  INVALID_TIMING: "时钟异常",
  CLOCK_SKEW: "时钟偏移",
};

interface TraceNavState {
  traceContext?: {
    releaseVersion: string | null;
    occurrenceTimestampMs: number;
  };
}

const coverageLabel = (value: string) => COVERAGE_LABELS[value] ?? value;
const relationLabel = (value: string) => RELATION_LABELS[value] ?? value;
const timingLabel = (value: string) => TIMING_LABELS[value] ?? value;

export function TracesPage() {
  const { session } = useOutletContext<ConsoleContextValue>();
  const { traceId } = useParams();
  if (!canInvestigate(session.role)) return <EmptyPanel title="需要调查权限" message="Trace 包含 L1 事件信息，仅调查员和管理员可读。" />;
  return traceId ? <TraceDetailView id={traceId} /> : <TraceListView />;
}

function TraceListView() {
  const { filters, session } = useOutletContext<ConsoleContextValue>();
  const read = useCallback((signal?: AbortSignal) => getTraces(filters, signal), [filters]);
  const { data, error, reload } = useProductRead(read);
  if (error) return <ErrorPanel message={error} onRetry={() => void reload()} />;
  if (!data) return <LoadingPanel label="正在读取手动 Trace…" />;
  const appPath = `/apps/${encodeURIComponent(session.scope.appId)}`;
  return <div className="console-page"><PageHeader title="Trace" description={`当前版本 ${filters.newRelease} 的手动 Span；根节点存在不证明链路完整。`} actions={<button onClick={() => void reload()}>刷新</button>} />
    <section className="console-panel"><StateBadge state={data.state} /><p>Trace {data.traceCount} · Span {data.sampleCount} · 无效 {data.invalidSpanCount} · 原文过期 {data.expiredSpanCount} · 时长样本 {data.durationSampleCount}</p><p>Span 平均时长 {formatDurationMs(data.meanSpanDurationMs)} · P95 {formatDurationMs(data.p95SpanDurationMs)}</p>{data.truncated && <p>仅展示最近 50 条 Trace，请缩小时间窗口。</p>}</section>
    {data.items.length === 0 ? <EmptyPanel title="没有可展示的 Trace" message="缺失、原文过期或旧 Span 不会被补成完整时间线。" /> : <section className="console-panel product-table"><table><thead><tr><th>Trace</th><th>状态 / 覆盖</th><th>Span / 错误</th><th>观测跨度</th><th>孤立 / 关系异常 / 迟到</th></tr></thead><tbody>{data.items.map((item) => <tr key={item.traceId}><th><Link to={`${appPath}/traces/${encodeURIComponent(item.traceId)}`}>{item.traceId}</Link><small>{formatDateTime(item.lastSeenMs)}</small></th><td><StateBadge state={item.state} /><small>{coverageLabel(item.coverageState)}</small></td><td>{item.spanCount} / {item.errorSpanCount}</td><td>{formatDurationMs(item.durationMs)}</td><td>{item.orphanCount} / {item.invalidRelationCount} / {item.lateCount}</td></tr>)}</tbody></table></section>}
  </div>;
}

function TraceDetailView({ id }: { id: string }) {
  const { filters, session } = useOutletContext<ConsoleContextValue>();
  const location = useLocation();
  const navContext = (location.state as TraceNavState | null)?.traceContext;
  const read = useCallback(async (signal?: AbortSignal) => {
    if (navContext) {
      const marginMs = 60 * 60 * 1_000;
      const fromMs = Math.min(filters.fromMs, navContext.occurrenceTimestampMs - marginMs);
      const toMs = Math.max(filters.toMs, navContext.occurrenceTimestampMs + marginMs);
      return getTrace(id, { fromMs, toMs, releaseVersion: navContext.releaseVersion }, signal);
    }
    try {
      return await getTrace(id, { fromMs: filters.fromMs, toMs: filters.toMs, releaseVersion: filters.newRelease }, signal);
    } catch (caught) {
      // A deep link pasted from another release should fall back to all releases in the window.
      if (caught instanceof ApiFailure && caught.status === 404) {
        return getTrace(id, { fromMs: filters.fromMs, toMs: filters.toMs, releaseVersion: null }, signal);
      }
      throw caught;
    }
  }, [id, filters.fromMs, filters.toMs, filters.newRelease, navContext]);
  const { data, error, reload } = useProductRead(read);
  if (error) return <ErrorPanel message={error} onRetry={() => void reload()} />;
  if (!data) return <LoadingPanel label="正在读取 Span 关系和真实起止…" />;
  const appPath = `/apps/${encodeURIComponent(session.scope.appId)}`;
  let start = Infinity;
  let end = -Infinity;
  const spansById = new Map<string, SpanObservation[]>();
  for (const span of data.spans) {
    const group = spansById.get(span.spanId);
    if (group) group.push(span);
    else spansById.set(span.spanId, [span]);
    if (span.timingState === "AVAILABLE" && span.startMs !== null && span.endMs !== null) {
      if (span.startMs < start) start = span.startMs;
      if (span.endMs > end) end = span.endMs;
    }
  }
  if (!Number.isFinite(start)) { start = 0; end = 0; }
  const width = Math.max(1, end - start);
  return <div className="console-page"><PageHeader title="Trace 详情" description={id} backTo={`${appPath}/traces`} /><section className="console-panel"><StateBadge state={data.summary.state} /><p>{coverageLabel(data.summary.coverageState)} · Span {data.summary.spanCount} · 可用起止 {data.summary.timingAvailableCount} · 孤立 {data.summary.orphanCount} · 关系异常 {data.summary.invalidRelationCount}</p><p>观测跨度 {formatDurationMs(data.summary.durationMs)}。缺少真实起止的 Span 不绘制时间条。</p></section>
    <section className="console-panel product-table"><table><thead><tr><th>Span / 父节点</th><th>关系 / 状态</th><th>真实时间线</th><th>起止时间</th><th>单调时长</th><th>证据</th></tr></thead><tbody>{data.spans.map((span) => <tr key={span.eventId}><th style={{ paddingLeft: `${12 + depth(span, spansById) * 16}px` }}>{span.name}<small>{span.spanId} / {span.parentSpanId ?? "ROOT"}</small></th><td>{relationLabel(span.relationState)}<small>{span.status} · {timingLabel(span.timingState)}{span.late ? " · 迟到" : ""}</small></td><td>{span.timingState === "AVAILABLE" && span.startMs !== null && span.endMs !== null ? <div className="span-track" aria-label={`${span.name} 起始 ${span.startMs - start} ms，结束 ${span.endMs - start} ms`}><span style={{ marginLeft: `${(span.startMs - start) / width * 100}%`, width: `${(span.endMs - span.startMs) / width * 100}%` }} /></div> : "不可用"}</td><td>{span.startMs === null ? "—" : formatDateTime(span.startMs)}<small>{span.endMs === null ? "—" : formatDateTime(span.endMs)}</small></td><td>{formatDurationMs(span.durationMs)}</td><td><Link to={`${appPath}/events/${encodeURIComponent(span.eventId)}`}>事件详情</Link><small>自定义属性 {span.customAttributeCount} 项，原文需审计读取</small></td></tr>)}</tbody></table></section>
    <section className="console-panel product-table"><SectionHeading title="携带同一 Trace 的关联事件" meta={<span>{data.associatedEvents.length} 条</span>} /><p>仅列出事件自身声明了相同 traceId 的事件；未声明 traceId 的事件不会被推断关联。</p>{data.associatedEvents.length === 0 ? <p>当前窗口内没有声明该 Trace 的事件。</p> : <table><thead><tr><th>事件</th><th>Span</th><th>发生时间</th><th>版本</th></tr></thead><tbody>{data.associatedEvents.map((event) => <tr key={event.eventId}><th><Link to={`${appPath}/events/${encodeURIComponent(event.eventId)}`}>{event.module}/{event.name}</Link></th><td>{formatSpanRef(event.spanId)}</td><td>{formatDateTime(event.occurrenceTimestampMs)}</td><td>{event.appVersion ?? "—"}</td></tr>)}</tbody></table>}{data.associatedEventsTruncated && <p>仅展示最近 200 条关联事件，请缩小时间窗口。</p>}</section>
  </div>;
}

function depth(span: SpanObservation, spansById: Map<string, SpanObservation[]>): number {
  // Invalid, duplicated and cyclic relationships are displayed without inventing a tree.
  if (span.relationState !== "CHILD") return 0;
  let current = span;
  const seen = new Set([span.spanId]);
  let level = 0;
  while (current.parentSpanId && level < 8) {
    const parents = spansById.get(current.parentSpanId);
    const parent = parents?.[0];
    if (!parents || parents.length !== 1 || parent === undefined || seen.has(parent.spanId)) break;
    current = parent; seen.add(current.spanId); level++;
  }
  return level;
}
