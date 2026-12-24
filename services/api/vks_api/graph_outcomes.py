"""Match documented results to an existing action. Never infer a write from a lookup."""

import re
from collections import defaultdict

from .graph_evolution_contracts import GraphChange, GraphImpactChange, ImpactOutline
from .graph_scenario_discovery import passage

TASK = re.compile(r"(?:任务|请求|批次|进度|结果文件|回执|申请单)$")
MUTATION = re.compile(r"导入|提交|入账|退款|结转|罚没|抵扣|作废|核销|支付|创建|生成|登记|扣款|保存|撤销|删除|审批")
WRITE = re.compile(r"(?:创建|建立|新增|生成|写入|保存|写回的|事务写|另写)(?P<items>[\u4e00-\u9fff、]{2,64})")
OBJECT = re.compile(r"[\u4e00-\u9fff]{0,10}(?:记录|流水|明细|账单|订单|凭证|账户|快照|收据|欠款账|关联|源行|工单|单据|台账|余额)")
NEGATIVE = re.compile(r"不(?:再|会|能|得|需|应|生成|创建|保存|写|建)|未(?:能|写|创建|生成|保存)|无需|没有|禁止|示例|假设|可能|建议|待确认|是否|失败|异常|[？?]")
CONDITION = re.compile(r'只有[“「]?([^”」。，；]{2,80})[”」]?才|(?:当(?!前|日|月|年|期)|若|如果)([^，。；]{2,80})[，,]|([^，。；]{2,35})时[，,]')
MESSAGE = re.compile(r"^\s*([\w-]+?)-+>>?\+?[\w-]+\s*[：:]\s*(.+)$")
LIMIT = 48000


def aliases(menu):
    short = re.sub(r"(?:收费项|业务管理|办理页面|管理页面)$", "", menu)
    return {menu, short} if len(short) >= 3 else {menu}


def action_step(steps, effects, objects):
    """Only a unique execution step may receive new effects."""
    jobs = {row.step_key for row in effects if row.operation != "read" and TASK.search(objects[row.object_key])}
    if jobs:
        return next(iter(jobs)) if len(jobs) == 1 else None
    actions = [row.key for row in steps if MUTATION.search(row.label)
               and not re.search(r"查询|查看|下载|检查|预览|核对|失败|是否", row.label)]
    return actions[0] if len(actions) == 1 else None


def statements(text, menu):
    """Yield exact ranges, retaining the subject and the enclosing sequence conditions."""
    names = aliases(menu)
    participants = {}
    stack = []
    diagram = False
    heading = False
    for line in re.finditer(r"[^\r\n]+", text):
        raw = line[0].strip()
        offset = line.start() + len(line[0]) - len(line[0].lstrip())
        if raw.startswith("#"):
            heading = any(name in raw for name in names)
        if raw == "sequenceDiagram":
            diagram = True
            participants.clear()
            stack.clear()
            continue
        if raw.startswith(("```", "~~~")):
            diagram = False
            continue
        if diagram:
            if p := re.match(r"(?:participant|actor) (\w+) as (.*)", raw):
                participants[p[1]] = p[2]
            elif raw.startswith(("alt ", "opt ", "loop ", "par ")):
                stack.append((raw.split(" ", 1)[1], offset))
            elif raw.startswith("else ") and stack:
                stack[-1] = (raw[5:], offset)
            elif raw == "end" and stack:
                stack.pop()
            elif m := MESSAGE.match(raw):
                owner = participants.get(m[1], "")
                if not any(name in owner for name in names):
                    continue
                start = stack[0][1] if stack else offset
                condition = "且".join(name for name, _ in stack) or None
                if len(stack) <= 2 and offset + len(raw) - start <= 1200 and not NEGATIVE.search(condition or ""):
                    yield start, text[start:offset + len(raw)], m[2], condition
            continue
        if raw.startswith(("#", ">", "|")):
            continue
        for item in re.finditer(r"[^。；;]+", raw):
            sentence = item[0].strip()
            explicit = menu in sentence[:36] and not re.search(r"查|进入|打开|回到|前往|跳转", sentence.split(menu, 1)[0])
            if not explicit and menu in sentence:
                continue
            if not explicit and not heading:
                continue
            if not explicit and re.search(r"(?:已|未)收清", sentence) and not any(n in sentence for n in names):
                continue
            if not 3 <= len(sentence) <= 300 or re.search(r"\[|\]|链接|历史版本|旧版|例如|原实现|此前|查到|对照|再查", sentence):
                continue
            condition = next((part for part in match.groups() if part), None) if (match := CONDITION.search(sentence)) else None
            if not explicit and not re.search(r"导入后|提交后|当前组装|系统|后台|服务端|实收|失败时", sentence):
                continue
            if condition and re.search(r"创建|保存|生成|写入|更新|新增", condition):
                continue
            if not condition and re.search(r"若|如果|仅当|才|或许|时[，,]", sentence):
                continue
            yield offset + item.start() + item[0].index(sentence), sentence, sentence, condition


