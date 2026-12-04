export const VERSION_DOMAINS = [
  "documents",
  "prototypes",
  "prototype_points",
  "graphs",
  "references",
  "relations",
  "evidence",
  "properties",
  "other",
] as const;

export type VersionDomain = typeof VERSION_DOMAINS[number];
export type VersionHistoryDomain = VersionDomain | "document_packages";

export const VERSION_DOMAIN_LABELS: Record<VersionDomain, string> = {
  documents: "文档",
  prototypes: "原型",
  prototype_points: "原型业务点",
  graphs: "业务图谱",
  references: "引用与嵌入",
  relations: "关联关系",
  evidence: "证据",
  properties: "属性",
  other: "其他变化",
};

export const versionDomainLabel = (domain?: VersionDomain) =>
  domain ? VERSION_DOMAIN_LABELS[domain] : "全部对象";
