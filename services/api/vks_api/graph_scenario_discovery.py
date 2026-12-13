"""Discover sibling workflows from authorized, frozen chapters, before step matching.

Only manual inspection runs use this module. A menu or heading narrows the
search but cannot supply the steps of a scenario by itself.
"""

import re
from collections import defaultdict
from dataclasses import dataclass, field

from .business_graph_append import scene_label
from .business_graph_contracts import MAX_GRAPH_SCENARIOS
from .graph_evolution_contracts import DraftScenarioStep, GraphScenarioChange, Passage, ScenarioOutline

MENU_SUFFIX = re.compile(r"(?:台账|管理|中心|列表|明细|工作台|记录|配置|详情)$")
PREFIX = re.compile(r"^(?:第?[一二三四五六七八九十\d.]+[、.．\s]+)?(?:问题[一二三四五六七八九十\d]+[：:]\s*)?")
SCENE = re.compile(r"^(?:业务场景|业务动作|操作场景|场景|操作|流程)\s*[：:]\s*(.+)$")
SUFFIX = re.compile(r"(?:的)?(?:业务流程|操作流程|办理流程|操作步骤|处理流程|操作指南|流程|步骤|操作)$")
LIST = re.compile(r"(?:选择|支持|包括|包含|可办理|可进行|可执行|可操作)[：: ]*([\w、/或和及]{3,80})")
ORDERED = re.compile(r"^\s*\d{1,2}[.、)）]\s*(.{2,})$")
WORD = re.compile(r"[\w\u4e00-\u9fff-]{2,18}")
MESSAGE = re.compile(r"[\w.-]+\s*(?:--?>>?|--?\))\s*[+-]?[\w.-]+\s*[：:]\s*(.+)")
FLOW = re.compile(r"([\w-]+)(?:\[([^\]]+)\]|\{([^}]+)\}|\(([^)]+)\))?")
ACTION = re.compile(r"选择|选中|勾选|勾原|填正|填写|录入|发起|提交|进入|核对|核验|检查|校验|调用|重算|确认|审核|复核|"
                    r"核销|扣减|写入|回写|保存|生成|创建|更新|返回|查看|登记|上传|通知|同步|发送|记录|查询|"
                    r"冲销|结算|支付|撤销|审批|分配|计算|扣除|办理|导入|导出|开通|作废|解冻|冻结|退回|分派")
NEGATIVE = re.compile(r"没有因为|并不|不能|不得|禁止|不允许|不要|不代表|不等于|并非|无需|不必|不会|未执行|未调用|不是|是否|举例|示例|教学例|假设")
FAILURE = re.compile(r"异常|超时|失败|不符|未通过|驳回|不足|拒绝|拦截|无法")
MAX_TOPICS = 32
MAX_STEPS = 14
MAX_TEXT = 48000


def clean(value):
    return PREFIX.sub("", value.strip()).strip("「」【】《》 ")


def label_text(value):
    return re.sub(r"[*\x60]", "", value).strip(" \t。；;，,")


def passage(doc, chapter, start, raw):
    return Passage(document_revision_id=doc.id, section_revision_id=chapter.id,
                   start=start, end=start + len(raw), quote=raw)


@dataclass
class Flow:
    steps: list = field(default_factory=list)
    branches: list = field(default_factory=list)
    priority: int = 0

    def add(self, label, proof, condition=None):
        label = label_text(label)
        if not 2 <= len(label) <= 110 or len(self.steps) >= MAX_STEPS:
            return False
        self.steps.append(DraftScenarioStep(label=label, source=proof, entry_condition=condition))
        return True

    def branch(self, index, condition, label, proof, *, resume=None):
        label = label_text(label)
        if index >= 0 and 0 < len(condition) <= 140 and 2 <= len(label) <= 160 and len(self.branches) < 4:
            self.branches.append(DraftScenarioStep(label=label, source=proof, entry_condition=condition,
                                                    branch_from=index, resume_at=resume))


