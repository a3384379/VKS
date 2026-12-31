import { readRuleGap, RuleGapDetails, type RuleGap } from "./RuleGap";
import { ApiError } from "../../web/src/api";

export type AssistantProblem = {
  message: string;
  ruleGap?: RuleGap;
  setup?: "model" | "codex";
};

export function assistantProblem(error: unknown): AssistantProblem {
  const message = error instanceof Error ? error.message : String(error);
  if (error instanceof ApiError) {
    if (error.code === "VKS_MODEL_NOT_CONFIGURED") return { message, setup: "model" };
    if (error.code === "VKS_CHATGPT_RECONNECT") return { message, setup: "codex" };
    const ruleGap = readRuleGap(error.details);
    if (ruleGap) return { message, ruleGap };
  }
  return { message };
}

export function AssistantFailure({
  problem,
  title,
  retryLabel,
  onRetry,
  onSettings,
  hasSources = false,
}: {
  problem: AssistantProblem;
  title: string;
  retryLabel: string;
  onRetry: () => void;
  onSettings: (setup?: AssistantProblem["setup"]) => void;
  hasSources?: boolean;
}) {
  const setup = problem.setup;
  return (
    <div className={hasSources ? "assistant-error assistant-note" : "assistant-error"} role="alert">
      <b>{setup === "codex" ? "Codex 授权未就绪" : setup === "model" ? "项目模型未就绪" : title}</b>
      <p>{problem.message}</p>
      <RuleGapDetails gap={problem.ruleGap} />
      {setup && <p>仍可在「文档」中查看已有原文。</p>}
      <div className="assistant-error-actions">
        {setup && (
          <button type="button" className="primary" onClick={() => onSettings(setup)}>
            {setup === "codex" ? "检查 Codex 授权" : "配置项目模型"}
          </button>
        )}
        <button type="button" onClick={onRetry}>{retryLabel}</button>
        {!setup && <button type="button" onClick={() => onSettings()}>AI 设置</button>}
      </div>
    </div>
  );
}
