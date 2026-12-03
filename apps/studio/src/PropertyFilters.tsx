import { PropertyInput } from "./DocumentProperties";
import { definitionFor, labelFor, referenceLabels } from "./knowledgePropertiesModel";
import type { PropertyDefinition, PropertySchema, PropertyValue } from "./knowledgePropertiesModel";

type Comparison = "eq" | "ne" | "contains" | "contains_any" | "contains_all" | "range" | "exists" | "missing";
type Criterion = { field: string; op: Comparison; value?: PropertyValue | number[] };
export type Filter = Criterion | { and: Filter[] } | { or: Filter[] };
const comparisonLabel: Record<Comparison, string> = {
  eq: "等于", ne: "不等于", contains: "包含", contains_any: "包含任一项",
  contains_all: "包含全部", range: "介于", exists: "有值", missing: "无值",
};

export function selectableFields(schema: PropertySchema) {
  return [
    "title", "system.path", "system.source", "updated_at", "body_updated_at", "system.release",
    "references.content_status", "references.resolution_status",
    ...schema.properties.filter((item) => !item.retired).map((item) => `property:${item.property_id}`),
  ];
}

function fieldDefinition(schema: PropertySchema, key: string): PropertyDefinition {
  const defined = definitionFor(schema, key);
  if (defined) return defined;
  const states = key === "references.content_status" ? ["unchanged", "changed", "unknown"]
    : key === "references.resolution_status" ? ["resolved", "missing_document", "missing_section", "ambiguous", "out_of_scope", "unsupported"] : [];
  return {
    label: labelFor(schema, key), property_id: key, key, retired: false, inherit_to_sections: false,
    type: states.length ? "multi_select" : key.endsWith("updated_at") ? "date" : "text",
    options: states.map((id) => ({ option_id: id, label: referenceLabels[id], retired: false })),
  };
}

function operations(definition: PropertyDefinition): Comparison[] {
  const kind = definition.type;
  if (kind === "multi_select") return ["contains_any", "contains_all", "exists", "missing"];
  if (kind === "text") return ["contains", "eq", "ne", "exists", "missing"];
  return ["eq", "ne", ...(kind === "date" || kind === "number" ? ["range" as const] : []), "exists", "missing"];
}

function CriterionEditor({ schema, node, onChange }: {
  schema: PropertySchema; node: Criterion; onChange: (node: Criterion) => void;
}) {
  const field = fieldDefinition(schema, node.field);
  const fields = selectableFields(schema);
  const list = fields.includes(node.field) ? fields : [node.field, ...fields];
  const ops = operations(field);
  const interval = Array.isArray(node.value) ? node.value : [];
  return <>
    <select aria-label="筛选字段" value={node.field} onChange={(e) => {
      const name = e.target.value;
      onChange({ field: name, op: operations(fieldDefinition(schema, name))[0] });
    }}>
      {list.map((key) => <option key={key} value={key}>
        {labelFor(schema, key)}{definitionFor(schema, key)?.retired ? "（已归档）" : ""}
      </option>)}
    </select>
    <select aria-label="条件" value={node.op} onChange={(e) => onChange({ field: node.field, op: e.target.value as Comparison })}>
      {ops.map((op) => <option key={op} value={op}>{comparisonLabel[op]}</option>)}
    </select>
    {node.op === "range" ? <div className="knowledge-filter-range">
      {[0, 1].map((idx) => <input aria-label={idx ? "范围结束" : "范围开始"} key={idx}
        type={field.type === "number" ? "number" : "date"}
        value={interval[idx] ?? ""} step="any"
        onChange={(e) => {
          const input = e.target.value;
          const next: (string | number)[] = [interval[0] ?? "", interval[1] ?? ""];
          next[idx] = field.type === "number" && input ? Number(input) : input;
          onChange({ ...node, value: next as number[] | string[] });
        }}
      />)}
    </div> : node.op !== "exists" && node.op !== "missing" && <PropertyInput
      key={node.field} definition={field}
      value={Array.isArray(node.value) && typeof node.value[0] === "number" ? undefined : node.value as PropertyValue}
      onChange={(value) => onChange({ ...node, value })}
    />}
  </>;
}

export function validFilter(node: Filter): boolean {
  if ("and" in node) return node.and.every(validFilter);
  if ("or" in node) return node.or.length > 0 && node.or.every(validFilter);
  if (node.op === "exists" || node.op === "missing") return true;
  if (node.op === "range") return Array.isArray(node.value) && node.value.length === 2 && node.value.every((item) => item !== "");
  if (Array.isArray(node.value)) return node.value.length > 0;
  return node.value !== undefined && node.value !== "" && (typeof node.value !== "number" || Number.isFinite(node.value));
}

const count = (node: Filter): number => "field" in node ? 1 : ("and" in node ? node.and : node.or)
  .reduce((total, item) => total + count(item), 0);

export function PropertyFilters({ schema, filter, onChange, nested = false, allowance }: {
  schema: PropertySchema; filter: Filter; onChange: (node: Filter) => void; nested?: boolean; allowance?: number;
}) {
  const operator = "or" in filter ? "or" : "and";
  const children = "field" in filter ? [filter] : "and" in filter ? filter.and : filter.or;
  const add = allowance ?? 20 - count(filter);
  const update = (items: Filter[], mode = operator) => onChange(mode === "or" && items.length ? { or: items } : { and: items });
  const blank: Criterion = { field: "title", op: "contains" };
  return <div className="knowledge-filter-group">
    <div className="knowledge-actions">
      <select aria-label="条件组合" value={operator} onChange={(e) => update(children, e.target.value as "and" | "or")}>
        <option value="and">全部满足</option><option value="or">任一满足</option>
      </select>
      <button type="button" disabled={add < 1} onClick={() => update([...children, blank])}>添加条件</button>
      {!nested && <button type="button" disabled={add < 1} onClick={() => update([...children, { and: [blank] }])}>添加条件组</button>}
    </div>
    {children.map((item, idx) => <div className="knowledge-criterion" key={idx}>
      {"field" in item
        ? <CriterionEditor schema={schema} node={item} onChange={(next) => update(children.map((child, i) => i === idx ? next : child))} />
        : <PropertyFilters schema={schema} filter={item} nested allowance={add}
          onChange={(next) => update(children.map((child, i) => i === idx ? next : child).filter((group) =>
            "field" in group || ("and" in group ? group.and.length : group.or.length)))}
        />}
      <button type="button" aria-label="移除条件" onClick={() => update(children.filter((_, i) => i !== idx))}>移除</button>
    </div>)}
  </div>;
}
