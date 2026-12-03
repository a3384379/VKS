import { useEffect, useRef, useState } from "react";
import { ApiError, api } from "../../web/src/api";
import { PropertyInput } from "./DocumentProperties";
import { knowledgePath, labelValue } from "./knowledgePropertiesModel";
import type { PropertyDefinition, PropertySchema, PropertySource, PropertyValue, Target } from "./knowledgePropertiesModel";

export type BatchPropertyTarget = Target & { title: string; document_title: string; path: string };
export type BatchPropertyRequest = {
  analysisSetId: string; selectionVersion: number; targets: BatchPropertyTarget[]; schema: PropertySchema;
};
type Operation = "set" | "unset_override" | "block_inheritance";
type Projection = {
  scope: { selection_version: number };
  document_id: string; document_revision_id: string; section_key: string | null;
  row_version: number; content_sha256: string;
  schema: PropertySchema;
  values: Record<string, PropertySource | undefined>;
  fallback_values: Record<string, PropertyValue | undefined>;
};
type BatchAction = Operation | "convert";
type Patch = { property_id: string; section_key: string | null; op: Operation; value?: PropertyValue };
type Write = {
  document_id: string; base_revision_id: string; row_version: number;
  expected_body_sha256: string; property_patches: Patch[]; reason: string;
};
type Receipt = {
  group_id: string; status: "applied" | "conflict" | "failed" | "cancelled" | "no_op";
  new_revision_ids: string[]; error_code?: string | null;
};
type Result = {
  state: string; receipts: Receipt[]; reprepare_group_ids: string[]; current_selection_version: number;
};
type Plan = Result & {
  change_set_id: string;
  plan_fingerprint: string;
  base_selection_version: number;
  dependency_groups: { group_id: string; document_ids: string[] }[];
};
type Preview = { target: BatchPropertyTarget; before?: PropertySource; after: PropertyValue | null };
const status = { applied: "已提交", conflict: "有冲突", failed: "失败", cancelled: "已取消", no_op: "无变化" };
const causes: Record<string, string> = {
  VKS_CHANGESET_STALE: "目标或依赖内容已变化，需重新准备",
  VKS_VERSION_CONFLICT: "工作草稿版本已变化，需重新准备",
  VKS_TARGET_UNAVAILABLE: "目标在当前版本已不可读取",
};
const provenance = { source: "原文", document: "文档设置", section: "章节设置", blocked: "已屏蔽" };

function convertValue(input: PropertyValue | null | undefined, from: PropertyDefinition, to: PropertyDefinition): PropertyValue | undefined {
  if (input == null) return;
  const label = (item: string) => from.options.find(({ option_id }) => option_id === item)?.label ?? item;
  const scalar = typeof input === "string" ? label(input) : input;
  if (to.type === "multi_select" || to.type === "select") {
    const candidates = Array.isArray(input) ? input.map(label) : typeof scalar === "string" ? [scalar] : undefined;
    if (!candidates) return;
    if (["prop_aliases", "prop_services", "prop_tags"].includes(to.property_id)) return candidates;
    const options = candidates.map((item) => to.options.find((option) => !option.retired &&
      (option.option_id === item || option.label === item))?.option_id);
    if (options.some((value) => value === undefined)) return;
    const mapped = options as string[];
    return to.type === "multi_select" ? mapped : mapped.length === 1 ? mapped[0] : undefined;
  }
  if (Array.isArray(scalar)) return;
  if (to.type === "text") return String(scalar);
  if (to.type === "number") {
    const numeric = typeof scalar === "string" && /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(scalar.trim())
      ? Number(scalar.trim()) : scalar;
    return typeof numeric === "number" && Number.isFinite(numeric) && Math.abs(numeric) <= Number.MAX_SAFE_INTEGER
      ? numeric : undefined;
  }
  if (to.type === "boolean") {
    if (typeof scalar === "boolean") return scalar;
    if (scalar === "true" || scalar === "false") return scalar === "true";
    return;
  }
  if (typeof scalar !== "string" || scalar.startsWith("0000-") || !/^\d{4}-\d{2}-\d{2}$/.test(scalar)) return;
  const date = new Date(`${scalar}T00:00:00.000Z`);
  if (Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === scalar) return scalar;
}


function writeRequest(body: unknown, key: string, signal: AbortSignal): RequestInit {
  return { method: "POST", headers: { "Idempotency-Key": key }, body: JSON.stringify(body), signal };
}