def sequence(lines, proof):
    """Read simple opt and alt blocks as alternatives. Never flatten nested paths."""
    flow = Flow(priority=4)
    block = None
    for line in lines:
        if line.startswith(("loop ", "par ", "break ", "critical ", "rect ")):
            return None
        if line.startswith(("opt ", "alt ")):
            if block or not flow.steps:
                return None
            block = [(line[4:].strip(), [])]
            optional = line.startswith("opt ")
        elif line.startswith("else ") and block:
            block.append((line[5:].strip(), []))
        elif line == "end" and block:
            origin = len(flow.steps) - 1
            if not optional:
                if len(block) != 2 or not all(items for _, items in block):
                    return None
                # Follow the explicitly normal route, never an exception as a required step.
                index = 1 if FAILURE.search(block[0][0]) else 0
                condition, actions = block.pop(index)
                if not 0 < len(condition) <= 140:
                    return None
                for pos, text in enumerate(actions):
                    if not flow.add(text, proof, None if pos else condition):
                        return None
            for condition, items in block:
                flow.branch(origin, condition, " → ".join(items), proof, resume=origin + 1)
            block = None
        elif match := MESSAGE.fullmatch(line):
            if block:
                block[-1][1].append(match[1])
            elif not flow.add(match[1], proof):
                return None
    if block:
        return None
    for branch in flow.branches:
        if branch.resume_at >= len(flow.steps) or flow.steps[branch.resume_at].entry_condition:
            branch.resume_at = None
    return flow


def flowchart(lines, proof):
    """Accept one explicit path, optionally ending in a documented decision."""
    edges = defaultdict(list)
    labels = {}
    targets = set()
    for line in lines:
        if "-->" not in line:
            continue
        parts = re.split(r"\s*-->(?:\|([^|]+)\|)?\s*", line.rstrip(";"))
        nodes = [FLOW.fullmatch(part) for part in parts[::2]]
        if not all(nodes):
            return None
        for node in nodes:
            if label := next((text for text in node.groups()[1:] if text), None):
                labels[node[1]] = label
        for left, condition, right in zip(nodes, parts[1::2], nodes[1:]):
            edges[left[1]].append((condition, right[1]))
            targets.add(right[1])
    roots = edges.keys() - targets
    if len(roots) != 1 or not (targets | edges.keys()) <= labels.keys():
        return None
    flow = Flow(priority=3)
    current = next(iter(roots))
    condition = None
    seen = set()
    while current not in seen:
        seen.add(current)
        if not flow.add(labels[current], proof, condition):
            return None
        options = edges.get(current, [])
        if not options:
            return flow if seen == targets | roots else None
        if len(options) > 1:
            if any(not cond or len(cond) > 140 for cond, _ in options):
                return None
            options = sorted(options, key=lambda item: bool(FAILURE.search(item[0]) or item[0] == "否"))
            for cond, target in options[1:]:
                if target in edges or target in seen:
                    return None
                seen.add(target)
                flow.branch(len(flow.steps) - 1, cond, labels[target], proof)
        condition, current = options[0]
        if condition and len(condition) > 140:
            return None


def read_flow(doc, chapter):
    text = chapter.content[:MAX_TEXT]
    ordered, prose = Flow(priority=2), Flow(priority=1)
    candidates = [ordered, prose]
    fence, diagram, start = "", False, 0
    for match in re.finditer(r"[^\r\n]+", text):
        raw = match[0].strip()
        if fence:
            if raw.startswith(fence):
                fence = ""
                block = text[start:match.start()].strip()
                if diagram and 8 <= len(block) <= 2000:
                    lines = [line.strip() for line in block.splitlines() if line.strip()]
                    proof = passage(doc, chapter, text.index(block, start), block)
                    if lines[0] == "sequenceDiagram":
                        flow = sequence(lines[1:], proof)
                    elif lines[0].startswith(("flowchart ", "graph ")):
                        flow = flowchart(lines[1:], proof)
                    else:
                        flow = None
                    if flow and len(flow.steps) >= 2:
                        candidates.append(flow)
            continue
        if raw.startswith(("\x60\x60\x60", "~~~")):
            fence, diagram, start = raw[:3], raw[3:].strip() == "mermaid", match.end()
            continue
        if not raw or raw.startswith(("#", "|", ">", "<", "![", "%%")) or len(raw) > 2000:
            continue
        proof = passage(doc, chapter, match.start() + match[0].index(raw), raw)
        if item := ORDERED.match(raw):
            label = re.split("[。；]", item[1])[0]
            if label.startswith(("若", "如遇", "如果")) and "，" in label:
                condition, outcome = label.split("，", 1)
                ordered.branch(len(ordered.steps) - 1, condition, outcome, proof)
            elif not NEGATIVE.search(label):
                ordered.add(label, proof)
            continue
        if re.search(r"教学例|示例|例如|假设|构造例|[0-9]+元", raw):
            continue
        if "→" in raw and not any(mark in raw for mark in ("[", "](http", "？")):
            chain = [part.strip() for part in raw.split("→")]
            if 2 <= len(chain) <= MAX_STEPS and all(2 <= len(item) <= 90 and not NEGATIVE.search(item) for item in chain):
                path = Flow(priority=3)
                for item in chain:
                    path.add(item, proof)
                candidates.append(path)
        # Extract executable clauses only from procedural prose. Questions,
        # examples and prohibitions cannot become positive steps.
        for sentence in re.split(r"[。；;！？]", raw):
            if NEGATIVE.search(sentence) or "](" in sentence or sentence.endswith(("吗", "呢")):
                continue
            if sentence.startswith(("若", "如果", "如遇")):
                if "，" in sentence and FAILURE.search(sentence):
                    cond, body = sentence.split("，", 1)
                    prose.branch(len(prose.steps) - 1, cond, body, proof)
                continue
            if sentence.startswith(("只有", "仅当")) and "，" in sentence:
                condition, sentence = sentence.split("，", 1)
                prose.add(condition, proof)
            for clause in re.split(r"[，,]|(?:然后|随后|之后|接着)", sentence):
                label = label_text(re.sub(r"\[D\d+]", "", clause))
                if (3 <= len(label) <= 72 and ACTION.search(label) and label not in {s.label for s in prose.steps}
                        and not label.startswith(("无", "未", "不", "非"))):
                    prose.add(label, proof)
    return max(candidates, key=lambda item: (len(item.steps) >= 2, item.priority, len(item.steps)))



