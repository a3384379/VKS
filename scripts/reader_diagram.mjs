import mermaid from "mermaid";
import {
  validateDiagramSource,
  MAX_DIAGRAM_LENGTH,
  MAX_SVG_LENGTH,
} from "../packages/markdown-runtime/src/diagram-policy.ts";

// This trusted engine is evaluated only inside an opaque, network-disabled
// frame. User Mermaid is data passed to the parser, never JavaScript.
mermaid.initialize({
  startOnLoad: false,
  securityLevel: "strict",
  suppressErrorRendering: true,
  maxTextSize: MAX_DIAGRAM_LENGTH,
  maxEdges: 200,
  htmlLabels: false,
  theme: "neutral",
  look: "classic",
  fontFamily: "system-ui, sans-serif",
});

window.VksReaderDiagram = async (source) => {
  const problem = validateDiagramSource("mermaid", source);
  if (problem) throw new Error(problem);
  // A non-layout frame can produce a syntactically valid SVG with zero
  // label metrics. Wait inside the sandbox, bounded by the host timeout.
  const ns = "http://www.w3.org/2000/svg";
  const probe = document.createElementNS(ns, "svg");
  const label = document.createElementNS(ns, "text");
  label.textContent = "Mg中文";
  probe.append(label);
  document.body.append(probe);
  const measurable = () => {
    const box = label.getBBox();
    return box.width > 0 && box.height > 0;
  };
  let result;
  try {
    while (!measurable()) await new Promise((resolve) => setTimeout(resolve, 100));
    result = await mermaid.render("vks-reader-diagram", source);
    if (!measurable()) throw new Error("图表文字尺寸不可用");
  } finally {
    probe.remove();
  }
  if (typeof result.svg !== "string" || result.svg.length > MAX_SVG_LENGTH)
    throw new Error("图表输出过大");
  return result.svg;
};
