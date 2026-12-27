import { useCallback, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { StudioMark } from "./StudioMark";
import { ArrowUpRight } from "lucide-react";
import { version as studioVersion } from "../package.json";
import { ApiError, api, mutation, observeUnauthenticated, setCsrf } from "../../web/src/api";
import { RenderBoundary } from "../../../packages/markdown-runtime/src/RenderBoundary";
import { clearPrototypeCache } from "./prototypeCache";
import { preparePrototypeStartup } from "./prototypeStartup";
import { parseStudioRoute, useStudioNavigation } from "./studioNavigation";
import { DirectorySession } from "./DirectorySession";
import "./entry.css";

// Scope registration to the hosted build. Browser policy or a deployment
// without service workers must never block startup.
if (document.querySelector('meta[name="vks-hosted-studio"]') && "serviceWorker" in navigator) {
  const workers = navigator.serviceWorker;
  const firstVisit = !workers.controller;
  void workers.register("/studio-cache.js", { updateViaCache: "none" }).then(async () => {
    if (!firstVisit) return;
    const registration = await workers.ready;
    // Assets that started before the worker took control may already be in
    // the HTTP cache. Only send static paths, never page or API URLs.
    window.setTimeout(() => {
      const paths = performance.getEntriesByType("resource").flatMap(({ name }) => {
        const url = new URL(name, location.href);
        return url.origin === location.origin && !url.search && url.pathname.startsWith("/assets/")
          ? [url.pathname] : [];
      });
      registration.active?.postMessage({ type: "warm-static", paths });
    }, 1000);
  }).catch(() => {});
}

const loadWorkspace = () => import("./Workspace");

{
  const { route, invalid } = parseStudioRoute(location.hash);
  if (!invalid && route.project && (!route.view || route.view === "prototype")) {
    // The static workspace can travel while the Mac checks the session.
    // Only the authenticated app below mounts it and requests project data.
    void loadWorkspace().catch(() => {});
  }
}

function App() {
  const navigation = useStudioNavigation();
  const { route, hash, external, invalid, navigate, retry } = navigation;
  const [accountId, setAccountId] = useState("");
  const [workspace, setWorkspace] = useState<typeof import("./Workspace")>();
  const [workspaceFailed, setWorkspaceFailed] = useState(false);
  useEffect(() => {
    if (!accountId) return;
    let current = true;
    void loadWorkspace().then((module) => {
      if (current) setWorkspace(module);
    }).catch(() => {
      if (current) setWorkspaceFailed(true);
    });
    return () => { current = false; };
  }, [accountId]);
  const [sessionGeneration, setSessionGeneration] = useState(0);
  const [checking, setChecking] = useState(true);
  const [signingIn, setSigningIn] = useState(false);
  const [loginError, setLoginError] = useState("");
  const [username, setUsername] = useState("owner");
  const [password, setPassword] = useState("");
  const activeSession = useRef({ accountId: "", csrf: "" });
  const prototypeStartup = useRef<ReturnType<typeof preparePrototypeStartup>>(undefined);
  const startupAbort = useRef<AbortController | null>(null);
  const authRequest = useRef<AbortController | null>(null);
  const checkedHash = useRef("");
  const exactSavedTarget = !!route.release && (
    route.view === "documents" && !!route.doc ||
    route.view === "business-graph" && !!route.graph ||
    route.view === "business-graphs" ||
    (!route.view || route.view === "prototype") &&
      !!(route.binding || route.package || route.page_ref)
  );
  const checkDestination = !!accountId && !invalid && external &&
    exactSavedTarget && checkedHash.current !== hash;

  const updateSession = useCallback((actorId: string, value?: string) => {
    const csrf = actorId && value ? value : "";
    const firstLoad = !!actorId && !activeSession.current.accountId;
    startupAbort.current?.abort();
    prototypeStartup.current = undefined;
    if (activeSession.current.accountId !== actorId || activeSession.current.csrf !== csrf) {
      retry();
      setSessionGeneration((generation) => generation + 1);
    }
    activeSession.current = { accountId: actorId, csrf };
    setCsrf(csrf);
    if (firstLoad) {
      const { route, invalid } = parseStudioRoute(location.hash);
      if (!invalid) {
        const controller = new AbortController();
        startupAbort.current = controller;
        prototypeStartup.current = preparePrototypeStartup(route, controller.signal);
      }
    }
    setAccountId(actorId);
  }, [retry]);

  const checkSession = useCallback(async (afterUnauthorized = false) => {
    if (authRequest.current) return;
    const controller = new AbortController();
    authRequest.current = controller;
    const requestedHash = location.hash;
    setChecking(true);
    try {
      const session = await api<{ authenticated: boolean; actor_id?: string; csrf_token?: string }>(
        "/auth/session", { cache: "no-store", signal: controller.signal },
      );
      if (controller.signal.aborted) return;
      const actorId = (session.authenticated && session.actor_id) || "";
      checkedHash.current = requestedHash === location.hash ? requestedHash : "";
      updateSession(actorId, session.csrf_token);
      if (!actorId && afterUnauthorized) setLoginError("会话已失效，请重新登录。");
    } catch (error) {
      if (!controller.signal.aborted) {
        updateSession("");
        if (error instanceof ApiError && error.code.startsWith("VKS_MAC_")) {
          setLoginError(error.message);
        }
      }
    } finally {
      if (authRequest.current === controller) {
        authRequest.current = null;
        setChecking(false);
      }
    }
  }, [updateSession]);

  useEffect(() => {
    const unsubscribe = observeUnauthenticated(() => {
      if (activeSession.current.accountId) void checkSession(true);
    });
    void checkSession();
    // Give the session request the first connection before scheduling graph
    // chunks. No project data is requested until authorization succeeds.
    const target = parseStudioRoute(location.hash);
    if (!target.invalid && target.route.project &&
        (target.route.view === "dashboard" || target.route.view === "knowledge-workbench")) {
      void loadWorkspace().catch(() => {});
    }
    if (!target.invalid && target.route.project &&
        (target.route.view === "business-graph" || target.route.view === "business-graphs")) {
      void loadWorkspace().catch(() => {});
      void import("./BusinessGraphView").catch(() => {});
    }
    return () => {
      unsubscribe();
      authRequest.current?.abort();
      authRequest.current = null;
    };
  }, [checkSession]);
  useEffect(() => {
    if (checkDestination && !checking) void checkSession(true);
    if (!external && checkedHash.current !== hash) checkedHash.current = "";
  }, [checkDestination, checking, external, hash, checkSession]);

  async function login(event: React.FormEvent) {
    event.preventDefault();
    if (authRequest.current) return;
    const controller = new AbortController();
    authRequest.current = controller;
    setSigningIn(true);
    setLoginError("");
    try {
      const session = await api<{ csrf_token: string; actor_id: string }>(
        "/auth/login",
        { ...mutation("POST", { username, password }), signal: controller.signal },
      );
      if (controller.signal.aborted) return;
      checkedHash.current = location.hash;
      updateSession(session.actor_id, session.csrf_token);
      setPassword("");
    } catch (error) {
      if (!controller.signal.aborted) setLoginError(error instanceof Error ? error.message : String(error));
    } finally {
      if (authRequest.current === controller) {
        authRequest.current = null;
        setSigningIn(false);
      }
    }
  }

  async function logout() {
    if (authRequest.current) return;
    const controller = new AbortController();
    authRequest.current = controller;
    setChecking(true);
    try {
      await api("/auth/session", { ...mutation("DELETE", {}), signal: controller.signal });
    } catch {
      // Always clear the local workspace after logout is requested.
    } finally {
      if (authRequest.current === controller) {
        void clearPrototypeCache(accountId);
        updateSession("");
        setLoginError("");
        authRequest.current = null;
        setChecking(false);
      }
    }
  }

  if (invalid)
    return (
      <main className="login">
        <section className="navigation-invalid" role="alert">
          <h1>无法打开此链接</h1>
          <p>链接参数不完整或格式无效。</p>
          <button
            className="primary"
            onClick={() => {
              history.replaceState({}, "", location.pathname);
              navigate({ view: "projects" }, true);
            }}
          >
            打开项目目录
          </button>
        </section>
      </main>
    );
  if (checkDestination) return <div className="splash">正在确认登录状态…</div>;
  if (accountId)
    return (
      <RenderBoundary fallback={
        <main className="login">
          <section className="navigation-invalid" role="alert">
            <h1>无法载入工作台</h1>
            <button className="primary" onClick={() => location.reload()}>重新加载</button>
          </section>
        </main>
      }>
        {workspace ? (
          <DirectorySession key={sessionGeneration} account={accountId}>
            <workspace.default
              accountId={accountId}
              navigation={navigation}
              checkingSession={checking}
              onLogout={logout}
              initialPrototype={prototypeStartup.current}
            />
          </DirectorySession>
        ) : workspaceFailed
          ? <button type="button" onClick={() => location.reload()}>工作台未能载入，重新加载</button>
          : <div className="splash">正在打开知境 Studio…</div>}
      </RenderBoundary>
    );
  if (checking) return <div className="splash">正在打开知境 Studio…</div>;
  return (
    <main className="login">
      <form onSubmit={login}>
        <h1><StudioMark />知境 Studio</h1>
        <p>从交互原型出发，读懂每一步业务。</p>
        <label>
          登录名
          <input
            autoComplete="username"
            value={username}
            onChange={(e) => setUsername(e.target.value)}
          />
        </label>
        <label>
          密码
          <input
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </label>
        {loginError && (
          <p role="alert" className="error">
            {loginError}
          </p>
        )}
        <button className="primary" type="submit" disabled={signingIn}>
          打开交互工作台 <ArrowUpRight size={16} />
        </button>
        <small>VKS {studioVersion} · 原型与知识工作台</small>
      </form>
    </main>
  );
}

const root = createRoot(document.getElementById("root")!);
root.render(<App />);
if (import.meta.hot) import.meta.hot.dispose(() => root.unmount());
