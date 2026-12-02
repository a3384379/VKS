import { useState } from "react";
import { api, mutation } from "../../web/src/api";
import { knowledgePath } from "./knowledgePropertiesModel";
import type { PropertyDefinition, PropertySchema } from "./knowledgePropertiesModel";

const kindLabel: Record<PropertyDefinition["type"], string> = {
  text: "文本", number: "数值", date: "日期", boolean: "布尔", select: "单选", multi_select: "多选",
};

export function PropertySettings({ schema, projectId, onSaved }: {
  schema: PropertySchema; projectId: string; onSaved: (schema: PropertySchema) => void;
}) {
  const [properties, setProperties] = useState(schema.properties);
  const [selected, setSelected] = useState("");
  const [failure, setFailure] = useState("");
  const [busy, setBusy] = useState(false);
  const field = properties.find((item) => item.property_id === selected);
  const isNew = field && !schema.properties.some((item) => item.property_id === selected);
  const change = (update: Partial<PropertyDefinition>) =>
    setProperties((items) => items.map((item) => item.property_id === selected ? { ...item, ...update } : item));
  async function save() {
    setBusy(true);
    setFailure("");
    try {
      const result = await api<PropertySchema>(`${knowledgePath(projectId)}/schema`, mutation("PUT", {
        properties, expected_schema_version: schema.schema_version,
      }));
      onSaved(result);
    } catch (error) {
      setFailure((error as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return <form className="knowledge-schema-form" onSubmit={(event) => { event.preventDefault(); void save(); }}>
    <div className="knowledge-actions">
      <select aria-label="属性" value={selected} onChange={(event) => setSelected(event.target.value)}>
        <option value="">选择属性</option>
        {properties.map((item) => <option key={item.property_id} value={item.property_id}>
          {item.label}{item.retired ? "（已归档）" : ""}
        </option>)}
      </select>
      <button type="button" disabled={properties.length >= 64} onClick={() => {
        const id = crypto.randomUUID();
        setSelected(id);
        setProperties([...properties, {
          property_id: id, key: "", label: "新属性", type: "text", options: [], retired: false, inherit_to_sections: true,
        }]);
      }}>新增属性</button>
    </div>
    {field && <div className="knowledge-settings-fields">
      <label>名称<input required value={field.label} maxLength={120} onChange={(e) => change({ label: e.target.value })} /></label>
      <label>稳定键<input required value={field.key} pattern="[a-z][a-z0-9_]{0,63}" readOnly={!isNew}
        onChange={(e) => change({ key: e.target.value })} /></label>
      <label>类型<select value={field.type} disabled={!isNew} onChange={(e) => change({
        type: e.target.value as PropertyDefinition["type"], options: [],
      })}>
        {Object.entries(kindLabel).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>
      <label><input type="checkbox" checked={field.inherit_to_sections}
        onChange={(e) => change({ inherit_to_sections: e.target.checked })} />章节默认继承</label>
      <label><input type="checkbox" checked={field.retired}
        onChange={(e) => change({ retired: e.target.checked })} />归档属性</label>
      {["select", "multi_select"].includes(field.type) && !["prop_services", "prop_aliases", "prop_tags"].includes(field.property_id) &&
        <div className="knowledge-settings-options">
          {field.options.map((option, idx) => <div key={option.option_id}>
            <input required aria-label={`选项 ${idx + 1}`} value={option.label} maxLength={120}
              onChange={(e) => change({ options: field.options.map((item, i) => i === idx ? { ...item, label: e.target.value } : item) })} />
            <label><input type="checkbox" checked={option.retired}
              onChange={(e) => change({ options: field.options.map((item, i) => i === idx ? { ...item, retired: e.target.checked } : item) })}
            />归档</label>
          </div>)}
          <button type="button" disabled={field.options.length >= 100} onClick={() => change({
            options: [...field.options, { option_id: crypto.randomUUID(), label: "", retired: false }],
          })}>添加选项</button>
        </div>}
    </div>}
    {failure && <p role="alert" className="knowledge-error">{failure}</p>}
    <button className="knowledge-primary" type="submit" disabled={busy || properties === schema.properties}>保存定义</button>
  </form>;
}
