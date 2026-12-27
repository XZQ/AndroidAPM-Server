import { useCallback, useEffect, useMemo, useState, type Dispatch, type SetStateAction } from "react";
import { BrowserRouter, Navigate, Route, Routes, useParams } from "react-router-dom";

import { ApiFailure, logout, restoreSession } from "./api";
import { LoginPage } from "./components/LoginPage";
import { ConsoleLayout } from "./console/ConsoleLayout";
import { defaultFilters, type ConsoleContextValue } from "./console/context";
import { AlertsPage } from "./console/pages/AlertsPage";
import { PerformancePage } from "./console/pages/PerformancePage";
import { SettingsPage } from "./console/pages/SettingsPage";
import { TracesPage } from "./console/pages/TracesPage";
import { EventDetailPage } from "./console/pages/EventDetailPage";
import { ExplorePage } from "./console/pages/ExplorePage";
import { IssueDetailPage } from "./console/pages/IssueDetailPage";
import { IssuesPage } from "./console/pages/IssuesPage";
import { OverviewPage } from "./console/pages/OverviewPage";
import { QualityPage } from "./console/pages/QualityPage";
import { ReleasesPage } from "./console/pages/ReleasesPage";
import { shortId } from "./format";
import type { QueryFilters, WebSession } from "./types";

const THEME_KEY = "androidapm-console-theme";
const FILTERS_KEY_PREFIX = "androidapm-console-filters";

// Sanity bound for persisted filters only. The effective window policy is the server's
// APM_QUERY_MAX_WINDOW_DAYS (configurable up to 366); the API rejects anything wider.
const MAX_PERSISTED_WINDOW_MS = 366 * 86_400_000;

function filtersStorageKey(scope?: WebSession["scope"]): string {
  if (!scope) return FILTERS_KEY_PREFIX;
  return `${FILTERS_KEY_PREFIX}:${scope.tenantId}:${scope.appId}:${scope.environment}`;
}

/** Restores persisted filters for one fixed scope, ignoring malformed payloads. */
function restoreFilters(scope?: WebSession["scope"]): QueryFilters {
  const fallback = defaultFilters();
  try {
    const raw = localStorage.getItem(filtersStorageKey(scope));
    if (raw === null) return fallback;
    const parsed = JSON.parse(raw) as Partial<QueryFilters>;
    if (typeof parsed.newRelease !== "string" || typeof parsed.baselineRelease !== "string") {
      return fallback;
    }
    const newRelease = parsed.newRelease.trim();
    const baselineRelease = parsed.baselineRelease.trim();
    if (!newRelease || !baselineRelease || newRelease === baselineRelease) {
      return fallback;
    }
    const validWindow =
      typeof parsed.fromMs === "number" &&
      typeof parsed.toMs === "number" &&
      Number.isFinite(parsed.fromMs) &&
      Number.isFinite(parsed.toMs) &&
      parsed.fromMs > 0 &&
      parsed.toMs > parsed.fromMs &&
      parsed.toMs - parsed.fromMs <= MAX_PERSISTED_WINDOW_MS;
    // Anchor restored relative windows to now so returning hours/days later does not
    // silently query a frozen historical window while the topbar claims "最近 N 小时".
    const durationMs = validWindow
      ? (parsed.toMs as number) - (parsed.fromMs as number)
      : fallback.toMs - fallback.fromMs;
    const toMs = fallback.toMs;
    return {
      newRelease,
      baselineRelease,
      fromMs: toMs - durationMs,
      toMs,
    };
  } catch {
    return fallback;
  }
}

function restoreTheme(): boolean {
  try {
    return localStorage.getItem(THEME_KEY) !== "light";
  } catch {
    return true;
  }
}

