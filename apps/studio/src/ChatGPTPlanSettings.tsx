import { useCallback, useEffect, useRef, useState } from "react";
import { Check, ExternalLink, LogIn, LogOut, RefreshCw } from "lucide-react";
import { api, mutation } from "../../web/src/api";
import "./ChatGPTPlanSettings.css";

const usageUrl = "https://chatgpt.com/#settings/usage";

type PlanAction =
  | "status"
  | "connect"
  | "models"
  | "save"
  | "resume"
  | "disable"
  | "disconnect";
type Model = { id: string; name: string };
export type ChatGPTPlanStatus = {
  available: boolean;
  can_connect?: boolean;
  connected?: boolean;
  pending?: boolean;
  enabled?: boolean;
  can_resume?: boolean;
  selected?: boolean;
  account?: string;
  model?: string;
  message?: string;
  models?: Model[];
};

function request(
  project: string,
  action: PlanAction,
  model = "",
  allowed = false,
) {
  return api<ChatGPTPlanStatus>(
    "/api/v3/projects/" + encodeURIComponent(project) + "/chatgpt-plan",
    mutation("POST", { action, model, allow_external: allowed }),
  );
}

export function useChatGPTPlan(project: string, refreshEnabled = true) {
  const [state, setState] = useState<{
    project: string;
    status: ChatGPTPlanStatus | null;
    error: string;
  } | null>(null);
  const status = state?.project === project ? state.status : null;
  const error = state?.project === project ? state.error : "";
  const pending = !!status?.pending;
  const revision = useRef(0);
  const changing = useRef(false);
  const [action, setAction] = useState<PlanAction | "">("");

  useEffect(() => {
    if (!project || !refreshEnabled) return;
    let current = true;
    let timer: number | undefined;
    async function refresh() {
      const start = revision.current;
      try {
        const value = await request(project, "status");
        if (!current || start !== revision.current) return;
        setState({ project, status: value, error: "" });
        if (value.pending) timer = window.setTimeout(refresh, 1500);
      } catch (reason) {
        if (current && start === revision.current)
          setState((previous) => ({
            project,
            status: previous?.project === project ? previous.status : null,
            error: reason instanceof Error ? reason.message : String(reason),
          }));
      }
    }
    void refresh();
    return () => {
      current = false;
      window.clearTimeout(timer);
    };
  }, [project, refreshEnabled, pending]);

  const change = useCallback(async (action: PlanAction, model?: string, allowed?: boolean) => {
    if (changing.current) throw new Error("请等当前模型来源操作完成。");
    changing.current = true;
    setAction(action);
    const start = ++revision.current;
    try {
      const value = await request(project, action, model, allowed);
      if (start === revision.current) setState({ project, status: value, error: "" });
      if (!value.available) throw new Error("当前会话无法更改 Codex 授权设置。");
      return value;
    } finally {
      changing.current = false;
      setAction("");
    }
  }, [project]);
  return { status, error, change, action };
}

