import {
  ArrowRight,
  BookOpen,
  FolderInput,
  Layers,
  Link2,
  ListTree,
  Network,
  PanelsTopLeft,
  Waypoints,
} from "lucide-react";
import type { ProjectNavigationDestination } from "./StudioProjectNav";
import type { GraphGapOverview, GraphResult } from "./businessGraph";
import type { Catalog } from "./Workspace";
import { Illustration } from "./StudioIllustration";
import { RecentProjectTasks } from "./ProjectTasks";
import { ProjectTokenUsage } from "./ProjectTokenUsage";
import "./ProjectDashboard.css";

function Preview({
  kind,
}: {
  kind: "prototype" | "documents" | "business-graphs";
}) {
  return (
    <svg
      className={"dashboard-preview " + kind}
      viewBox="0 0 300 94"
      aria-hidden="true"
      focusable="false"
    >
      {kind === "prototype" ? (
        <g transform="translate(48 16)">
          <rect width="204" height="98" rx="7" fill="white" />
          <path stroke="#f1efff" strokeWidth="12" d="M0 17H204" />
          {[10, 17, 24].map((x) => (
            <circle key={x} cx={x} cy="6" r="2" fill="#c4bbff" />
          ))}
          <path fill="#f7f5ff" d="M0 23h40v56H0z" />
          <path stroke="#927cef" strokeWidth="5" d="M53 32h53m55 0h27" />
          {[45, 55, 65, 75].map((y) => (
            <path
              key={y}
              stroke="#e6e2ff"
              strokeWidth="3"
              d={`M9 ${y - 13}h22m22 13h56m7 0h40m6 0h26`}
            />
          ))}
        </g>
      ) : kind === "documents" ? (
        <g transform="translate(62 21) rotate(-5)">
          <rect x="6" y="4" width="170" height="110" rx="6" fill="#cfe3ff" />
          <rect width="170" height="110" rx="6" fill="white" />
          <path stroke="#78a7fa" strokeWidth="5" d="M18 15h66" />
          <path
            stroke="#d5e6ff"
            strokeWidth="3"
            d="M18 26h137M18 34h117M18 42h57"
          />
          {[14, 19, 12, 24, 31].map((h, i) => (
            <rect
              key={i}
              x={18 + 28 * i}
              y={79 - h}
              width="21"
              height={h}
              rx="2"
              fill="#88b5ff"
            />
          ))}
        </g>
      ) : (
        <g transform="translate(48 10)">
          <path
            fill="none"
            stroke="#8190f1"
            strokeWidth="1.5"
            d="M50 37H66V12H76M66 37V62H76M126 12H142V37H154"
          />
          {[
            [0, 25],
            [76, 0],
            [76, 50],
            [154, 25],
          ].map(([x, y], i) => (
            <g transform={`translate(${x} ${y})`} key={i}>
              <rect
                width="50"
                height="24"
                rx="6"
                fill={i ? "white" : "#5065ee"}
                stroke="#a6afff"
              />
              <circle cx="10" cy="12" r="3" fill={i ? "#7381ff" : "white"} />
              <path
                stroke={i ? "#a4adef" : "white"}
                strokeWidth="2"
                d="M17 9h23M17 15h15"
              />
            </g>
          ))}
        </g>
      )}
    </svg>
  );
}