export default function App() {
  const [session, setSession] = useState<WebSession | null>(null);
  const [sessionLoading, setSessionLoading] = useState(true);
  const [loginMessage, setLoginMessage] = useState<string | null>(null);
  const [dark, setDarkState] = useState(restoreTheme);
  const [filters, setFilters] = useState<QueryFilters>(() => restoreFilters());
  const [releasePinned, setReleasePinned] = useState(false);

  const scopeKey = session === null ? null : filtersStorageKey(session.scope);

  useEffect(() => {
    if (session === null) return;
    setFilters(restoreFilters(session.scope));
    setReleasePinned(false);
  }, [session]);

  useEffect(() => {
    if (scopeKey === null) return;
    try {
      const { newRelease, baselineRelease, fromMs, toMs } = filters;
      localStorage.setItem(scopeKey, JSON.stringify({ newRelease, baselineRelease, fromMs, toMs }));
    } catch {
      // Storage may be unavailable (private mode); persistence is best-effort.
    }
  }, [filters, scopeKey]);

  useEffect(() => {
    document.documentElement.dataset.theme = dark ? "dark" : "light";
  }, [dark]);

  const setDark: Dispatch<SetStateAction<boolean>> = useCallback((next) => {
    setDarkState((current) => {
      const value = typeof next === "function" ? next(current) : next;
      try {
        localStorage.setItem(THEME_KEY, value ? "dark" : "light");
      } catch {
        // Storage may be unavailable (private mode); theme still updates in memory.
      }
      return value;
    });
  }, []);

  useEffect(() => {
    let active = true;
    void restoreSession()
      .then((restored) => { if (active) setSession(restored); })
      .catch((caught: unknown) => {
        if (!active) return;
        if (caught instanceof ApiFailure && caught.status === 401) return;
        setLoginMessage("无法恢复短时会话，请检查网络或重新登录。");
      })
      .finally(() => { if (active) setSessionLoading(false); });
    return () => { active = false; };
  }, []);

  const expireSession = useCallback((message: string) => {
    setSession(null);
    setLoginMessage(message);
  }, []);

  const handleFailure = useCallback((caught: unknown, fallback: string): string => {
    if (caught instanceof ApiFailure) {
      if (caught.status === 401) expireSession("会话已过期或 Query Key 已撤销，请重新登录。");
      const request = caught.requestId === undefined ? "" : ` · request ${shortId(caught.requestId, 6)}`;
      return `${caught.message}${request}`;
    }
    return fallback;
  }, [expireSession]);

  const endSession = useCallback(async () => {
    try { await logout(); }
    catch (caught) {
      if (!(caught instanceof ApiFailure) || caught.status !== 401) {
        setLoginMessage("服务端退出请求未完成；本地视图已清除，请确认服务端会话状态。");
      }
    } finally {
      setSession(null);
    }
  }, []);

  const context = useMemo<ConsoleContextValue | null>(() => session === null ? null : ({
    session,
    filters,
    setFilters,
    releasePinned,
    setReleasePinned,
    dark,
    setDark,
    handleFailure,
    logout: endSession,
  }), [dark, endSession, filters, handleFailure, releasePinned, session, setDark]);

  if (sessionLoading) return <main className="boot-screen" data-theme={dark ? "dark" : "light"} role="status">正在恢复短时会话…</main>;
  if (context === null) {
    return <div data-theme={dark ? "dark" : "light"}><LoginPage initialMessage={loginMessage} onAuthenticated={(authenticated) => { setLoginMessage(null); setSession(authenticated); }} /></div>;
  }

  const home = `/apps/${encodeURIComponent(context.session.scope.appId)}/overview`;
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/" element={<Navigate to={home} replace />} />
        <Route path="/apps/:appId" element={<ScopedConsole value={context} />}>
          <Route path="overview" element={<OverviewPage />} />
          <Route path="issues" element={<IssuesPage />} />
          <Route path="issues/:fingerprint" element={<IssueDetailPage />} />
          <Route path="explore" element={<ExplorePage />} />
          <Route path="events/:eventId" element={<EventDetailPage />} />
          <Route path="performance" element={<PerformancePage />} />
          <Route path="traces" element={<TracesPage />} />
          <Route path="traces/:traceId" element={<TracesPage />} />
          <Route path="releases" element={<ReleasesPage />} />
          <Route path="quality" element={<QualityPage />} />
          <Route path="alerts" element={<AlertsPage />} />
          <Route path="settings" element={<SettingsPage />} />
          <Route index element={<Navigate to="overview" replace />} />
          <Route path="*" element={<Navigate to="overview" replace />} />
        </Route>
        <Route path="*" element={<Navigate to={home} replace />} />
      </Routes>
    </BrowserRouter>
  );
}

function ScopedConsole({ value }: { value: ConsoleContextValue }) {
  const { appId } = useParams();
  if (appId !== value.session.scope.appId) {
    return <Navigate to={`/apps/${encodeURIComponent(value.session.scope.appId)}/overview`} replace />;
  }
  return <ConsoleLayout value={value} />;
}