export function BatchPropertyEdit({ projectId, request, onApplied, onRefresh }: {
  projectId: string; request: BatchPropertyRequest; onApplied: () => void; onRefresh: () => void;
}) {
  const { analysisSetId, selectionVersion, targets, schema } = request;
  const prefix = knowledgePath(projectId);
  const properties = schema.properties.filter((item) => !item.retired);
  const [property, setProperty] = useState(properties[0]?.property_id ?? "");
  const [op, setOp] = useState<BatchAction>("set");
  const [sourceProperty, setSourceProperty] = useState("");
  const [incompatible, setIncompatible] = useState<BatchPropertyTarget[]>([]);
  const [value, setValue] = useState<PropertyValue>();
  const [plan, setPlan] = useState<Plan>();
  const [preview, setPreview] = useState<Preview[]>([]);
  const [result, setResult] = useState<Result>();
  const [failure, setFailure] = useState("");
  const [needsRefresh, setNeedsRefresh] = useState(false);
  const [busy, setBusy] = useState("");
  const prepareKey = useRef<string | null>(null);
  const active = useRef<AbortController | null>(null);
  useEffect(() => () => active.current?.abort(), []);

  const field = properties.find((item) => item.property_id === property);
  const documentCount = new Set(targets.map((item) => item.document_id)).size;
  const sourceField = schema.properties.find((item) => item.property_id === sourceProperty);
  const validValue = op === "convert" ? !!sourceField && sourceField.property_id !== property
    : op !== "set" || (value !== undefined && value !== "" && (typeof value !== "number" || Number.isFinite(value)));
  const titleById = new Map(targets.map((item) => [item.document_id, item.document_title]));

  function invalidate() {
    prepareKey.current = null;
    setFailure("");
    setIncompatible([]);
  }
  async function perform(label: string, callback: (signal: AbortSignal) => Promise<void>) {
    if (active.current) return;
    const controller = new AbortController();
    active.current = controller;
    setBusy(label);
    setFailure("");
    try {
      await callback(controller.signal);
    } catch (error) {
      if (controller.signal.aborted) return;
      setFailure((error as Error).message);
      if (error instanceof ApiError && [404, 409, 412].includes(error.status)) setNeedsRefresh(true);
    } finally {
      if (!controller.signal.aborted) setBusy("");
      active.current = null;
    }
  }
  function prepare() {
    if (!field || !documentCount || documentCount > 20 || !validValue) return;
    void perform("正在校验所选目标…", async (signal) => {
      const metadata: Projection[] = [];
      for (let start = 0; start < targets.length; start += 6) {
        metadata.push(...await Promise.all(targets.slice(start, start + 6).map((target) => api<Projection>(`${prefix}/properties`, {
          method: "POST", signal, body: JSON.stringify({
            analysis_set_id: analysisSetId, document_id: target.document_id,
            document_revision_id: target.document_revision_id, section_revision_id: target.section_revision_id,
          }),
        }))));
        signal.throwIfAborted();
      }
      if (metadata.some((item) => item.scope.selection_version !== selectionVersion || item.schema.schema_version !== schema.schema_version)) {
        setNeedsRefresh(true);
        throw new Error("工作草稿或属性定义已变化，请刷新目标后重新准备。");
      }
      const writes = new Map<string, Write>();
      const changes: Preview[] = [];
      const failures: BatchPropertyTarget[] = [];
      metadata.forEach((item, index) => {
        const target = targets[index];
        const wanted = op === "convert" && sourceField
          ? convertValue(item.values[sourceField.property_id]?.value, sourceField, field) : value;
        if (op === "convert" && wanted === undefined) {
          failures.push(target);
          return;
        }
        const patchOp = op === "convert" ? "set" : op;
        const existing = writes.get(item.document_id);
        const write: Write = existing ?? {
          document_id: item.document_id, base_revision_id: item.document_revision_id,
          row_version: item.row_version, expected_body_sha256: item.content_sha256,
          property_patches: [], reason: `批量修改属性「${field.label}」`,
        };
        write.property_patches.push({
          property_id: field.property_id, section_key: item.section_key, op: patchOp,
          ...(patchOp === "set" ? { value: wanted } : {}),
        });
        writes.set(item.document_id, write);
        changes.push({
          target, before: item.values[field.property_id],
          after: patchOp === "set" ? wanted! : patchOp === "unset_override" ? item.fallback_values[field.property_id] ?? null : null,
        });
      });
      if (failures.length) {
        setIncompatible(failures);
        return;
      }
      prepareKey.current ??= crypto.randomUUID();
      const prepared = await api<Plan>(`${prefix}/change-sets`, writeRequest({
        analysis_set_id: analysisSetId, expected_selection_version: selectionVersion,
        expected_property_schema_version: schema.schema_version,
        mode: "dependency_groups", generation: "provided", writes: [...writes.values()],
      }, prepareKey.current, signal));
      signal.throwIfAborted();
      setPreview(changes);
      setPlan(prepared);
    });
  }
  function apply() {
    if (!plan) return;
    void perform("正在应用属性变更…", async (signal) => {
      const applied = await api<Result>(`${prefix}/change-sets/${plan.change_set_id}/apply`, writeRequest({
        plan_fingerprint: plan.plan_fingerprint, expected_selection_version: plan.base_selection_version,
        mode: "dependency_groups",
      }, `batch-property-apply.${plan.change_set_id}`, signal));
      signal.throwIfAborted();
      setResult(applied);
      if (applied.receipts.some((item) => item.status === "applied")) onApplied();
    });
  }

  return <section className="knowledge-batch-edit" aria-label="批量属性编辑">
    <p>已选 {targets.length} 个目标，涉及 {documentCount} 份文档。</p>
    {failure && <p role="alert" className="knowledge-error">{failure}</p>}
    {busy && <p role="status">{busy}</p>}
    {needsRefresh && <button type="button" onClick={onRefresh}>刷新目标</button>}
    {incompatible.length > 0 && <section role="alert">
      <p>以下目标的来源值缺失或无法转换。</p>
      <ul>{incompatible.map((target) => <li key={target.section_revision_id ?? target.document_revision_id}>{target.title} · {target.path}</li>)}</ul>
    </section>}
    {!plan && <form className="knowledge-property-edit" onSubmit={(event) => { event.preventDefault(); prepare(); }}>
      <fieldset disabled={!!busy}>
      <label>目标属性<select aria-label="目标属性" value={property} disabled={!!busy} onChange={(event) => {
        setProperty(event.target.value);
        if (sourceProperty === event.target.value) setSourceProperty("");
        setValue(properties.find((item) => item.property_id === event.target.value)?.type === "multi_select" ? [] : undefined);
        invalidate();
      }}>{properties.map((item) => <option key={item.property_id} value={item.property_id}>{item.label}</option>)}</select></label>
      <label>操作<select aria-label="批量属性操作" value={op} disabled={!!busy} onChange={(event) => {
        setOp(event.target.value as BatchAction); invalidate();
      }}><option value="set">设置或覆盖</option>
        <option value="unset_override">恢复原文值或文档继承</option>
        <option value="block_inheritance">屏蔽原文值或文档继承</option>
        <option value="convert">从其他属性转换</option>
      </select></label>
      {op === "set" && field && <PropertyInput key={field.property_id} definition={field} value={value}
        onChange={(next) => { setValue(next); invalidate(); }} />}
      {op === "convert" && <label>来源属性<select aria-label="来源属性" value={sourceProperty} onChange={(event) => {
        setSourceProperty(event.target.value); invalidate();
      }}><option value="">选择来源属性</option>
        {schema.properties.filter((item) => item.property_id !== property).map((item) =>
          <option key={item.property_id} value={item.property_id}>{item.label}</option>)}</select></label>}
      <p>{op === "convert" ? "按目标属性类型转换所选目标的有效值。" : op === "set" ? "多选属性设置后替换原有值。"
        : op === "unset_override" ? "文档恢复原文值，章节恢复当前文档的有效值。" : "屏蔽后目标属性为空，保留其他属性。"}</p>
      <button type="submit" className="knowledge-primary" disabled={!field || !validValue || !!busy || needsRefresh}>
        准备批量变更
      </button>
      </fieldset>
    </form>}
    {plan && <div className="knowledge-batch-preview">
      <h3>属性变更预览</h3>
      <p>{field?.label} · {plan.dependency_groups.length} 个依赖组</p>
      {field?.inherit_to_sections && targets.some((target) => !target.section_revision_id) &&
        <p>文档值会传给按定义继承且没有独立设置的章节。</p>}
      <ul>
        {preview.map(({ target, before, after }) => <li key={target.section_revision_id ?? target.document_revision_id}>
          <strong>{target.title}</strong>
          <small>{target.section_revision_id ? `${target.document_title} · ` : ""}{target.path}</small>
          <span>{before ? labelValue(before.value, field) : "未设置"}
            {before && `（${before.inherited ? "继承自文档" : provenance[before.origin]}）`} → {after === null ? "未设置" : labelValue(after, field)}
          </span>
        </li>)}
      </ul>
      {!result && <div className="knowledge-actions">
        <button type="button" className="knowledge-primary" disabled={!!busy || needsRefresh} onClick={apply}>应用批量变更</button>
        <button type="button" disabled={!!busy} onClick={() => {
          void perform("正在取消变更计划…", async (signal) => {
            const cancelled = await api<Result>(`${prefix}/change-sets/${plan.change_set_id}/cancel`, writeRequest(
              {}, `batch-property-cancel.${plan.change_set_id}`, signal,
            ));
            setResult(cancelled);
          });
        }}>取消计划</button>
      </div>}
    </div>}
    {result && <section aria-label="批量属性执行结果" className="knowledge-batch-receipts">
      <h3>执行结果</h3>
      {result.receipts.length === 0 && <p>{result.state === "cancelled" ? "已取消。" : "没有提交任何修改。"}</p>}
      <ul>{result.receipts.map((item) => {
        const group = plan?.dependency_groups.find(({ group_id }) => group_id === item.group_id);
        return <li key={item.group_id}>
          <strong>{status[item.status]}</strong>
          {group && <span>{group.document_ids.map((id) => titleById.get(id)).filter(Boolean).join("、")}</span>}
          {item.error_code && <small>{causes[item.error_code] ?? item.error_code}</small>}
        </li>;
      })}</ul>
      <button type="button" onClick={onRefresh}>刷新资料列表</button>
    </section>}
  </section>;
}
