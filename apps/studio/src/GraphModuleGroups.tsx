import { useEffect, useId, useMemo, useState, type ReactNode } from "react";
import { ChevronRight } from "lucide-react";
import { groupGraphModules, type GraphGapModule, type GraphMenuGroup } from "./businessGraph";
import "./GraphModuleGroups.css";

export function GraphModuleGroups<Row extends { module: GraphGapModule }>({
  rows, label, className, filter, positionKey, renderRow, renderSummary, renderGroupControl,
}: {
  rows: Row[];
  label: string;
  className?: string;
  filter: string;
  positionKey: string;
  renderRow: (row: Row) => ReactNode;
  renderSummary: (rows: Row[]) => ReactNode;
  renderGroupControl?: (group: GraphMenuGroup, rows: Row[]) => ReactNode;
}) {
  const id = useId();
  const groups = useMemo(() => groupGraphModules(rows), [rows]);
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => {
    const saved = history.state?.vksGraphGroupPosition;
    return new Set(saved?.key === positionKey && Array.isArray(saved.open) ? saved.open : []);
  });
  const [closedMatches, setClosedMatches] = useState<ReadonlySet<string>>(() => new Set());

  useEffect(() => {
    setClosedMatches((previous) => previous.size ? new Set() : previous);
  }, [filter]);

  function toggle(key: string, open: boolean) {
    if (filter) {
      const next = new Set(closedMatches);
      if (open) next.add(key);
      else next.delete(key);
      setClosedMatches(next);
      return;
    }
    const next = new Set(expanded);
    if (open) next.delete(key);
    else next.add(key);
    setExpanded(next);
    history.replaceState({ ...history.state, vksGraphGroupPosition: { key: positionKey, open: [...next] } }, "");
  }

  return <ul className={["graph-module-groups", className].filter(Boolean).join(" ")} role="list" aria-label={label}>
    {groups.map(({ group, rows: members }) => {
      if (!group) return members.map(renderRow);
      const open = filter ? !closedMatches.has(group.key) : expanded.has(group.key);
      const branch = `${id}-${encodeURIComponent(group.key)}`;
      return <li className="graph-module-group" key={group.key}>
        <div className="graph-module-group-header" data-open={open || undefined}>
          {renderGroupControl?.(group, members)}
          <button type="button" className="graph-module-group-toggle" aria-label={group.label}
            aria-describedby={`${branch}-summary`} aria-expanded={open} aria-controls={branch}
            onClick={() => toggle(group.key, open)}>
            <ChevronRight size={16} aria-hidden="true" />
            <span>{group.label}</span>
            <small id={`${branch}-summary`}>{renderSummary(members)}</small>
          </button>
        </div>
        <ul id={branch} hidden={!open} role="list" aria-label={group.label}>
          {open && members.map(renderRow)}
        </ul>
      </li>;
    })}
  </ul>;
}
