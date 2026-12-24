import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { FolderGit2, Plus, RefreshCw } from "lucide-react";
import { api, mutation } from "./api";
import {
  Button,
  Empty,
  Modal,
  Notice,
  Panel,
  Spinner,
  Tag,
} from "./components";
import { useWorkspace, usePermission, useReadScope } from "./context";
import type { Source, SourceConnector } from "./types";

export function SourceManagement() {
  const { w, notify } = useWorkspace();
  const canManage = usePermission("project:manage"),
    canRead = usePermission("knowledge:edit");
  const scope = useReadScope();
  const currentScope = useRef(scope);
  currentScope.current = scope;
  const request = useRef<AbortController | null>(null);
  const [data, setData] = useState<{
      scope: string;
      connectors: SourceConnector[];
      snapshots: Source[];
    } | null>(null),
    [loading, setLoading] = useState(false),
    [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [open, setOpen] = useState(false);
  const [provider, setProvider] = useState("local"),
    [key, setKey] = useState(""),
    [name, setName] = useState(""),
    [locator, setLocator] = useState(""),
    [secretRef, setSecretRef] = useState("");
  const connectors = canManage && data?.scope === scope ? data.connectors : [];
  const snapshots = canRead && data?.scope === scope ? data.snapshots : [];
  useLayoutEffect(() => {
    setOpen(false);
    setKey("");
    setName("");
    setLocator("");
    setSecretRef("");
  }, [w.project.id, canManage]);
  const reload = useCallback(async () => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    const isCurrent = () =>
      !controller.signal.aborted && currentScope.current === scope;
    setLoading(true);
    setError("");
    try {
      const rows = await Promise.all([
        canManage
          ? api<SourceConnector[]>(
              `/projects/${w.project.id}/source-connectors`,
              { signal: controller.signal },
            )
          : Promise.resolve([]),
        canRead
          ? api<Source[]>(`/projects/${w.project.id}/source-snapshots`, {
              signal: controller.signal,
            })
          : Promise.resolve([]),
      ]);
      if (isCurrent())
        setData({ scope, connectors: rows[0], snapshots: rows[1] });
    } catch (e) {
      if (isCurrent()) setError((e as Error).message);
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [w.project.id, canManage, canRead, scope]);
  useEffect(() => {
    void reload();
    return () => request.current?.abort();
  }, [reload]);
  async function save(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      await api(
        `/projects/${w.project.id}/source-connectors`,
        mutation("POST", {
          key: key.trim(),
          name: name.trim(),
          provider,
          remote_locator: locator.trim(),
          ...(secretRef.trim() ? { secret_ref: secretRef.trim() } : {}),
        }),
      );
      if (currentScope.current !== scope) return;
      setOpen(false);
      setSecretRef("");
      notify("只读来源已登记");
      await reload();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <Panel
      title="来源连接与不可变快照"
      action={
        <div className="row">
          <Button
            kind="small"
            disabled={loading}
            onClick={() => {
              void reload();
            }}
          >
            <RefreshCw size={14} />
            刷新
          </Button>
          {canManage && (
            <Button
              kind="primary small"
              onClick={() => {
                setKey("");
                setName("");
                setProvider("local");
                setLocator("");
                setSecretRef("");
                setOpen(true);
              }}
            >
              <Plus size={14} />
              登记来源
            </Button>
          )}
        </div>
      }
    >
      <p className="section-description">
        来源登记描述项目资料，上传后的每次版本保持独立快照。服务端不会根据填写的本地路径自行读取文件。
      </p>
      {error && <Notice tone="red">{error}</Notice>}
      {loading ? (
        <Spinner />
      ) : (
        <>
          <div className="source-connectors">
            {connectors.map((c) => (
              <div key={c.id}>
                <span className="entity-icon">
                  <FolderGit2 size={20} />
                </span>
                <section>
                  <strong>{c.name}</strong>
                  <small>
                    {c.provider} · {c.key}
                  </small>
                  <code>{c.remote_locator || "离线上传"}</code>
                </section>
                <Tag value="static">只读来源</Tag>
              </div>
            ))}
          </div>
          {canManage && !connectors.length && (
            <p className="muted">
              还没有登记连接。离线上传仍可使用，登记不会访问来源。
            </p>
          )}
          <div className="table-wrap source-snapshot-table">
            <table>
              <thead>
                <tr>
                  <th>来源</th>
                  <th>提供方</th>
                  <th>固定 revision</th>
                  <th>内容指纹</th>
                </tr>
              </thead>
              <tbody>
                {snapshots.map((s) => (
                  <tr key={s.source_snapshot_id || s.id}>
                    <td>{s.source_id || s.role}</td>
                    <td>{s.provider}</td>
                    <td>
                      <code title={s.provider_revision}>
                        {s.provider_revision && s.provider_revision.length > 30
                          ? `${s.provider_revision.slice(0, 20)}…`
                          : s.provider_revision}
                      </code>
                    </td>
                    <td>
                      <code title={s.content_sha256}>
                        {s.content_sha256?.slice(0, 16)}
                      </code>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {!snapshots.length && (
              <Empty
                title="还没有可访问的来源快照"
                description="导入指定来源版本后，快照与内容摘要将在此保留。"
              />
            )}
          </div>
        </>
      )}
      {open && canManage && (
        <Modal title="登记只读来源" onClose={() => setOpen(false)}>
          <form
            onSubmit={(e) => {
              void save(e);
            }}
          >
            <label>
              来源名称
              <input
                required
                autoFocus
                value={name}
                maxLength={160}
                onChange={(e) => setName(e.target.value)}
                placeholder="例如：计费后端"
              />
            </label>
            <label>
              稳定标识
              <input
                required
                value={key}
                pattern="[a-z][a-z0-9._\-]*"
                maxLength={96}
                onChange={(e) => setKey(e.target.value)}
                placeholder="例如：billing-backend"
              />
            </label>
            <label>
              来源类型
              <select
                value={provider}
                onChange={(e) => setProvider(e.target.value)}
              >
                <option value="local">本地目录</option>
                <option value="git">Git</option>
                <option value="svn">SVN</option>
                <option value="upload">离线上传</option>
              </select>
            </label>
            <label>
              来源定位说明
              <input
                value={locator}
                maxLength={2048}
                onChange={(e) => setLocator(e.target.value)}
                placeholder="授权仓库 URL 或本地来源说明"
              />
            </label>
            <label>
              受控凭据引用（可选）
              <input
                value={secretRef}
                maxLength={128}
                onChange={(e) => setSecretRef(e.target.value)}
                placeholder="仅引用名称，不填写秘密明文"
              />
            </label>
            <Notice>
              这里只登记来源。服务器不会读取本机路径，请勿在来源地址中填写密码或令牌。
            </Notice>
            <div className="modal-actions">
              <Button onClick={() => setOpen(false)}>取消</Button>
              <Button kind="primary" disabled={busy} type="submit">
                登记来源
              </Button>
            </div>
          </form>
        </Modal>
      )}
    </Panel>
  );
}