def menu_stem(menu):
    short = MENU_SUFFIX.sub("", menu)
    return short if len(short) >= 2 else menu


def action_list(text):
    for match in LIST.finditer(text):
        items = re.split(r"[、/或和及]", match[1])
        if len(items) >= 2 and all(WORD.fullmatch(item) for item in items):
            yield from items


def action_rows(text, menu, stem):
    """A single explicit menu entry establishes scope for sibling rows of the same table."""
    for table in re.findall(r"(?:^[ \t]*\|[^\r\n]+(?:\r?\n|$)){3,}", text, re.MULTILINE):
        if menu not in table:
            continue
        lines = table.splitlines()
        headers = lines[0].strip(" |").split("|")
        column = next((i for i, label in enumerate(headers) if re.search("动作|入口|操作|场景", label)), None)
        if column is None:
            continue
        for row in lines[2:]:
            fields = row.strip(" |").split("|")
            if len(fields) <= column:
                continue
            parts = re.split(r"\s*(?:→|->|＞|>)\s*", fields[column].strip())
            if len(parts) < 2 or not (menu in parts[:-1] or any(stem in p for p in parts[:-1])):
                continue
            yield label_text(re.split("[，,。；（(]", parts[-1])[0]), row


def heading_name(title, menu, stem, scoped):
    explicit = SCENE.match(title)
    topic = explicit[1] if explicit else title
    if scoped and not explicit:
        topic = re.split(r"(?:要)?怎样|如何|怎么|为什么", topic, maxsplit=1)[0].strip()
        topic = re.sub(r"^(?:PC|Web|H5|APP)\s+(?=" + re.escape(menu) + ")", "", topic, flags=re.IGNORECASE)
    topic = re.sub(r"^" + re.escape(menu) + r"\s*[-·|｜/：:]\s*", "", topic)
    name = SUFFIX.sub("", topic)
    if not WORD.fullmatch(name) or name in (menu, stem) or NEGATIVE.search(name) or re.search("或|与|以及|契约", name):
        return None
    if not explicit and re.search(r"负责|待核对|已核对|资料|^把|策略分流|^查询$|^输入|详情$|^现场|^问题|^何时|(?:成功|失败|完成)后$", name):
        return None
    if not any((explicit, topic != title, name != topic, name.startswith(stem),
                scoped and len(name) <= 8 and menu not in name and ACTION.search(name))):
        return None
    if (scoped or name.startswith(stem)) and not re.search(
        "概述|总览|说明|注意事项|常见问题|操作规则|代码|接口|示例|规则|总结|限制|手册|复盘|依据|背景|页面办理|数据结构", name,
    ):
        return name


@dataclass
class Discovery:
    coverage: list = field(default_factory=list)
    changes: list = field(default_factory=list)


