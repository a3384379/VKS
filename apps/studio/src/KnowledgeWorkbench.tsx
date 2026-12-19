import { BookOpen, FolderSync, ListChecks, PencilLine, Search, Workflow } from "lucide-react";
import { DocumentChangeSets } from "./DocumentChangeSets";
import { KnowledgeEvidencePanel } from "./KnowledgeEvidencePanel";
import { KnowledgeLibrary } from "./KnowledgeLibrary";
import { KnowledgeAutopilot } from "./KnowledgeAutopilot";
import type { ComponentProps } from "react";
import { MaterialSync } from "./MaterialSync";
import type { KnowledgeScope, Target } from "./knowledgePropertiesModel";
import type { KnowledgeTab } from "./studioNavigation";
import "./workbench.css";

const tabs = [
  { id: "library", label: "资料库", icon: BookOpen },
  { id: "evidence", label: "证据检索", icon: Search },
  { id: "maintenance", label: "自动维护", icon: Workflow },
  { id: "changes", label: "批量编辑", icon: PencilLine },
  { id: "directory", label: "资料同步", icon: FolderSync },
] as const;

export function KnowledgeWorkbench({ syncTarget, openPackage, projectId, scope, tab, changeSetId, editable, selectionVersion, documents, blockedReason, onOpenDraft, onTab, onOpen, onOpenChangeSet, onSaved }: {
  syncTarget?: ComponentProps<typeof MaterialSync>["initial"];
  openPackage?: ComponentProps<typeof MaterialSync>["openPackage"];
  projectId: string;
  scope: KnowledgeScope;
  tab: string;
  changeSetId?: string;
  editable: boolean;
  selectionVersion: number;
  documents: { id: string; revision_id: string; name: string; path?: string }[];
  blockedReason?: string;
  onOpenDraft: () => void;
  onTab: (value: KnowledgeTab) => void;
  onOpen: (target: Target, scope: KnowledgeScope, versioned?: boolean) => void;
  onOpenChangeSet: (id: string) => void;
  onSaved: () => void;
}) {
  const selected = tabs.some(({ id }) => id === tab) ? tab : "library";
  const draftAction = selected === "directory" || selected === "changes";
  const editableAnalysis = editable ? scope.analysis_set_id : undefined;
  return <div className="vks-workbench">
    <nav aria-label="知识工作台功能">
      {tabs.map(({ id, label, icon: Icon }) => <button type="button" key={id}
        aria-current={selected === id ? "page" : undefined} onClick={() => onTab(id)}>
        <Icon size={18} aria-hidden="true" />{label}
      </button>)}
    </nav>
    <div className="vks-workbench-content" key={selected}>
      {selected === "library" && <KnowledgeLibrary {...{ projectId, scope, editable, selectionVersion, onOpen, onSaved }} />}
      {selected === "evidence" && <KnowledgeEvidencePanel {...{ projectId, scope, documents, onOpen }} />}
      {selected === "maintenance" && blockedReason && scope.analysis_set_id &&
        <section className="vks-workbench-readonly" role="status">
          <Workflow aria-hidden="true" /><h1>AI 知识维护</h1><p>{blockedReason}完成后自动恢复维护面板。</p>
        </section>}
      {selected === "maintenance" && !(blockedReason && scope.analysis_set_id) && <KnowledgeAutopilot key={projectId + ":" + scope.analysis_set_id} projectId={projectId} scope={scope}
        editable={editable} selectionVersion={selectionVersion} onOpenSource={onOpen} onOpenChangeSet={onOpenChangeSet} />}
      {selected === "directory" && editableAnalysis && <MaterialSync initial={syncTarget} openPackage={openPackage} onSaved={onSaved}
        key={projectId + ":" + editableAnalysis} project={projectId} analysis={editableAnalysis} />}
      {selected === "changes" && editableAnalysis && <DocumentChangeSets variant="workspace"
        key={changeSetId || "new"} project={projectId} analysis={editableAnalysis} selectionVersion={selectionVersion}
        initialChangeSetId={changeSetId} documents={documents} onApplied={onSaved} />}
      {draftAction && !editableAnalysis && <section className="vks-workbench-readonly">
        {selected === "directory" ? <FolderSync aria-hidden="true" /> : <ListChecks aria-hidden="true" />}
        <h1>{selected === "directory" ? "资料同步" : "批量编辑"}</h1>
        <p>{blockedReason || (scope.release_id
          ? selected === "directory" ? "当前正在查看保存版。请打开工作草稿后再同步资料。" : "当前正在查看保存版。可以在项目工作草稿中选择文档并编辑。"
          : "当前草稿需要编辑权限。")}</p>
        {scope.release_id && <button type="button" onClick={onOpenDraft}>打开工作草稿</button>}
      </section>}
    </div>
  </div>;
}
