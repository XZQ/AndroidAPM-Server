import { useState } from "react";
import { useOutletContext } from "react-router-dom";
import { formatDateTime } from "../../format";
import { acknowledgeAlert, evaluateAlerts, getAlerts, saveAlert, silenceAlert } from "../../productApi";
import type { AlertInput, AlertRule } from "../../productTypes";
import type { ConsoleContextValue } from "../context";
import { ErrorPanel, LoadingPanel, PageHeader } from "../Primitives";
import { useProductRead } from "../useProductRead";

interface AlertFormDraft {
  name: string;
  metric: string;
  comparison: AlertInput["comparison"];
  threshold: string;
  minSamples: string;
  windowSeconds: string;
  releaseVersion: string;
  channel: string;
  enabled: boolean;
}

const RULE_STATE_LABELS: Record<string, string> = {
  FIRING: "触发中",
  OK: "正常",
  UNKNOWN: "未知",
  DISABLED: "已停用",
};
const TRANSITION_LABELS: Record<string, string> = {
  FIRING: "触发",
  RESOLVED: "恢复",
};
const DELIVERY_STATUS_LABELS: Record<string, string> = {
  PENDING: "待发送",
  SENDING: "发送中",
  SENT: "已送达",
  SUPPRESSED: "已静默",
  FAILED: "失败",
};

const emptyDraft: AlertFormDraft = {
  name: "",
  metric: "crash.count",
  comparison: "gt",
  threshold: "0",
  minSamples: "1",
  windowSeconds: "900",
  releaseVersion: "",
  channel: "",
  enabled: true,
};
const draftFromRule = (rule: AlertRule): AlertFormDraft => ({
  name: rule.name,
  metric: rule.metric,
  comparison: rule.comparison,
  threshold: String(rule.threshold),
  minSamples: String(rule.minSamples),
  windowSeconds: String(rule.windowSeconds),
  releaseVersion: rule.releaseVersion ?? "",
  channel: rule.channel ?? "",
  enabled: rule.enabled,
});
const definition = (rule: AlertRule): AlertInput => ({ name: rule.name, metric: rule.metric, comparison: rule.comparison, threshold: rule.threshold, minSamples: rule.minSamples, windowSeconds: rule.windowSeconds, releaseVersion: rule.releaseVersion, channel: rule.channel, enabled: rule.enabled });

