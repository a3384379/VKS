import { useState, type ReactNode } from "react";

export function ReferenceDisclosure({
  count,
  children,
}: {
  count: number;
  children: ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  if (!count) return null;
  return (
    <details
      className="source-disclosure"
      onToggle={(event) => setExpanded(event.currentTarget.open)}
    >
      <summary>
        相关原文 <span>{count}</span>
      </summary>
      {expanded && children}
    </details>
  );
}

export function InlineSourcePreview({
  label = "在小窗查看原文",
  children,
}: {
  label?: string;
  children: ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  return (
    <details
      className="inline-preview"
      onToggle={(event) => setExpanded(event.currentTarget.open)}
    >
      <summary>{label}</summary>
      {expanded && children}
    </details>
  );
}
