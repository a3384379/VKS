type Candidate = { position: number; name: string; excerpt: string };
export type RuleGap = { rule: string; sources: Candidate[] };

export function readRuleGap(details: unknown): RuleGap | undefined {
  const gap = (details as { rule_gap?: Partial<RuleGap> } | null)?.rule_gap;
  if (typeof gap?.rule !== "string" || !gap.rule.trim() || !Array.isArray(gap.sources)) return;
  const sources = gap.sources.filter(source =>
    Number.isSafeInteger(source?.position) && source.position > 0 &&
    typeof source.name === "string" && typeof source.excerpt === "string",
  );
  return { rule: gap.rule, sources };
}

export function RuleGapDetails({ gap }: { gap?: RuleGap }) {
  if (!gap) return null;
  return (
    <section className="association-rule-gap" aria-label="未核实的规则及候选原文">
      <strong>未核实的规则</strong>
      <p>{gap.rule}</p>
      {gap.sources.length === 0 && <p>暂无可供核对的候选原文。</p>}
      {gap.sources.map(({ position, name, excerpt }, index) => (
        <div key={index}>
          <strong>原引用 [{position}] · {name}</strong>
          <blockquote>{excerpt}</blockquote>
        </div>
      ))}
    </section>
  );
}