export function AlertsPage() {
  const { session } = useOutletContext<ConsoleContextValue>();
  const admin = session.role === "admin";
  const { data, error, actionError, busy, reload, run } = useProductRead(getAlerts);
  const [draft, setDraft] = useState<AlertFormDraft>(emptyDraft);
  const [editing, setEditing] = useState<number | undefined>();
  if (error) return <ErrorPanel message={error} onRetry={() => void reload()} />;
  if (!data) return <LoadingPanel label="正在读取告警规则与实例…" />;
  const editingActive = data.rules.find((rule) => rule.id === editing)?.activeInstanceId != null;
  const selectedUnit = data.metrics.find((item) => item.id === draft.metric)?.unit ?? "events";
  const thresholdMin = selectedUnit === "ratio_delta" || selectedUnit === "http_status" ? -1 : 0;
  const thresholdMax = selectedUnit === "ratio_delta" ? 1 : undefined;
  const parsedThreshold = draft.threshold.trim() === "" ? Number.NaN : Number(draft.threshold);
  const parsedMinSamples = draft.minSamples.trim() === "" ? Number.NaN : Number(draft.minSamples);
  const parsedWindowSeconds = draft.windowSeconds.trim() === "" ? Number.NaN : Number(draft.windowSeconds);
  const staleChannel = draft.channel !== "" && !data.channels.includes(draft.channel);
  return <div className="console-page">
    <PageHeader title="告警" description="独立持久化评估与通知；空遥测和低样本不会自动恢复已有实例。" actions={<><button onClick={() => void reload()} disabled={busy}>刷新</button>{admin && <button disabled={busy} onClick={() => void run(evaluateAlerts)}>立即评估</button>}</>} />
    {actionError && <ErrorPanel message={actionError} />}
    {!admin && <p>当前角色只读；规则、确认与静默需要管理员权限。</p>}
    {admin && <section className="console-panel"><h2>{editing === undefined ? "创建规则" : `编辑规则 #${editing}`}</h2>
      {editingActive && <p>活动实例未恢复前只能启用或停用规则。</p>}
      <form className="product-form" onSubmit={(event) => {
        event.preventDefault();
        const trimmedName = draft.name.trim();
        if (
          !trimmedName
          || !Number.isFinite(parsedThreshold)
          || !Number.isInteger(parsedMinSamples)
          || !Number.isInteger(parsedWindowSeconds)
        ) return;
        const normalized: AlertInput = {
          name: trimmedName,
          metric: draft.metric,
          comparison: draft.comparison,
          threshold: parsedThreshold,
          minSamples: parsedMinSamples,
          windowSeconds: parsedWindowSeconds,
          releaseVersion: draft.releaseVersion.trim() || null,
          channel: draft.channel || null,
          enabled: draft.enabled,
        };
        void run(() => saveAlert(normalized, editing), () => { setDraft(emptyDraft); setEditing(undefined); });
      }}>
        <fieldset disabled={busy || editingActive}>
          <label>规则名称<input required maxLength={128} value={draft.name} onChange={(event) => setDraft({ ...draft, name: event.target.value })} /></label>
          <label>指标<select value={draft.metric} onChange={(event) => setDraft({ ...draft, metric: event.target.value })}>{data.metrics.map((item) => <option key={item.id} value={item.id}>{item.label} · {item.unit}</option>)}</select></label>
          <label>比较<select value={draft.comparison} onChange={(event) => setDraft({ ...draft, comparison: event.target.value as AlertInput["comparison"] })}><option value="gt">大于</option><option value="lt">小于</option></select></label>
          <label>阈值<input type="number" required min={thresholdMin} max={thresholdMax} step="any" value={draft.threshold} onChange={(event) => setDraft({ ...draft, threshold: event.target.value })} /></label>
          <label>最少样本<input type="number" required min={1} max={100000} value={draft.minSamples} onChange={(event) => setDraft({ ...draft, minSamples: event.target.value })} /></label>
          <label>窗口秒数<input type="number" required min={60} max={86400} value={draft.windowSeconds} onChange={(event) => setDraft({ ...draft, windowSeconds: event.target.value })} /></label>
          <label>限定版本（留空为全部）<input maxLength={256} value={draft.releaseVersion} onChange={(event) => setDraft({ ...draft, releaseVersion: event.target.value })} /></label>
          <label>通知渠道<select value={draft.channel} onChange={(event) => setDraft({ ...draft, channel: event.target.value })}><option value="">仅控制台</option>{staleChannel && <option value={draft.channel}>{draft.channel}（已移除/未配置）</option>}{data.channels.map((channel) => <option key={channel} value={channel}>{channel}</option>)}</select></label>
        </fieldset>
        <label className="product-checkbox"><input type="checkbox" checked={draft.enabled} onChange={(event) => setDraft({ ...draft, enabled: event.target.checked })} disabled={busy} /><span>启用规则</span></label>
        <button disabled={busy}>保存规则</button>{editing !== undefined && <button type="button" onClick={() => { setEditing(undefined); setDraft(emptyDraft); }}>取消编辑</button>}
      </form>
    </section>}
    <section className="console-panel"><h2>规则</h2>{data.rules.length === 0 && <p>当前范围没有规则。</p>}<div className="product-table"><table><thead><tr><th>名称 / 指标</th><th>状态</th><th>观测值 / 样本</th><th>静默截止</th><th>操作</th></tr></thead><tbody>{data.rules.map((rule) => { const stateKey = rule.enabled ? rule.state : "DISABLED"; return <tr key={rule.id}><th>{rule.name}<small>{rule.metric} {rule.comparison} {rule.threshold}</small></th><td title={stateKey}>{RULE_STATE_LABELS[stateKey] ?? stateKey}</td><td>{rule.lastValue ?? "—"} / {rule.lastSampleCount}</td><td>{rule.silenceUntil === null ? "—" : formatDateTime(rule.silenceUntil)}</td><td>{admin && <div className="product-actions"><button disabled={busy} onClick={() => { setEditing(rule.id); setDraft(draftFromRule(rule)); }}>编辑</button><button disabled={busy} onClick={() => void run(() => saveAlert({ ...definition(rule), enabled: !rule.enabled }, rule.id), () => { if (editing === rule.id) setDraft((current) => ({ ...current, enabled: !rule.enabled })); })}>{rule.enabled ? "停用" : "启用"}</button><button disabled={busy} onClick={() => void run(() => silenceAlert(rule.id, 60))}>静默 1 小时</button><button disabled={busy || rule.silenceUntil === null} onClick={() => void run(() => silenceAlert(rule.id, 0))}>解除静默</button></div>}</td></tr>; })}</tbody></table></div></section>
    <section className="console-panel"><h2>最近实例（最多 {data.historyLimit} 条）</h2>{data.instances.length === 0 && <p>暂无告警实例。</p>}<div className="product-table"><table><thead><tr><th>实例 / 规则</th><th>触发</th><th>恢复</th><th>确认</th></tr></thead><tbody>{data.instances.map((item) => <tr key={item.id}><td>#{item.id} / #{item.ruleId}</td><td>{formatDateTime(item.triggeredAt)} · {item.triggerValue}</td><td>{item.resolvedAt === null ? "未恢复" : formatDateTime(item.resolvedAt)}</td><td>{item.acknowledgedAt !== null ? formatDateTime(item.acknowledgedAt) : (admin ? <button disabled={busy} onClick={() => void run(() => acknowledgeAlert(item.id))}>确认实例 #{item.id}</button> : "未确认")}</td></tr>)}</tbody></table></div></section>
    <section className="console-panel"><h2>通知送达</h2>{data.deliveries.length === 0 && <p>暂无通知送达记录。</p>}<div className="product-table"><table><thead><tr><th>实例</th><th>转换</th><th>渠道</th><th>状态</th><th>尝试</th><th>错误</th></tr></thead><tbody>{data.deliveries.map((item) => <tr key={item.id}><td>#{item.instanceId}</td><td title={item.transition}>{TRANSITION_LABELS[item.transition] ?? item.transition}</td><td>{item.channel}</td><td title={item.status}>{DELIVERY_STATUS_LABELS[item.status] ?? item.status}</td><td>{item.attemptCount}</td><td>{item.lastError ?? "—"}</td></tr>)}</tbody></table></div></section>
  </div>;
}