export function ChatGPTPlanSettings({
  plan,
  visible,
}: {
  plan: ReturnType<typeof useChatGPTPlan>;
  visible: boolean;
}) {
  const { status, error: statusError, change: changePlan, action: busy } = plan;
  const [catalog, setCatalog] = useState<{ account: string; models: Model[] } | null>(null);
  const [model, setModel] = useState("");
  const [allowExternal, setAllowExternal] = useState<boolean | null>(null);
  const [error, setError] = useState("");
  const discovery = useRef<string | null>(null);
  const account = status?.connected ? status.account ?? "" : null;
  const loaded = account !== null && catalog?.account === account;
  const models = loaded ? catalog.models : [];
  const preferredModel = model || status?.model || "";
  const chosenModel = !loaded || models.some((item) => item.id === preferredModel)
    ? preferredModel
    : models[0]?.id || "";
  const canConnect = status?.can_connect !== false;
  const allowed = allowExternal ?? (status?.can_resume ?? !!status?.enabled);

  const loadModels = useCallback(async (currentAccount: string) => {
    setError("");
    try {
      const value = await changePlan("models");
      const models = value.models || [];
      setCatalog({ account: currentAccount, models });
      if (!models.length) setError("此账号没有返回可用模型。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  }, [changePlan]);

  useEffect(() => {
    if (account === null) {
      discovery.current = null;
      return;
    }
    if (!visible || status?.can_resume || busy || discovery.current === account) return;
    discovery.current = account;
    void loadModels(account);
  }, [account, visible, status?.can_resume, busy, loadModels]);

  async function change(action: "connect" | "save" | "disconnect") {
    setError("");
    try {
      if (action === "save") {
        await changePlan(action, chosenModel, allowed);
      } else {
        await changePlan(action);
        discovery.current = null;
        setCatalog(null);
        setModel("");
        setAllowExternal(null);
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    }
  }

  const readiness = busy === "models" ? "正在读取本账号的可用模型…"
    : !chosenModel ? "读取可用模型后选择一个模型。"
      : !allowed ? "勾选内容使用许可后即可保存。"
        : status?.can_resume && chosenModel === status.model
          ? "当前配置已保存。"
          : "保存模型和内容使用许可。";

  return (
    <section
      className="ai-connection-form codex-plan"
      aria-labelledby="chatgpt-plan-title"
    >
      <div className="connection-form-top">
        <div>
          <h2 id="chatgpt-plan-title">Codex 授权</h2>
          <p>
            图谱生成、单项关联、AI 讲解和问答使用与 Codex 共享的 ChatGPT 用量。
          </p>
        </div>
        <span className="codex-plan-status">
          {status?.pending
            ? "等待授权"
            : status?.connected
              ? status.enabled ? "已连接 · 当前使用" : "已连接 · 可配置"
              : status?.available
                ? "未连接"
                : ""}
        </span>
      </div>
      <p>
        批量讲解和批量重关联使用 API Key。嵌入模型在「知识检索」中单独配置。
      </p>
      {status?.account && (
        <p className="codex-plan-account">当前账号 {status.account}</p>
      )}
      {(error || statusError) && (
        <p className="settings-message error" role="alert">
          {error || statusError}
        </p>
      )}
      {!status && !statusError && (
        <p className="subtle" role="status">
          正在检查授权状态…
        </p>
      )}
      {status && !status.available && (
        <p className="subtle">
          {status.message || "请在开通 Codex 授权的 VKS Studio 上使用此方式。"}
        </p>
      )}
      {status?.available && (
        <>
          <div className="codex-plan-actions">
            {!status.connected && canConnect && (
              <button
                type="button"
                disabled={!!busy || status.pending}
                onClick={() => void change("connect")}
              >
                <LogIn size={15} />
                使用 ChatGPT 登录
              </button>
            )}
            {status.connected && (
              <>
                <button
                  type="button"
                  disabled={!!busy}
                  onClick={() => {
                    if (account !== null) {
                      discovery.current = account;
                      void loadModels(account);
                    }
                  }}
                >
                  <RefreshCw size={15} />
                  {busy === "models" ? "正在读取…" : "读取可用模型"}
                </button>
                {canConnect && (
                  <button
                    type="button"
                    disabled={!!busy}
                    onClick={() => void change("disconnect")}
                  >
                    <LogOut size={15} />
                    退出 ChatGPT
                  </button>
                )}
              </>
            )}
            <a href={usageUrl} target="_blank" rel="noreferrer">
              查看 ChatGPT 用量 <ExternalLink size={13} />
            </a>
          </div>
          {!status.connected && !canConnect && !status.message && (
            <p className="subtle">
              请在运行 Studio 的 Mac 上使用 ChatGPT 登录或续期，然后刷新此页面。
            </p>
          )}
          {status.connected && (
            <div className="codex-plan-details">
              <div className="codex-plan-model">
                <label htmlFor="codex-plan-model">模型</label>
                <select
                  id="codex-plan-model"
                  value={chosenModel}
                  disabled={!!busy || !chosenModel}
                  onChange={(event) => setModel(event.target.value)}
                >
                  {!chosenModel && <option value="">{busy === "models" ? "正在读取…" : "等待读取模型"}</option>}
                  {chosenModel && !models.some((item) => item.id === chosenModel) && (
                    <option value={chosenModel}>{chosenModel}</option>
                  )}
                  {models.map((item) => (
                    <option value={item.id} key={item.id}>{item.name}</option>
                  ))}
                </select>
              </div>
              <label className="codex-plan-consent">
                <input
                  type="checkbox"
                  checked={allowed}
                  disabled={!!busy}
                  onChange={(event) => setAllowExternal(event.target.checked)}
                />
                <span>允许将项目中有权读取且与请求相关的片段发送给 OpenAI</span>
              </label>
              <div className="codex-plan-activation">
                <button
                  className="primary"
                  type="button"
                  aria-describedby="codex-plan-readiness"
                  disabled={!!busy || !allowed || !chosenModel}
                  onClick={() => void change("save")}
                >
                  <Check size={15} />
                  {busy === "save" ? "正在保存…" : "保存授权配置"}
                </button>
                <p id="codex-plan-readiness" role="status">{readiness}</p>
              </div>
            </div>
          )}
          {(status.pending || status.message) && (
            <p className="subtle" role="status">
              {status.pending
                ? canConnect
                  ? "请在打开的浏览器窗口完成授权。"
                  : "等待在 Mac 上完成授权。"
                : status.message}
            </p>
          )}
        </>
      )}
    </section>
  );
}
