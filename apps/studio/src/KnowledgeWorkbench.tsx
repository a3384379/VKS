import { BookOpen, FileDiff, FolderSync, Search, Workflow } from "lucide-react";
import { DocumentChangeSets } from "./DocumentChangeSets";
import { KnowledgeEvidencePanel } from "./KnowledgeEvidencePanel";
import { KnowledgeLibrary } from "./KnowledgeLibrary";
import { KnowledgeMaintenance } from "./KnowledgeMaintenance";
import { LocalDirectorySync } from "./LocalDirectorySync";
import type { KnowledgeScope, Target } from "./knowledgePropertiesModel";
import type { KnowledgeTab } from "./studioNavigation";
import "./workbench.css";

const tabs = [
  { id: "library", label: "资料库", icon: BookOpen },
  { id: "evidence", label: "证据检索", icon: Search },
  { id: "maintenance", label: "自动维护", icon: Workflow },
  { id: "changes", label: "批量编辑", icon: FileDiff },
  { id: "directory", label: "目录同步", icon: FolderSync },
] as const;

export function KnowledgeWorkbench({ projectId, scope, tab, changeSetId, editable, selectionVersion, documents, onTab, onOpen, onOpenChangeSet, onSaved }: {
  projectId: string;
  scope: KnowledgeScope;
  tab: string;
  changeSetId?: string;
  editable: boolean;
  selectionVersion: number;
  documents: { id: string; revision_id: string; name: string; path?: string }[];
  onTab: (value: KnowledgeTab) => void;
  onOpen: (target: Target, scope: KnowledgeScope) => void;
  onOpenChangeSet: (id: string) => void;
  onSaved: () => void;
}) {
  const selected = tabs.some(({ id }) => id === tab) ? tab : "library";
  return <div className="vks-workbench">
    <nav aria-label="知识工作台功能">
      {tabs.map(({ id, label, icon: Icon }) => <button type="button" key={id}
        aria-current={selected === id ? "page" : undefined} onClick={() => onTab(id)}>
        <Icon size={16} aria-hidden="true" />{label}
      </button>)}
    </nav>
    <div className="vks-workbench-content" key={selected}>
      {selected === "library" && <KnowledgeLibrary {...{ projectId, scope, editable, selectionVersion, onOpen, onSaved }} />}
      {selected === "evidence" && <KnowledgeEvidencePanel {...{ projectId, scope, onOpen }} />}
      {selected === "maintenance" && <KnowledgeMaintenance projectId={projectId} scope={scope}
        editable={editable} selectionVersion={selectionVersion} onOpenSource={onOpen} onOpenChangeSet={onOpenChangeSet} />}
      {selected === "directory" && <section className="vks-workbench-readonly">
        <h1>目录同步</h1>
        {editable && scope.analysis_set_id
          ? <LocalDirectorySync key={projectId + ":" + scope.analysis_set_id} project={projectId} analysis={scope.analysis_set_id} />
          : <p>请选择有编辑权限的工作草稿，查看本机目录监听。</p>}
      </section>}
      {selected === "changes" && (editable && scope.analysis_set_id
        ? <DocumentChangeSets key={changeSetId || "new"} project={projectId} analysis={scope.analysis_set_id}
          selectionVersion={selectionVersion} initialChangeSetId={changeSetId} documents={documents} onApplied={onSaved} />
        : <section className="vks-workbench-readonly"><h1>批量编辑</h1><p>请打开有编辑权限的工作草稿。</p></section>)}
    </div>
  </div>;
}