def canonical_object(label):
    return re.sub(r"^(?:正式|原|历史)(?=账单|订单|缴费记录)", "", label)


def writes(body):
    if NEGATIVE.search(body) or "仍可" in body:
        return
    # A later clause may describe another feature, or merely a lookup.
    for match in WRITE.finditer(re.split("[，,]以及|而非", body, 1)[0]):
        for label in re.split(r"[、和及与]", match["items"]):
            if (not OBJECT.fullmatch(label) or label in ("记录", "关联", "余额")
                    or re.search(r"核对|查询|检查|重复|已有|查看|或|根据|仅|相关|原有|的|后|并|再|回读|应当|需要|是否|到|扣减|写入|返回", label)):
                continue
            yield label


def matches_effect(change):
    # Also used when a stored preview is selected for saving. The source range,
    # step and original graph are rechecked separately by the evolution service.
    if change.operation != "create" or change.after != change.label or change.field or change.before or change.timing:
        return False
    proof = change.source.quote
    line = proof.splitlines()[-1]
    body = match[2] if (match := MESSAGE.match(line)) else line
    return (not change.condition or change.condition in proof or all(part in proof for part in change.condition.split("且"))) and change.label in writes(body)


def _menu_matcher(labels):
    prefixes = {label: min(aliases(label), key=len) for label in labels if len(label) >= 2}
    if len(prefixes) < 16:
        return lambda text: (label for label, prefix in prefixes.items() if prefix in text)

    # One scan for possible starts. Look ahead without consuming the second
    # character: adjacent matches may overlap. Verify the full prefix for
    # every candidate and retain all labels sharing the same alias.
    grouped = defaultdict(list)
    for label, prefix in prefixes.items():
        grouped[prefix[:2]].append((label, prefix))
    first, second = (re.escape("".join(sorted({key[i] for key in grouped}))) for i in (0, 1))
    pattern = re.compile(f"[{first}](?=[{second}])")

    def matches(text):
        starts = {text[m.start():m.start() + 2] for m in pattern.finditer(text)}
        for start in starts:
            for label, prefix in grouped.get(start, ()):
                if prefix in text:
                    yield label

    return matches


