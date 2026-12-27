import { canInvestigate } from "../permissions";
import { useEffect, useState } from "react";
import {
  Activity,
  AlertTriangle,
  BarChart3,
  BellRing,
  Bug,
  DatabaseZap,
  Gauge,
  GitBranch,
  LogOut,
  Menu,
  Moon,
  Search,
  Settings,
  ShieldCheck,
  Sun,
  X,
} from "lucide-react";
import { NavLink, Outlet, useLocation } from "react-router-dom";

import { formatDateTime } from "../format";
import type { ConsoleContextValue } from "./context";

export function ConsoleLayout({ value }: { value: ConsoleContextValue }) {
  const [menuOpen, setMenuOpen] = useState(false);
  const { session, filters, setFilters, dark, setDark } = value;
  const location = useLocation();
  // Key the outlet on route and session (not filters) so changing the time window does not
  // tear down local UI controls (selected metric, search input, active distribution tab);
  // each windowed page aborts and clears its own fetched evidence on filter changes.
  const routeKey = JSON.stringify([location.pathname, location.search, session]);
  const appPath = `/apps/${encodeURIComponent(session.scope.appId)}`;
  const nav = [
    { to: `${appPath}/overview`, label: "总览", icon: BarChart3 },
    { to: `${appPath}/issues`, label: "Issues", icon: Bug },
    { to: `${appPath}/explore`, label: "事件探索", icon: Search, investigator: true },
    { to: `${appPath}/performance`, label: "性能分析", icon: Gauge },
    { to: `${appPath}/traces`, label: "Trace", icon: GitBranch, investigator: true },
    { to: `${appPath}/releases`, label: "版本发布", icon: Activity },
    { to: `${appPath}/quality`, label: "数据质量", icon: ShieldCheck },
    { to: `${appPath}/alerts`, label: "告警", icon: BellRing },
    { to: `${appPath}/settings`, label: "设置", icon: Settings },
  ];

  function setRange(hours: number) {
    const toMs = Date.now();
    setFilters((current) => ({ ...current, fromMs: toMs - hours * 60 * 60 * 1_000, toMs }));
  }

  useEffect(() => {
    if (!menuOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setMenuOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [menuOpen]);

  const rangeHours = Math.round((filters.toMs - filters.fromMs) / 3_600_000);
  // The backend reports its runtime environment; only an explicit "local" label
  // justifies the synthetic-preview warning. An invalid label must stay unknown
  // rather than be claimed as a real deployment.
  const runtimeEnvironment = session.environment.trim();
  const isLocalPreview = runtimeEnvironment.toLowerCase() === "local";
  const hasKnownDeployment = /^[A-Za-z0-9._-]{1,32}$/.test(runtimeEnvironment);
  return (
    <div className="console-shell" data-theme={dark ? "dark" : "light"}>
      {menuOpen ? <button type="button" className="mobile-backdrop" aria-label="关闭导航遮罩" onClick={() => setMenuOpen(false)} /> : null}
      <aside className={`console-sidebar ${menuOpen ? "open" : ""}`}>
        <div className="console-brand">
          <div className="brand-mark small" aria-hidden="true"><span /><span /><span /></div>
          <div><strong>AndroidAPM</strong><span>Cloud Console</span></div>
          <button className="mobile-close" type="button" onClick={() => setMenuOpen(false)} aria-label="关闭导航"><X size={18} /></button>
        </div>
        <nav aria-label="主导航">
          {nav.filter((item) => item.investigator !== true || canInvestigate(session.role)).map((item) => {
            const Icon = item.icon;
            return (
              <NavLink key={item.to} to={item.to} onClick={() => setMenuOpen(false)}>
                <Icon size={17} aria-hidden="true" />
                <span>{item.label}</span>
              </NavLink>
            );
          })}
        </nav>
        <div className="console-sidebar-status">
          <DatabaseZap size={16} aria-hidden="true" />
          <div><strong>durable inbox</strong><span>scope 由服务端强制</span></div>
        </div>
      </aside>

      <div className="console-workspace">
        <header className="console-topbar">
          <button className="mobile-menu" type="button" onClick={() => setMenuOpen(true)} aria-label="打开导航" aria-expanded={menuOpen}><Menu size={19} /></button>
          <div className="scope-selector" title="应用范围由 Query 凭据固定">
            <span className="scope-signal" />
            <span><strong>{session.scope.appId}</strong><small>{session.scope.environment}</small></span>
          </div>
          <div className="console-top-actions">
            <label className="range-select">
              <span className="sr-only">查询时间范围</span>
              <select value={rangeHours} onChange={(event) => setRange(Number(event.target.value))}>
                {[1, 6, 24, 168].includes(rangeHours) ? null : <option value={rangeHours}>自定义时间窗</option>}
                <option value={1}>最近 1 小时</option>
                <option value={6}>最近 6 小时</option>
                <option value={24}>最近 24 小时</option>
                <option value={168}>最近 7 天</option>
              </select>
            </label>
            <span className="session-chip" title={`会话到期：${formatDateTime(session.expiresAtMs)}`}>
              {session.role === "admin" ? "管理员" : canInvestigate(session.role) ? "调查员" : "查看者"}
            </span>
            <button className="console-icon-button" type="button" onClick={() => setDark((current) => !current)} aria-label="切换明暗主题">
              {dark ? <Sun size={17} /> : <Moon size={17} />}
            </button>
            <button className="console-icon-button" type="button" onClick={() => void value.logout()} aria-label="退出短时会话"><LogOut size={17} /></button>
          </div>
        </header>
        <main className="console-content">
          <Outlet key={routeKey} context={value} />
        </main>
        <footer className="console-footer">
          <span><ShieldCheck size={13} /> fixed tenant/app/environment</span>
          {isLocalPreview ? (
            <span><AlertTriangle size={13} /> synthetic preview 不能代表生产部署</span>
          ) : hasKnownDeployment ? (
            <span><DatabaseZap size={13} /> 已连接 {runtimeEnvironment} 服务 · 证据边界见各页状态</span>
          ) : (
            <span><AlertTriangle size={13} /> 部署环境未知 · 不能据此判定生产部署</span>
          )}
        </footer>
      </div>
    </div>
  );
}
