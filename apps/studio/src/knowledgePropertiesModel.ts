import { api } from "../../web/src/api";

export type KnowledgeScope =
  | { analysis_set_id: string; release_id?: never }
  | { release_id: string; analysis_set_id?: never };
export type PropertyValue = string | number | boolean | string[];
export type PropertyOption = { option_id: string; label: string; retired: boolean };
export type PropertyDefinition = {
  property_id: string;
  key: string;
  label: string;
  type: "text" | "number" | "date" | "boolean" | "select" | "multi_select";
  inherit_to_sections: boolean;
  options: PropertyOption[];
  retired: boolean;
};
export type PropertySchema = {
  schema_version: number;
  available: boolean;
  properties: PropertyDefinition[];
};
export type PropertySource = {
  value: PropertyValue | null;
  origin: "source" | "document" | "section" | "blocked";
  inherited: boolean;
};
export type Target = {
  document_id: string;
  document_revision_id: string;
  section_revision_id?: string | null;
};

export const knowledgePath = (projectId: string) => `/api/v4/projects/${encodeURIComponent(projectId)}/knowledge`;
export function scopeParams(scope: KnowledgeScope) {
  return new URLSearchParams(scope.release_id !== undefined
    ? { release_id: scope.release_id }
    : { analysis_set_id: scope.analysis_set_id });
}
export function readSchema(projectId: string, scope: KnowledgeScope, signal: AbortSignal) {
  return api<PropertySchema>(`${knowledgePath(projectId)}/schema?${scopeParams(scope)}`, { signal });
}

const systemLabels = {
  title: "标题",
  document_title: "所属文档",
  "system.path": "文件",
  "system.source": "来源",
  updated_at: "修改时间",
  body_updated_at: "正文修改时间",
  "system.release": "保存版",
  "references.content_status": "引用内容状态",
  "references.resolution_status": "引用定位状态",
};
export const referenceLabels: Record<string, string> = {
  unchanged: "内容未变化",
  changed: "内容已变化",
  unknown: "待确认",
  resolved: "已定位",
  missing_document: "缺少目标文档",
  missing_section: "缺少目标章节",
  out_of_scope: "超出当前范围",
  ambiguous: "多个候选",
  unavailable: "不可读取",
  unsupported: "不支持",
};

export function definitionFor(schema: PropertySchema, key: string) {
  return schema.properties.find((item) => key === `property:${item.property_id}` || key === `props.${item.key}`);
}
export function labelFor(schema: PropertySchema, key: string) {
  return definitionFor(schema, key)?.label ?? systemLabels[key as keyof typeof systemLabels] ?? key;
}
export function labelValue(value: PropertyValue | null | undefined, definition?: PropertyDefinition) {
  if (value == null) return "—";
  if (typeof value === "boolean") return value ? "是" : "否";
  const display = (item: string) => definition?.options.find((option) => option.option_id === item)?.label
    ?? (definition ? item : referenceLabels[item] ?? item);
  return Array.isArray(value) ? value.map(display).join("、") || "空集合" : display(String(value));
}