class OutcomeSources:
    def __init__(self, sources, labels, *, include_hints=True):
        self.by_menu = defaultdict(list)
        self.limited = set()
        self.sections = {}
        self.by_document = defaultdict(list)
        # All aliases are prefixes of the menu. The shortest therefore
        # matches the same sections as testing every alias independently.
        match_labels = _menu_matcher(labels)
        code = re.compile(r"(?<![a-zA-Z0-9_])[A-Za-z][a-zA-Z0-9_]{2,80}(?:ServiceImpl|Job|Controller|Mapper|Service)(?![a-zA-Z0-9_])")
        for (did, sid), (doc, section) in sources.items():
            self.sections[did, sid] = doc.name, section.name
            content = section.content
            text = content[:LIMIT]
            context = section.name + "\n" + text
            if include_hints:
                for line in text.splitlines():
                    if hints := code.findall(line):
                        self.by_document[did].append((line, hints))
            for label in match_labels(context):
                if len(content) > LIMIT:
                    self.limited.add(label)
                self.by_menu[label].append((doc, section, text))

    def hints(self, menu, references):
        # A large manual can mention dozens of unrelated classes. Prefer lines
        # naming this operation or the exact footnotes cited in its evidence.
        scores = {}
        names = aliases(menu)
        cited = {str(ref.document_revision_id) for ref in references}
        for doc, section, text in self.by_menu[menu]:
            if doc.id not in cited:
                continue
            notes = set(re.findall(r"\[[A-Z]\d{1,3}\]", text)) if any(name in section.name for name in names) else set()
            for line, hints in self.by_document[doc.id]:
                score = int(any(name in line for name in names)) * 2 + int(any(note in line for note in notes))
                if score:
                    for hint in hints:
                        scores[hint] = max(score, scores.get(hint, 0))
        return sorted(scores, key=lambda hint: (-scores[hint], hint))[:8]

    def changes(self, menu, scene_key, steps, effects, objects, *, transitions=(), destinations=()):
        step = action_step(steps, effects, objects)
        if not step:
            return []
        existing = defaultdict(set)
        for row in effects:
            if row.step_key == step and row.operation == "create":
                existing[canonical_object(objects[row.object_key])].add(row.condition)
        branches = {(edge.condition, edge.outcome) for edge in transitions if edge.from_step == step}
        extensions = {}
        proposed = {}
        for doc, section, text in self.by_menu[menu]:
            for start, quote, body, condition in statements(text, menu):
                if condition and len(condition) > 140:
                    continue
                source = passage(doc, section, start, quote)
                # A documented exception is an alternate outcome, never a positive write.
                alternate = re.fullmatch(
                    r"(?:[^，。]{0,30}?(?:若|当(?!前)|如果))?([^，。]{1,32}(?:失败|超时|为零|为0|实收账))(?:时)?[，,]?"
                    r"((?:仍可保存|不生成|不创建|返回|终止|转入|保留|记录)[^。]{2,90})", body)
                if alternate and not re.search(r"可能|建议|是否|不允许|不得|无需|[？?]", body):
                    guard, outcome = alternate.groups()
                    if (guard, outcome) not in branches:
                        extensions[guard, outcome] = GraphChange(kind="branch", step_key=step, scenario_key=scene_key,
                            source=source, condition=guard, label=outcome, terminates=True)
                    continue
                handoff = re.search(r"(?:交由|移交给|同步到|交接给|传给)「?([^，,。]{2,60})", body)
                if handoff and not NEGATIVE.search(body):
                    matches = [(key, title, target) for key, title, target in destinations
                               if handoff[1].startswith(title) and title != menu]
                    if len(matches) == 1:
                        key, title, target = matches[0]
                        extensions[key, target] = GraphImpactChange(kind="impact", step_key=step,
                            scenario_key=scene_key, source=source, impact=ImpactOutline(kind="handoff", label=title,
                            target_graph_key=key, target_scenario_key=target, condition=condition))
                for label in writes(body):
                    if canonical_object(label) in existing and (not condition or condition in existing[canonical_object(label)]):
                        continue
                    change = GraphChange(kind="effect", step_key=step, scenario_key=scene_key,
                                         source=source, label=label, after=label,
                                         operation="create", condition=condition)
                    proposed.setdefault((canonical_object(label), condition), change)
        # Drop only generic summaries. Each distinct guard is a separate documented path.
        guarded = {key for key, condition in proposed if condition}
        return [item for (key, condition), item in proposed.items() if condition or key not in guarded] + list(extensions.values())


def existing_outcomes(graph, corpus, menus):
    objects = {obj.key: obj.label for obj in graph.data_objects}
    candidates = []
    for scene in graph.scenarios:
        steps = [step for step in graph.steps if step.key in scene.main_path]
        effects = [row for row in graph.effects if row.step_key in scene.main_path]
        if action_step(steps, effects, objects):
            candidates.append((scene, steps, effects))
    if len(candidates) != 1:
        return []
    scene, steps, effects = candidates[0]
    destinations = [(key, other.menu.label, target.key) for key, other in menus.items()
                    if key != graph.graph_key for target in other.scenarios]
    return corpus.changes(graph.menu.label, scene.key, steps, effects, objects,
                          transitions=graph.transitions, destinations=destinations)
