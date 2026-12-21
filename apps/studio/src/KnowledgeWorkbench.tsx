import { BookOpen, FolderSync, Workflow } from "lucide-react";
import { MaintenanceChangeDetails } from "./MaintenanceChangeDetails";
import { KnowledgeLibrary } from "./KnowledgeLibrary";
import { KnowledgeAutopilot } from "./KnowledgeAutopilot";
import { useState, type ComponentProps } from "react";
import { MaterialSync } from "./MaterialSync";
import type { KnowledgeScope, Target } from "./knowledgePropertiesModel";
import type { KnowledgeTab } from "./studioNavigation";
import "./workbench.css";

const tabs = [
  { id: "library", label: "资料库", icon: BookOpen },
  { id: "maintenance", label: "自动维护", icon: Workflow },
  { id: "directory", label: "资料同步", icon: FolderSync },
] as const;

export function KnowledgeWorkbench({ syncTarget, openPackage, projectId, scope, tab, editable, selectionVersion, documents, blockedReason, onOpenDraft, onTab, onOpen, onSaved }: {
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
  onTab: (value: KnowledgeTab) => void;
  onOpen: (target: Target, scope: KnowledgeScope, versioned?: boolean) => void;
  onSaved: () => void;
}) {
  const selected = tabs.some(({ id }) => id === tab) ? tab : "library";
  const [changeSetId, setChangeSetId] = useState<string>();
  const editableAnalysis = editable ? scope.analysis_set_id : undefined;
  return <div className="vks-workbench">
    <nav aria-label="知识工作台功能">
      {tabs.map(({ id, label, icon: Icon }) => <button type="button" key={id}
        aria-current={selected === id ? "page" : undefined} onClick={() => { setChangeSetId(undefined); onTab(id); }}>
        <Icon size={18} aria-hidden="true" />{label}
      </button>)}
    </nav>
    <div className="vks-workbench-content" key={selected}>
      {selected === "library" && <KnowledgeLibrary {...{ projectId, scope, editable, selectionVersion, onOpen, onSaved }} />}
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
