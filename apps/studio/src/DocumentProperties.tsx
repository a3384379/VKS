import { useEffect, useState } from "react";
import { api, mutation } from "../../web/src/api";
import { knowledgePath, labelValue } from "./knowledgePropertiesModel";
import type { KnowledgeScope, PropertyDefinition, PropertySchema, PropertySource, PropertyValue, Target } from "./knowledgePropertiesModel";
import "./knowledge-library.css";

type Projection = Target & {
  scope: { selection_version?: number; release_id?: string };
  section_key: string | null;
  row_version: number;
  schema: PropertySchema;
  values: Record<string, PropertySource>;
};
const origins = { source: "来自原文", document: "文档设置", section: "本章设置", blocked: "已屏蔽" };
type Operation = "set" | "unset_override" | "block_inheritance";

export function PropertyInput({ definition, value, onChange }: {
  definition: PropertyDefinition; value: PropertyValue | undefined; onChange: (value: PropertyValue) => void;
}) {
  const [typedList, setTypedList] = useState<{ text: string; items: string[] }>();
  const label = definition.label;
  const options = definition.options.filter((option) => !option.retired);
  const isFreeList = ["prop_services", "prop_aliases", "prop_tags"].includes(definition.property_id);
  if (definition.type === "boolean") return <select aria-label={label} value={String(value ?? "")} onChange={(e) => onChange(e.target.value === "true")}>
    <option value="" disabled>请选择</option><option value="true">是</option><option value="false">否</option>
  </select>;
  if (definition.type === "select") return <select aria-label={label} value={String(value ?? "")} onChange={(e) => onChange(e.target.value)}>
    <option value="" disabled>请选择</option>
    {options.map((option) => <option key={option.option_id} value={option.option_id}>{option.label}</option>)}
  </select>;
  if (definition.type === "multi_select" && !isFreeList) return <select aria-label={label} multiple
    value={Array.isArray(value) ? value : []}
    onChange={(e) => onChange(Array.from(e.currentTarget.selectedOptions, (option) => option.value))}
  >
    {options.map((option) => <option key={option.option_id} value={option.option_id}>{option.label}</option>)}
  </select>;
  if (isFreeList) return <input aria-label={label} placeholder="用逗号分隔" maxLength={1600}
    value={typedList && typedList.items === value ? typedList.text : Array.isArray(value) ? value.join("，") : ""}
    onChange={(e) => {
      const text = e.target.value;
      const items = text.split(/[，,]/).map((item) => item.trim()).filter(Boolean);
      setTypedList({ text, items });
      onChange(items);
    }}
  />;
  return <input aria-label={label} type={definition.type === "date" ? "date" : definition.type === "number" ? "number" : "text"}
    value={typeof value === "string" || typeof value === "number" ? value : ""}
    maxLength={300} step={definition.type === "number" ? "any" : undefined}
    onChange={(e) => onChange(definition.type === "number" && e.target.value ? e.target.valueAsNumber : e.target.value)}
  />;
}

export function DocumentProperties({
  projectId, scope, documentId, documentRevisionId, sectionRevisionId,
  editable, selectionVersion, onSaved,
}: {
  projectId: string; scope: KnowledgeScope; documentId: string; documentRevisionId: string;
  sectionRevisionId?: string | null; editable: boolean; selectionVersion?: number;
  onSaved: () => void;
}) {
  const [projection, setProjection] = useState<Projection>();
  const [field, setField] = useState<PropertyDefinition>();
  const [value, setValue] = useState<PropertyValue>();
  const [op, setOp] = useState<Operation>("set");
  const [failure, setFailure] = useState("");
  const [busy, setBusy] = useState(false);
  const { analysis_set_id, release_id } = scope;
  useEffect(() => {
    const controller = new AbortController();
    setFailure("");
    setProjection(undefined);
    setField(undefined);
    api<Projection>(`${knowledgePath(projectId)}/properties`, {
      method: "POST", signal: controller.signal,
      body: JSON.stringify({ analysis_set_id, release_id, document_id: documentId,
        document_revision_id: documentRevisionId, section_revision_id: sectionRevisionId || undefined }),
    }).then((result) => {
      if (controller.signal.aborted) return;
      if (!result.schema || !result.scope || !result.values) throw new Error("无法读取文档属性。");
      setProjection(result);
    }).catch((error: Error) => {
      if (!controller.signal.aborted) setFailure(error.message);
    });
    return () => controller.abort();
  }, [analysis_set_id, release_id, documentId, documentRevisionId, projectId, sectionRevisionId, selectionVersion]);

  async function save() {
    if (!field || !projection || !analysis_set_id || projection.scope.selection_version == null) return;
    setFailure("");
    setBusy(true);
    try {
      await api(`/api/v3/projects/${encodeURIComponent(projectId)}/interactive/tools/document/save`, mutation("POST", {
        analysis_set_id, document_id: documentId, base_revision_id: documentRevisionId,
        row_version: projection.row_version, expected_selection_version: projection.scope.selection_version,
        expected_property_schema_version: projection.schema.schema_version,
        property_patches: [{ section_key: projection.section_key, property_id: field.property_id, op,
          ...(op === "set" ? { value } : {}) }],
      }));
      setField(undefined);
      onSaved();
    } catch (error) {
      setFailure((error as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const valid = op !== "set" || (value !== undefined && value !== "" && (typeof value !== "number" || Number.isFinite(value)));
  const writable = editable && !release_id;
  return <section aria-label={sectionRevisionId ? "章节属性" : "文档属性"} className="knowledge-properties">
    <h3>{sectionRevisionId ? "章节属性" : "文档属性"}</h3>
    {failure && <p role="alert" className="knowledge-error">{failure}</p>}
    {!projection && !failure && <p role="status">正在读取属性…</p>}
    {projection && !projection.schema.available && <p>此保存版未包含属性定义。</p>}
    {projection?.schema.available && <dl>
      {projection.schema.properties.filter((item) => !item.retired || projection.values[item.property_id]).map((item) => {
        const current = projection.values[item.property_id];
        return <div key={item.property_id}>
          <dt>{item.label}{item.retired ? "（已归档）" : ""}</dt>
          <dd>
            <span>{current ? labelValue(current.value, item) : "未设置"}</span>
            {current && <small>{current.inherited ? "继承自文档 · " : ""}{origins[current.origin]}</small>}
            {writable && !item.retired && <button type="button" aria-label={`修改${item.label}`} disabled={busy}
              onClick={() => { setOp("set"); setField(item); setValue(current?.value ?? (item.type === "multi_select" ? [] : undefined)); }}>
              修改
            </button>}
          </dd>
        </div>;
      })}
    </dl>}
    {field && <form className="knowledge-property-edit" onSubmit={(e) => { e.preventDefault(); void save(); }}>
      <label>{field.label}
        <select aria-label="属性操作" value={op} onChange={(e) => setOp(e.target.value as Operation)}>
          <option value="set">设置{sectionRevisionId ? "章节覆盖" : "文档值"}</option>
          <option value="unset_override">{sectionRevisionId ? "恢复文档继承" : "恢复原文值"}</option>
          <option value="block_inheritance">{sectionRevisionId ? "屏蔽文档继承" : "屏蔽原文值"}</option>
        </select>
      </label>
      {op === "set" && <PropertyInput key={field.property_id} definition={field} value={value} onChange={setValue} />}
      <div className="knowledge-actions">
        <button className="knowledge-primary" type="submit" disabled={!valid || busy}>保存属性</button>
        <button type="button" disabled={busy} onClick={() => setField(undefined)}>取消</button>
      </div>
    </form>}
  </section>;
}

export default DocumentProperties;