export default function ProjectDashboard({
  name,
  project,
  catalog,
  loadingCatalog,
  graphs,
  lastDoc,
  lastGraph,
  lastPrototype,
  onOpen,
  onDirectory,
  onRetry,
  onDocument,
  onTasks,
}: {
  name: string;
  project: string;
  lastDoc?: string;
  lastGraph?: string;
  lastPrototype?: string;
  onTasks: () => void;
  catalog: Catalog;
  loadingCatalog?: boolean;
  graphs: GraphResult<GraphGapOverview>;
  onOpen: (destination: ProjectNavigationDestination) => void;
  onDirectory: () => void;
  onRetry: () => void;
  onDocument: (revision: string) => void;
}) {
  const packs = catalog.packages.filter((pack) => pack.kind === "prototype");
  const overview = graphs.phase === "ready" ? graphs.data : null;
  const prototype = packs.find(
    (pack) => (pack.package_key || pack.id) === lastPrototype,
  );
  const doc = catalog.documents.find((entry) => entry.revision_id === lastDoc);
  const graph = overview?.modules.find(
    (entry) => entry.has_graph && entry.graph_key === lastGraph,
  );
  const cards = [
    [
      "prototype",
      "交互原型",
      PanelsTopLeft,
      loadingCatalog ? "正在读取…" : packs.length + " 个原型包",
      prototype?.name,
    ],
    [
      "documents",
      "知识文档",
      BookOpen,
      loadingCatalog ? "正在读取…" : catalog.documents.length + " 篇文档",
      doc?.name,
    ],
    [
      "business-graphs",
      "业务图谱",
      Network,
      overview
        ? overview.available_count + " 张图谱"
        : graphs.phase === "loading"
          ? "正在读取…"
          : "暂不可用",
      graph?.module_label,
    ],
  ] as const;
  return (
    <section className="project-dashboard" aria-label="项目工作台">
      <header>
        <Illustration />
        <div>
          <span>{catalog.release_id ? "知识快照 · 只读" : "当前工作草稿"}</span>
          <h1>{name}</h1>
          <div className="dashboard-counts">
            {cards.map(([id, , , count]) => (
              <span key={id}>{count}</span>
            ))}
            {catalog.diagram_count != null && (
              <span>{catalog.diagram_count} 幅图表</span>
            )}
          </div>
          <div className="dashboard-actions">
            {packs.length > 0 && (
              <button className="primary" onClick={() => onOpen("prototype")}>
                进入原型 <ArrowRight size={16} />
              </button>
            )}
            {catalog.editable && !catalog.release_id && (
              <button
                className={packs.length ? "" : "primary"}
                onClick={() => onOpen("materials")}
              >
                <FolderInput size={16} />
                导入资料
              </button>
            )}
            <button onClick={() => onOpen("versions")}>
              <Layers size={16} />
              版本与导出
            </button>
          </div>
        </div>
      </header>
      <section aria-label="最近访问与快捷入口">
        <h2>{prototype || doc || graph ? "继续上次工作" : "快捷入口"}</h2>
        <div className="dashboard-cards">
          {cards.map(([id, title, Icon, , detail]) => (
            <button
              key={id}
              onClick={() =>
                id === "documents" && doc
                  ? onDocument(doc.revision_id)
                  : onOpen(id)
              }
            >
              <Preview kind={id} />
              <Icon size={20} />
              <strong>{detail || title}</strong>
              <ArrowRight size={16} />
              <small>{detail ? "最近访问 · " + title : "打开" + title}</small>
            </button>
          ))}
        </div>
      </section>
      <ProjectTokenUsage
        key={project}
        project={project}
        refreshVersion={catalog.selection_version}
      />
      <div className="dashboard-lists">
        <section>
          <h2>知识维护</h2>
          <button onClick={onDirectory}>
            <ListTree size={17} />
            原型目录<span>按页面找控件</span>
          </button>
          <button onClick={() => onOpen("links")}>
            <Link2 size={17} />
            关联管理<span>检查控件与文档的关联</span>
          </button>
          <button onClick={() => onOpen("graph-gaps")}>
            <Waypoints size={17} />
            图谱管理
            <span>
              {overview ? overview.gap_count + " 处资料缺口" : "查看构建情况"}
            </span>
          </button>
          {graphs.phase === "failed" && (
            <button onClick={onRetry}>重新读取图谱统计</button>
          )}
        </section>
        <section>
          <div className="dashboard-task-heading">
            <h2>最近任务</h2>
            <button onClick={onTasks}>
              任务中心 <ArrowRight size={15} />
            </button>
          </div>
          <RecentProjectTasks project={project} />
        </section>
      </div>
    </section>
  );
}