class ScenarioSources:
    """Build the chapter index once per run. Avoid rereading every chapter per graph."""

    def __init__(self, sources, menus):
        self.by_menu = defaultdict(list)
        self.flows = {}
        names = {name for menu in menus for name in (menu, menu_stem(menu)) if len(name) >= 2}
        self.texts = {}
        if not names:
            return
        # A short module stem is only a recall signal, never evidence of ownership.
        for pair, (doc, chapter) in sources.items():
            title = clean(chapter.name)
            scope = doc.name + " " + title
            matches = {name for name in names if name in scope}
            body = chapter.content[:MAX_TEXT]
            if ("→" in body or "->" in body) and "|" in body:
                matches.update(name for name in names if name in body)
            if matches:
                self.texts[pair] = doc, chapter, title
                for name in matches:
                    self.by_menu[name].append(pair)

    def discover(self, graph):
        menu = graph.menu.label
        stem = menu_stem(menu)
        result = Discovery()
        pages = [self.texts[key] for key in sorted(self.by_menu.get(stem, ()))]
        actions = {}
        table_docs = set()
        hints = set()
        for step in graph.steps:
            hints.update(action_list(step.label))
        for module in graph.modules:
            hints.update(ref.label for ref in module.prototype_refs if ref.binding_id and WORD.fullmatch(ref.label))

        def register(name, doc, chapter, raw):
            short = name.removeprefix(stem) if len(name.removeprefix(stem)) >= 2 else name
            if WORD.fullmatch(short) and "或" not in short and short not in actions and len(actions) < MAX_TOPICS:
                start = chapter.content.find(raw)
                if start >= 0 and len(raw) <= 2000:
                    actions[short] = (name, passage(doc, chapter, start, raw))

        for doc, chapter, title in pages:
            text = chapter.content[:MAX_TEXT]
            if re.search(r"接口反查|字段反查|图谱资料补充", doc.name):
                continue
            if menu in text and "|" in text:
                for name, row in action_rows(text, menu, stem):
                    register(name, doc, chapter, row)
                    table_docs.add(doc.id)
            if menu in doc.name or menu in title:
                for line in text.splitlines():
                    if not line.startswith(("|", "#")) and len(line) < 240:
                        hints.update(action_list(line))
        for doc, chapter, title in pages:
            scoped = menu in doc.name or menu in title or doc.id in table_docs
            name = heading_name(title, menu, stem, scoped)
            if name and (scoped or name.startswith(stem) and (stem in doc.name or name in hints)):
                register(name, doc, chapter, chapter.name)
            for hint in sorted(hints):
                if (stem + hint in title or scoped and title.startswith(hint)) and hint not in actions:
                    register(hint, doc, chapter, chapter.name)

        if not actions:
            return result
        workflows = defaultdict(list)
        for doc, chapter, title in pages:
            # The first action in a question owns it. Later actions often occur
            # in comparisons ("...后还要做退款吗") and must not borrow its steps.
            offsets = [(title.index(short), -len(short), short) for short in actions if short in title]
            if not offsets:
                continue
            offset, _, short = min(offsets)
            direct = stem + short in title or menu in title
            if not direct and not (doc.id in table_docs or menu in doc.name or (stem in doc.name and short in hints)):
                continue
            if offset > 14 or re.search(r"代码|开发契约|复盘|示例|测试|架构|取消|撤销", title[:offset]):
                continue
            if sum(title.count(token) for token in ("、", "与", "及")) >= 2 or (
                len(offsets) > 1 and "、" in title and title == doc.name
            ):
                continue
            if chapter.id not in self.flows:
                self.flows[chapter.id] = read_flow(doc, chapter)
            flow = self.flows[chapter.id]
            if len(flow.steps) >= 2:
                workflows[short].append((doc.id in table_docs, flow.priority, direct, len(flow.steps), chapter.id, flow))

        def identity(label):
            return scene_label(SUFFIX.sub("", label)).removeprefix(scene_label(stem))

        existing = {identity(scene.label): scene for scene in graph.scenarios}
        remaining = MAX_GRAPH_SCENARIOS - len(graph.scenarios)
        nodes = 120 - len(graph.steps)
        links = 240 - len(graph.transitions)
        for short, (name, anchor) in actions.items():
            label = stem + short if stem != menu and (len(short) == 2 or any(stem + short in title for _, _, title in pages)) else name
            current = existing.get(identity(label))
            matches = workflows[short]
            state = "missing"
            if current:
                state = "covered" if len(current.main_path) >= 2 else "partial"
            elif any(short in step.label for step in graph.steps):
                state = "partial"
            row = {"label": label, "state": state, "section": str(anchor.section_revision_id),
                   "document": str(anchor.document_revision_id), "reason": "", "ready": False}
            result.coverage.append(row)
            if current:
                if state == "partial":
                    row["reason"] = "已有同名场景，仅一个主步骤，需核对原流程"
                continue
            if not matches:
                row["reason"] = "缺少可确认顺序的独立步骤"
                continue
            best = max(matches)
            flow = best[-1]
            if any(other[:4] == best[:4] and [step.label for step in other[-1].steps] !=
                   [step.label for step in flow.steps] for other in matches if other is not best):
                row["reason"] = "存在不同的步骤说明，需核对适用范围"
                continue
            outline = [*flow.steps, *flow.branches]
            edges = len(outline) - 1 + sum(item.resume_at is not None for item in flow.branches)
            if not remaining or len(outline) > nodes or edges > links:
                row["reason"] = "图谱容量不足，请分批或拆分模块"
                continue
            result.changes.append(GraphScenarioChange(kind="scenario", source=anchor, scene=ScenarioOutline(
                label=label, applicability=f"{menu} · {label}", steps=outline,
            )))
            row["steps"] = len(outline)
            row["detail"] = str(flow.steps[0].source.section_revision_id)
            row["source_doc"] = str(flow.steps[0].source.document_revision_id)
            row["ready"] = True
            remaining -= 1
            nodes -= len(outline)
            links -= edges
        return result


