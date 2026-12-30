import { FolderSync, Workflow } from "lucide-react";
import { MaintenanceChangeDetails } from "./MaintenanceChangeDetails";
import { KnowledgeAutopilot } from "./KnowledgeAutopilot";
import { useState, type ComponentProps } from "react";
import { MaterialSync } from "./MaterialSync";
import type { KnowledgeScope, Target } from "./knowledgePropertiesModel";
import "./workbench.css";

export function KnowledgeWorkbench({ syncTarget, openPackage, projectId, scope, tab, editable, selectionVersion, documents, blockedReason, onOpenDraft, onOpen, onSaved }: {
  syncTarget?: ComponentProps<typeof MaterialSync>["initial"];
  openPackage?: ComponentProps<typeof MaterialSync>["openPackage"];
  projectId: string;
  scope: KnowledgeScope;
  tab: string;
  editable: boolean;
  selectionVersion: number;
  documents: { id: string; revision_id: string; name: string; path?: string }[];
  blockedReason?: string;
  onOpenDraft: () => void;
  onOpen: (target: Target, scope: KnowledgeScope, versioned?: boolean) => void;
  onSaved: () => void;
}) {
  const selected = tab === "directory" ? tab : "maintenance";
  const [changeSetId, setChangeSetId] = useState<string>();
  const editableAnalysis = editable ? scope.analysis_set_id : undefined;
  return <div className="vks-workbench">
    <div className="vks-workbench-content" key={selected}>
      {selected === "maintenance" && blockedReason && scope.analysis_set_id &&
        <section className="vks-workbench-readonly" role="status">
          <Workflow aria-hidden="true" /><h1>AI 知识维护</h1><p>{blockedReason}完成后自动恢复维护面板。</p>
        </section>}
      {selected === "maintenance" && !(blockedReason && scope.analysis_set_id) && (
        changeSetId && editableAnalysis
          ? <MaintenanceChangeDetails key={changeSetId} project={projectId} selectionVersion={selectionVersion}
              onOpenSource={onOpen} initialChangeSetId={changeSetId} documents={documents} onApplied={onSaved}
              onBack={() => setChangeSetId(undefined)} />
          : <KnowledgeAutopilot projectId={projectId} scope={scope} editable={editable} selectionVersion={selectionVersion}
              onOpenSource={onOpen} onOpenChangeSet={editableAnalysis ? setChangeSetId : undefined} />
      )}
      {selected === "directory" && editableAnalysis && <MaterialSync initial={syncTarget} openPackage={openPackage} onSaved={onSaved}
        key={projectId + ":" + editableAnalysis} project={projectId} analysis={editableAnalysis} />}
      {selected === "directory" && !editableAnalysis && <section className="vks-workbench-readonly">
        <FolderSync aria-hidden="true" />
        <h1>资料同步</h1>
        <p>{blockedReason || (scope.release_id
          ? "当前正在查看保存版。请打开工作草稿后再同步资料。"
          : "当前草稿需要编辑权限。")}</p>
        {scope.release_id && <button type="button" onClick={onOpenDraft}>打开工作草稿</button>}
      </section>}
    </div>
  </div>;
}
