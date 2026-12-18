import type { Element } from "hast";

// Read only an explicit label at the start of the first paragraph. Leave
// the text, inline markup and offsets used by citations untouched.
export function readingNote(quote?: Element) {
  const first = quote?.children.find((n) => n.type === "element");
  if (first?.type !== "element" || first.tagName !== "p") return;
  const lead = first.children[0];
  const bold = lead?.type === "element" && ["strong", "b"].includes(lead.tagName);
  const text = bold ? lead.children[0] : lead;
  if (text?.type !== "text") return;
  const label = text.value.trim().split(/[:：]/, 1)[0].trim();
  if (!bold && !/[:：]/.test(text.value)) return;
  if (/^(注意|注意事项|警告|提醒)$/.test(label)) return "warning";
  if (/^(错误|禁止|危险|严禁)$/.test(label)) return "danger";
}
