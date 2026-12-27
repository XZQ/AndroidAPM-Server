import { useState, type FormEvent } from "react";

import { formatDateTime, formatMetric, formatPercent } from "../format";
import { StateBadge } from "./StateBadge";
import type {
  QueryScope,
  ReleaseDecision,
  ReleaseDecisionValue,
  ReleaseHealth,
} from "../types";

interface DecisionPanelProps {
  scope: QueryScope;
  health: ReleaseHealth;
  decisions: ReleaseDecision[];
  submitting: boolean;
  error: string | null;
  onSubmit: (decision: ReleaseDecisionValue, reason: string) => Promise<boolean>;
}

const DECISION_LABELS: Record<ReleaseDecisionValue, string> = {
  continue: "继续灰度",
  pause: "暂停发布",
  rollback: "建议回滚",
};

export function DecisionPanel({
  scope,
  health,
  decisions,
  submitting,
  error,
  onSubmit,
}: DecisionPanelProps) {
  const [decision, setDecision] = useState<ReleaseDecisionValue>("pause");
  const [reason, setReason] = useState("");
  const [confirmed, setConfirmed] = useState(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = reason.trim();
    if (trimmed.length < 10) return;
    if (!await onSubmit(decision, trimmed)) return;
    setReason("");
    setConfirmed(false);
  }

  const release = health.newRelease;
  return (
    <section className="console-panel decision-panel" aria-labelledby="decision-heading">
      <div className="console-section-heading">
        <div>
          <p className="console-eyebrow">HUMAN GATE</p>
          <h2 id="decision-heading">人工发布决策</h2>
        </div>
        <span className="human-only">只记录，不自动操作发布系统</span>
      </div>
      <div className="decision-layout">
        <form className="decision-form" onSubmit={(event) => void submit(event)}>
          <div className="decision-options" role="radiogroup" aria-label="发布决策">
            {(Object.keys(DECISION_LABELS) as ReleaseDecisionValue[]).map((value) => (
              <label key={value} className="decision-option">
                <input
                  type="radio"
                  name="decision"
                  value={value}
                  checked={decision === value}
                  onChange={() => setDecision(value)}
                />
                <span>{DECISION_LABELS[value]}</span>
              </label>
            ))}
          </div>
          <label>
            判断理由（至少 10 字符）
            <textarea
              value={reason}
              minLength={10}
              maxLength={2000}
              required
              rows={4}
              onChange={(event) => setReason(event.target.value)}
              placeholder="记录样本、风险、业务窗口和下一步"
            />
          </label>
          <label className="confirm-row">
            <input
              type="checkbox"
              checked={confirmed}
              onChange={(event) => setConfirmed(event.target.checked)}
            />
            <span>
              确认记录 {scope.appId} / {scope.environment} / {release.releaseVersion}，并理解服务端不会自动执行该动作。
            </span>
          </label>
          {error !== null && <div className="inline-error" role="alert">{error}</div>}
          <button
            className={decision === "continue" ? "primary-button" : `primary-button action-${decision}`}
            type="submit"
            disabled={submitting || !confirmed || reason.trim().length < 10}
          >
            {submitting ? "正在提交审计记录…" : `记录“${DECISION_LABELS[decision]}”`}
          </button>
        </form>
        <div className="decision-evidence" aria-label="当前决策证据摘要">
          <h3>本次证据快照</h3>
          <dl>
            <div>
              <dt>发布状态</dt>
              <dd><StateBadge state={release.state} /></dd>
            </div>
            <div>
              <dt>Java Crash</dt>
              <dd>{formatMetric(release.metrics.javaCrashEvents)}</dd>
            </div>
            <div>
              <dt>Native Crash</dt>
              <dd>{formatMetric(release.metrics.nativeCrashEvents)}</dd>
            </div>
            <div>
              <dt>历史 Tombstone</dt>
              <dd>{formatMetric(release.metrics.nativeTombstoneEvents)}</dd>
            </div>
            <div>
              <dt>ANR</dt>
              <dd>{formatMetric(release.metrics.anrEvents)}</dd>
            </div>
            <div>
              <dt>受影响安装率</dt>
              <dd>{formatPercent(release.metrics.affectedInstallationRatio.value)}</dd>
            </div>
            <div>
              <dt>证据窗口</dt>
              <dd>{formatDateTime(health.window.fromMs)} → {formatDateTime(health.window.toMs)}</dd>
            </div>
          </dl>
        </div>
      </div>
      <div className="decision-history">
        <h3>最近记录</h3>
        {decisions.length === 0 ? (
          <p className="muted">还没有人工决策；这不等于默认继续发布。</p>
        ) : (
          <ol>
            {decisions.map((item) => (
              <li key={item.id}>
                <span className={`decision-mark mark-${item.decision}`}>
                  {DECISION_LABELS[item.decision]}
                </span>
                <div>
                  <strong>{item.reason}</strong>
                  <small>{formatDateTime(item.createdAt)} · {item.actor}</small>
                </div>
              </li>
            ))}
          </ol>
        )}
      </div>
    </section>
  );
}