# Only explicit, positive mutations on the exact proposed action are eligible.
WRITE = re.compile(
    r"(?:^|[，,、]|并|再|随后|然后|系统|后台)(?P<verb>生成|创建|新增|保存|记录|写入|回写|更新|扣减|扣除|扣)"
    r"(?P<object>[\w]{0,16}?(?:流水|余额|记录|申请|订单|账单|单据|账户|工单|快照))(?=$|[，,、。]|并|后)"
)


def scene_writes(step):
    if step.label not in step.action or NEGATIVE.search(step.label) or re.search("如果|可能|预览|查看|查询|[？?]", step.label):
        return
    for match in WRITE.finditer(step.label):
        verb, label = match.groups()
        if re.search(r"未|不|是否|验证|检查|核对", label):
            continue
        if verb in ("生成", "创建", "新增", "记录") or verb in ("保存", "写入") and label.endswith(("流水", "记录", "快照")):
            yield label, "create"
        elif verb in ("更新", "回写") or verb.startswith("扣") and label.endswith("余额"):
            yield label, "update"


def related_changes(evolution, s, actor, pid, aid, base, parents, menus):
    """Dependent changes use the same exact, verified passage as their new step."""
    from .business_graph_contracts import MAX_GRAPH_DATA_OBJECTS, MAX_GRAPH_EFFECTS
    from .graph_evolution_contracts import GraphChange, GraphImpactChange, ImpactOutline
    from .graph_evolution_projection import describe_change, describe_structure, project
    from .models import Revision

    graph = project(base, parents)
    scenes = {row.key: row for row in graph.scenarios}
    steps = {row.key: row for row in graph.steps}
    writes = min(MAX_GRAPH_DATA_OBJECTS - len(base.data_objects), MAX_GRAPH_EFFECTS - len(base.effects))
    impacts = 24 - len(base.impacts)
    selection = None
    for parent in parents:
        scene = scenes[parent.published_scenario_key]
        for key, draft in zip(scene.step_keys, parent.change.scene.steps, strict=True):
            step = steps[key]
            proof = draft.source
            section = s.get(Revision, str(proof.section_revision_id))
            document = s.get(Revision, str(proof.document_revision_id))
            target = {"scenario_key": scene.key, "step_key": key, "source": proof}
            for label, operation in dict.fromkeys(scene_writes(step)):
                if writes <= 0:
                    break
                change = GraphChange(kind="effect", label=label, operation=operation, **target)
                group = describe_change(graph, change, step, section, document)
                group.depends_on = [parent.id]
                writes -= 1
                yield group
            if (impacts <= 0 or step.label not in proof.quote or NEGATIVE.search(step.label)
                    or not (handoff := re.search(r"交由|交接给|移交给|同步到|通知给|传给", step.label))):
                continue
            destination = step.label[handoff.end():].strip("「」 ")
            matches = [(other, target_scene) for other in menus.values() if other.graph_key != graph.graph_key
                       and destination.startswith(other.menu.label) for target_scene in other.scenarios
                       if len(other.scenarios) == 1 or target_scene.label in destination]
            if len(matches) != 1:
                continue
            other, target_scene = matches[0]
            change = GraphImpactChange(kind="impact", **target, impact=ImpactOutline(
                kind="handoff", label=step.label, target_graph_key=other.graph_key, target_scenario_key=target_scene.key,
            ))
            if selection is None:
                selection = evolution.graphs._selected_graphs(s, actor, pid, None, aid)
            downstream = evolution._downstream_label(s, actor, pid, selection, change)
            if downstream:
                group = describe_structure(graph, graph.graph_key, change, section, document, [], downstream)
                group.depends_on = [parent.id]
                impacts -= 1
                yield group
