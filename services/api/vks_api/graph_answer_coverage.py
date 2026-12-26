"""Bind each requested operation and measurement to original propositions.

These are conservative checks on a model judgment. A fact label never supplies
a missing value or an operation, and a measurement cannot migrate across clauses.
"""

import re
from dataclasses import dataclass
from datetime import date, time
from typing import Literal

from ._graph_timing import (
    TIME_NAME,
    WHEN,
    Timing,
    rule_binding,
    split_event,
    time_binding,
    timing_questions,
    with_condition,
)
from .graph_gap_rules import _ACTION, _PROCEDURE, _VERBS, Evidence, classify, conflicts_with_quotes, sentences

# A quantity noun in a method question is the object of the operation. Only
# explicit value requests (or standalone metric questions) require a number.
_UNIT = r"毫秒|分钟|小时|工作日|个月|万元|秒|分|天|日|周|月|年|元|角|次|项|个|条|张|份|笔|组|例|套|件|页|人|%|[a-z]+"
_NUMBER = r"(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万亿]+)"
_VALUE = re.compile(rf"(?P<number>{_NUMBER})(?P<unit>{_UNIT})?")
_ASK = re.compile(rf"(?:多少|几(?={_UNIT}))(?P<unit>{_UNIT})?")
_METRIC = re.compile(r"数量|总数|合计|通过率")
_DIMENSION = re.compile(r"间隔|耗时|时长|通过率|成功率|失败率|占比|频率")
_CONNECTOR = re.compile(r"[,、:|]|(?:并且|然后|并|再)(?=.{2,})")
_PART = re.compile(r"[,;、]|(?:以及|并且|和|及|并)(?=如何|怎么|怎样|何时|什么时候|什么时间|多少)")
_GENERIC = re.compile(
    r"如何|怎样|怎么|何时|什么|是否|哪些|多少|处理(?:方式|流程)?|步骤|具体|需要|可以|最多|至少|一共|总共|通过了|操作"
)
_WORD = re.compile(r"[a-z][a-z0-9_]*|[\u3400-\u9fff]+")


def _normalize(text):
    return text.replace("每隔", "间隔").replace("每次相隔", "间隔").replace("用时", "耗时")


def _anchors(text):
    """Use lexical anchors from the requested subject, excluding question syntax."""
    result = set()
    for word in _WORD.findall(_GENERIC.sub(" ", text)):
        if word.isascii():
            result.add(word)
        else:
            result.update(word[i : i + 2] for i in range(len(word) - 1))
    return result


def _related(subject, text):
    anchors = _anchors(subject)
    if not anchors or anchors.intersection(_anchors(text)):
        return True
    # An abbreviation may expand inside a single proposition. Match the
    # requested characters in order and bound the gaps between them.
    compact = _GENERIC.sub("", subject)
    if not 2 <= len(compact) <= 12:
        return False
    return any(_expanded(compact, word) for word in _WORD.findall(text))


def _expanded(compact, word):
    start = word.find(compact[0])
    while start != -1:
        pos = start
        for char in compact[1:]:
            pos = word.find(char, pos + 1, pos + 4)
            if pos < 0:
                break
        else:
            return True
        start = word.find(compact[0], start + 1)
    return False


def _measurements(text):
    for match in _VALUE.finditer(text):
        if match["unit"] or match["number"][0].isdigit():
            yield match["number"], match["unit"] or ""


def _measure_matches(subject, unit, text):
    previous = ""
    dimension = _DIMENSION.search(subject)
    for clause in _CONNECTOR.split(text):
        for _, found in _measurements(clause):
            if unit and found != unit:
                continue
            # A bare value may continue the immediately preceding subject.
            # Never use the subject of a different quantified clause.
            context = clause
            if not _anchors(_VALUE.sub("", clause)) and not any(_measurements(previous)):
                context = previous + " " + clause
            if dimension:
                # Time and rate dimensions can share a unit and a subject.
                # Neither alone identifies the requested value.
                if dimension[0] not in context:
                    continue
                if not _related(subject[: dimension.start()].rstrip("的"), context):
                    continue
            if _related(subject, context):
                return True
        previous = clause
    return False


_EVENT = re.compile(r"^(.+?)(之后|之前|后|前|(?<![超延耗计])时(?![间限候后前时])|期间)")
_FORMULA = re.compile(r"[=+*/−]|减去|加上|乘以|除以")


def _same_event(scope, text):
    """Reject explicit mismatches, without requiring repetition of implicit context."""
    expected = _EVENT.match(scope)
    stated = _EVENT.match(text)
    if not expected or not stated:
        return True
    if expected[2].endswith("前") != stated[2].endswith("前"):
        return False
    # A shared result alone does not identify the preceding business event.
    left, right = expected[1], stated[1]
    if left[-2:] == right[-2:] and left.endswith(("成功", "失败", "完成", "通过", "拒绝")):
        left, right = left[:-2], right[:-2]
        return not left or not right or _related(left, right)
    return _related(left[-2:], right) or _related(right[-2:], left)


def _method_matches(subject, text):
    if match := _ACTION.match(subject):
        # Matching the verb alone must not license a different business object.
        obj = subject[len(match["verb"]) :]
        if _anchors(obj):
            verb = match["verb"]
            # Retain the head noun when matching a qualified object. A
            # shared modifier (e.g. historical) cannot identify an object.
            verb_hit = _related(verb, text) or len(verb) > 1 and verb[-1] in text
            if not verb_hit:
                return False
            if obj in text or any(_expanded(obj, word) for word in _WORD.findall(text)):
                return True
            # A short document name can expand to a qualified record name.
            if obj.endswith("单") and len(obj) > 1:
                return _expanded(obj[:-1] + "记录", text)
            return False
    return _related(subject, text)


@dataclass(frozen=True)
class Requirement:
    kind: Literal["method", "measure", "business", "timing"]
    subject: str
    unit: str = ""
    scope: str = ""
    action: str = ""
    deployment: str = ""

    def matches(self, text: str, fact: Evidence) -> bool:
        if self.kind == "timing":
            return _timings_covered([self], (), list(_clauses([text])))
        if not _same_event(self.scope, text):
            return False
        if self.kind == "measure":
            return _measure_matches(self.subject, self.unit, text)
        if self.kind == "method":
            return (fact.operation or bool(_FORMULA.search(text))) and _method_matches(self.subject, text)
        return fact.business and _related(self.subject, text)


def _timing_requirements(line):
    if not WHEN.search(line):
        return
    deployment = context = ""
    if request := _QUESTION_SCOPE.match(line):
        deployment = request[1]
        line = line[request.end():].lstrip(":")
    # Keep enumerated objects under their shared timing predicate without
    # joining independent questions or altering method and metric parsing.
    if "、" in line and len(WHEN.findall(line)) == 1:
        line = line.replace("、", "和")
    for part in _PART.split(line):
        for timing in timing_questions(part, context):
            yield Requirement("timing", timing.subject, scope=timing.trigger, action=timing.action, deployment=deployment)
        context = part


def requirements(question):
    parts = []
    for line in sentences(question, include_questions=True):
        yield from _timing_requirements(line)
        parts.extend(_normalize(part) for part in _PART.split(line) if part)
    context = ""
    for part in parts:
        method = _PROCEDURE.search(part)
        asks = list(_ASK.finditer(part))
        if method and method[0] != "何时":
            action = part[method.end() : asks[0].start() if asks else None]
            scope = part[: method.start()] or context
            subject = action if _anchors(action) else scope
            yield Requirement("method", subject, scope=scope)
        for i, ask in enumerate(asks):
            after = part[ask.end() : asks[i + 1].start() if i + 1 < len(asks) else None]
            before = part[asks[i - 1].end() if i else 0 : ask.start()]
            # Separate a temporal condition from the metric being requested.
            before = re.split(r"(?:之后|以后|后|之前|以前|前)", before)[-1] or before
            subject = after if _anchors(after) else before
            unit = ask["unit"] or ("%" if re.search(r"率|占比", subject) else "")
            yield Requirement("measure", subject, unit, scope=part)
        if not method and not asks and _METRIC.search(part):
            yield Requirement("measure", part if "率" in part else _METRIC.sub("", part), "%" if "率" in part else "")
        context = part


# Facets explicitly requested in an enumerated specification. Keep the
# vocabulary independent of individual workflows and source identifiers.
_FACETS = {
    "fields": re.compile(r"字段|参数|属性"),
    "interface": re.compile(r"接口|端点|调用方式"),
    "failure": re.compile(r"(?:失败|异常|错误)(?:时的?|的)?(?:处置|处理|恢复|分支|策略|流程|响应)"),
}
_LIST = re.compile(r"[,、]|以及|及|和|与")
_SPEC = re.compile(r"(?P<objects>.+?)的(?:具体|相关|必要|所需)?(?P<details>.+)")
_IDENTIFIER = re.compile(r"(?<![A-Za-z])[a-z]+(?:[A-Z][A-Za-z0-9]*|_[a-z0-9_]+)")
_CALL = re.compile(r"(?i)\b(?:get|post|put|delete|patch)\s+/|/[a-z][\w/-]+|[a-z_]+\(|接口|调用|请求|回调")
_EXCEPTION = re.compile(r"失败|异常|错误|不符|缺失|为空|无效|失效|超时|不通过|不满足|未匹配|拒绝")
_DISPOSITION = re.compile(
    r"停止|终止|拒绝|阻断|返回|重试|重选|刷新|回滚|跳过|提示|转入|记录|抛出|补偿|告警|中止|取消|拦截"
)
_REPORT = re.compile(r"(?:覆盖|测试|用例|抽查|样本|实测|回归|核对进度|统计结果)")


def specification_covered(question, quotes):
    """Match requested objects and dimensions across substantive propositions."""
    from .graph_source_text import cells_of, heading, metadata, statements

    normalized = ",".join(sentences(question, include_questions=True))
    spec = _SPEC.fullmatch(normalized)
    details = spec["details"] if spec else normalized
    facets = {name for name, pattern in _FACETS.items() if pattern.search(details)}
    if len(facets) < 2 or not _LIST.search(details):
        return True
    subjects = []
    if spec:
        # A shared trailing action qualifies the list, not just its last object.
        objects = re.sub(r"(?:复核|核对|检查|验证|校验|处理|查询|审批|审核|操作|管理)$", "", spec["objects"])
        subjects = [part for part in _LIST.split(objects) if _anchors(part)]
    # Shared suffixes do not identify an object (e.g. two different accounts).
    heads = {subject: subject if subject.isascii() or sum(
        other.endswith(subject[-2:]) for other in subjects
    ) > 1 else subject[-2:] for subject in set(subjects)}
    remaining = set(heads)
    for quote in quotes:
        for line in quote.splitlines():
            if metadata(line) or heading(line) or _REPORT.search(line.split("。", 1)[0]):
                continue
            cells = cells_of(line)
            topic = cells[0].strip().casefold() if len(cells) > 1 else ""
            for part in statements(line):
                if not part.strip() or _REPORT.search(part):
                    continue
                content = _normalize(part.casefold())
                identifier = bool(_IDENTIFIER.search(part))
                if not (
                    identifier
                    or classify(part).operation
                    or _CALL.search(part)
                    or _DISPOSITION.search(part)
                    or re.search(r"字段|参数|属性|取值|必填|非空", content)
                ):
                    continue
                # Match the head of each enumerated object. A shared prefix
                # such as a tier name does not establish the requested object.
                # A parameter read from another object does not, by itself,
                # document that object's validation. Prefer a matching row topic.
                scope = topic if topic and any(head in topic for head in heads.values()) else content
                for subject, head in heads.items():
                    if head in scope:
                        remaining.discard(subject)
                if identifier or re.search(r"(?:字段|参数|属性).{1,18}(?:为|含|是|取|填|[:：])|必填项", content):
                    facets.discard("fields")
                if _CALL.search(part) and (identifier or re.search(r"/[a-z]|[a-z_]{2,}\(|接口.{2,}", content)):
                    facets.discard("interface")
                if (event := _EXCEPTION.search(part)) and _DISPOSITION.search(part, event.end()):
                    facets.discard("failure")
    return not facets and not remaining


# Topic-style questions can describe a recovery procedure without naming
# the verbs used by an implementation. Match the event and the operation,
# keeping the business object separate from generic system terminology.
_FAILURE = re.compile(r"异常|失败|故障|超时|出错|报错|排障|中断")
_VERIFY = re.compile(r"回查|回读|复查|核对|查验|重新查询|重新读取|核验|复核")
_LOOKUP_OBJECT = re.compile(r"记录|明细|状态|结果|回执|轨迹|日志|流水|编号|原单|详情|批次|进度|凭证|余额|历史")
_LOOKUP = re.compile(_VERIFY.pattern + r"|查询|读取|检查|检索")
_LOOKUP_STEP = re.compile(
    rf"(?:后|时)?(?:先|再|随后|立即)查(?:原|该|同一|本次|对应)(\w{{2,16}})(?:{_LOOKUP_OBJECT.pattern})"
)
_OPERATION_ONLY = re.compile(_VERBS + r"|处理|录入|编辑|删除|导入|导出|下载|审核|结转|转账|结算|入库|出库")
_SERVER = re.compile(r"服务端|后端|服务器")
_SERVER_ACTION = re.compile(r"提交|写入|落库|校验|回滚|更新|保存|删除|执行|查询|读取")
_NON_ACTION = re.compile(r"禁止|不能|不得|无需|不必|不支持|无法|尚未|待补|未执行|不允许|不需要|未能|不再|不要|[未不]$")


def _validation_subject(question):
    """Separate precondition checks from an explicit post-failure lookup."""
    spec = _SPEC.fullmatch(",".join(sentences(question, include_questions=True)))
    if not spec or not (check := re.search(r"(?:复核|核验|核对|查验|复查)$", spec["objects"])):
        return None
    objects = spec["objects"][:check.start()]
    details = spec["details"]
    if (_FAILURE.search(objects) or _VERIFY.search(objects) or _LOOKUP.search(details)
            or not _FACETS["failure"].search(details) or not _LIST.search(details)
            or not any(_FACETS[key].search(details) for key in ("fields", "interface"))):
        return None
    return objects if _anchors(_SERVER.sub("", objects)) else None


def _server_validation(objects, propositions):
    subject = _SERVER.sub("", objects)
    for text, fact in propositions:
        if not fact.business or _REPORT.search(text):
            continue
        for clause in re.split(r"[,:|]", text):
            if (_SERVER.search(clause) and _related(subject, clause) and not _NON_ACTION.search(clause)
                    and re.search(r"校验|检查|验证|核对|核验|查验|复核|重查|复查", clause)):
                return True
    return False


_INCIDENT = re.compile(_FAILURE.pattern + r"|无法(?:发送|提交|执行|保存|写入|读取)|未(?:恢复|完成|成功)")
_UNSAFE = re.compile(r"禁止|不得|无需|不必|不要|不能|尚未|未能|不支持|不允许|不应|未实现|待确认|改进建议|计划|不再")


def _same_record(text):
    return re.match(rf"^(?:原|该|同一|本次|对应)(?:{_LOOKUP_OBJECT.pattern})", text)


def _recovery_units(quote, subject):
    """Join only adjacent instructions in one literal citation, never across citations."""
    from .graph_source_text import non_fact

    previous = ""
    header = ""
    checklist = []
    for line in quote.splitlines():
        line = line.strip()
        if not line:
            previous = ""
            continue
        if checklist:
            number = re.match(r"^(\d+)[.、)]\s*(.+)", line)
            if (number and len(checklist) <= 16 and number[1] == str(len(checklist))
                    and not re.search(r"[?？|]", line) and not _UNSAFE.search(line)
                    and not _REPORT.search(line) and not non_fact(line)):
                item = number[2].strip("；;。")
                checklist.append(item)
                # The first numbered step can name the subject of the whole
                # procedure. A setting alone is not a post-failure lookup.
                if (_LOOKUP_OBJECT.search(item) and classify(item).business and (
                    _related(subject, item) or (
                        _related(subject, checklist[1])
                        and re.search(r"(?:是否|有无)(?:已|正常)?(?:创建|生成|写入|回写|保存|落库)", item)
                    )
                )):
                    yield checklist[0], item
                continue
            checklist = []
        if line.startswith("#"):
            previous = ""
            header = line if (_INCIDENT.search(line) and not re.search(r"[?？]|如何|为何|待补", line)
                              and not _REPORT.search(line) and not _UNSAFE.search(line)) else ""
            continue
        if non_fact(line) or "|" in line or re.search(r"[?？]", line):
            previous = header = ""
            continue
        if header and re.fullmatch(r"(?:建议|请|应)?(?:按以下顺序|依次)?(?:检查|核对|回查)[:：]", line):
            checklist, header = [header.lstrip("# ")], ""
            continue
        header = ""
        for match in re.finditer(r"[^。；;！？!?]+", line):
            raw = match[0]
            parts = list(sentences(raw))
            prior, previous = previous, ""
            if len(parts) != 1 or _REPORT.search(raw) or _UNSAFE.search(raw):
                continue
            part = parts[0]
            action = re.match(rf"^(?:请|应当|应|必须|先|再|随后|此时|需要|立即)*(?:{_LOOKUP.pattern})", part)
            if prior and action and _related(subject, prior) and classify(part).business:
                obj = part[action.end():]
                if (_LOOKUP_OBJECT.search(obj) and not _INCIDENT.search(obj)
                        and (_related(subject, obj) or _same_record(obj))):
                    yield prior, part
            if _INCIDENT.search(part) and not _LOOKUP.search(part) and not re.search(r"成功|已解决|已恢复", part):
                previous = part


def _recovery_coverage(question, propositions, quotes, topic, diagnostics):
    if not (_FAILURE.search(question) and _VERIFY.search(question)):
        return None
    subject = _GENERIC.sub("", _SERVER.sub("", _VERIFY.sub("", _FAILURE.sub("", question))))
    subject = re.sub(r"以及|[及与和、,的]", " ", subject)
    if not _anchors(subject):
        subject = topic if isinstance(topic, str) else ""
    if not _anchors(subject):
        if diagnostics is not None:
            diagnostics["missing_checks"] = ["business_subject"]
        return False
    backend = not _SERVER.search(question)
    recovery = any(pair for quote in quotes for pair in _recovery_units(quote, subject))
    for text, fact in propositions:
        if not fact.business or _REPORT.search(text) or not _related(subject.strip(), text):
            continue
        failure_seen = False
        for clause in re.split(r"[,、:|]", text):
            server = _SERVER.search(clause)
            if (server or "事务" in clause) and _related(subject, clause):
                operation = _SERVER_ACTION.search(clause)
                if (operation and not _NON_ACTION.search(clause[:operation.start()])) or (
                    server and "事务" in clause and not _NON_ACTION.search(clause)
                ):
                    backend = True
            # A failed lookup is not an instruction to look up the result.
            failure = _INCIDENT.search(clause)
            if failure:
                failure_seen = True
                event = clause[:failure.start()]
                clause = clause[failure.end():]
                # A short imperative must identify both the incident and
                # the original record locally, including the business object.
                if (step := _LOOKUP_STEP.fullmatch(clause)) and (
                    not _NON_ACTION.search(event) and not _UNSAFE.search(event)
                    and (not event or _OPERATION_ONLY.fullmatch(event) or _related(subject, event))
                    and _related(subject, step[1])
                ):
                    recovery = True
            if not failure_seen:
                continue
            for action in _LOOKUP.finditer(clause):
                before, after = clause[:action.start()], clause[action.end():]
                if _NON_ACTION.search(before) or _UNSAFE.search(before) or _INCIDENT.search(after):
                    continue
                if not (_related(subject, before + after) or _same_record(after)):
                    continue
                if _anchors(after) or _CALL.search(before):
                    recovery = True
    if diagnostics is not None and not (backend and recovery):
        diagnostics["missing_checks"] = [kind for kind, ok in (
            ("server_action", backend), ("failure_lookup", recovery)
        ) if not ok]
    return backend and recovery


def requirement_supported(need, propositions):
    if need.kind == "method" and need.subject in ("对齐", "对照", "核对", "复核"):
        # Bind each side of a comparison to an operation. Generic project
        # words and a bare mention of one side cannot establish the linkage.
        scope = re.sub(r"^(?:当前|本)(?:项目|环境)", "", need.scope)
        sides = [part for part in re.split(r"以及|和|与|及", scope) if _anchors(part)]
        if len(sides) >= 2:
            actions = [text for text, fact in propositions if fact.business and fact.operation
                       and not _REPORT.search(text) and not _NON_ACTION.search(text)]
            return all(any(_related(side, text) for text in actions) for side in sides) and any(
                re.search(r"同一|关联|对应|匹配|根据|按|通过|比对|对照|绑定|核对", text)
                and any(_related(side, text) for side in sides) for text in actions
            )
    return any(need.matches(text, fact) for text, fact in propositions)


def _english_statement(subject, quotes):
    """Check the full subject before whitespace normalization joins English tokens."""
    from .graph_source_text import fragments, non_fact

    statement = re.compile(
        r"(?:the\s+)?" + r"\s+".join(subject.split()) +
        r"\s+(?:(?:now|explicitly)\s+)*(?:is|are|was|were|requires?|uses?|replaces?|must|should)\s+"
        r"(?P<value>\w[^!?]*)", re.IGNORECASE,
    )
    for quote in quotes:
        for part in fragments(quote):
            if part.topic or non_fact(part.original):
                continue
            for sentence in re.split(r"\.\s+", part.original):
                match = statement.fullmatch(sentence.strip(" *.-"))
                if not match or not classify(sentence).business:
                    continue
                value = match["value"]
                if not re.search(r"\b(?:unknown|pending|unspecified|missing|unclear|unavailable|unconfirmed|"
                                 r"undetermined|unanswered|todo|tbd|not|"
                                 r"be (?:determined|confirmed|specified|decided|defined|announced))\b", value, re.IGNORECASE):
                    return True
    return False


def coverage_issue(question, quotes, *, topic=None, diagnostics=None, missing="", passages=(), quote_positions=None):
    if not specification_covered(question, quotes):
        return "specification"
    needs = list(requirements(question))
    propositions = [(_normalize(line), classify(line)) for q in quotes for line in sentences(q)]
    objects = _validation_subject(question)
    if objects and _SERVER.search(question) and not _server_validation(objects, propositions):
        return "server_validation"
    recovery = None if needs or objects else _recovery_coverage(question, propositions, quotes, topic, diagnostics)
    if recovery is False:
        return "recovery"
    if recovery is None and not needs:
        subject = question.strip().rstrip("?？").strip()
        if re.fullmatch(r"[a-zA-Z]+(?: +[a-zA-Z]+)+", subject):
            if not _english_statement(subject, quotes):
                return "requirement"
        else:
            needs = [Requirement("business", question)]
    if not all(requirement_supported(need, propositions) for need in needs if need.kind != "timing"):
        return "requirement"
    # Supporting material can supply a separate condition or exception. A
    # pure progress report may only contribute a requested measurement.
    if not all(
        classify(q).business
        or any(
            need.kind == "measure" and need.matches(_normalize(line), classify(line))
            for need in needs
            for line in sentences(q)
        )
        for q in quotes
    ):
        return "non_business"
    timings = [need for need in needs if need.kind == "timing"]
    scoped = list(_scope_needs(missing, timings))
    deployment, comparisons = _question_constraints(question, needs)
    if scoped or timings or deployment or comparisons:
        clauses = list(_clauses(quotes))
        unmet = set()
        scope_ok = _scope_covered(scoped, clauses, unmet)
        timing_ok = _timings_covered(timings, scoped, clauses, unmet)
        answers = _scoped_facts_supported(deployment, needs, clauses) and _comparisons_supported(comparisons, clauses)
        if not (scope_ok and timing_ok and answers) or (
            (passages or quote_positions is not None)
            and not _context_consistent(quotes, passages, scoped, timings, clauses, unmet, quote_positions, comparisons)
        ):
            if diagnostics is not None and unmet:
                # Only labels from the authorized gap, in the order requested.
                labels = dict.fromkeys(s.name for s in scoped if s in unmet and s.name)
                if labels:
                    diagnostics["missing_scope_requirements"] = list(labels)
                    diagnostics["missing_scope_indexes"] = [
                        i for i, need in _scope_positions(scoped) if need in unmet and need.name
                    ]
            return "scope_requirement" if scoped or deployment else "requirement"
    return None


def scope_labels(question, missing, indexes):
    """Reconstruct labels from the authorized question, never from stored model text."""
    timings = [need for need in requirements(question) if need.kind == "timing"]
    return list(dict.fromkeys(
        need.name for i, need in _scope_positions(_scope_needs(missing, timings)) if need.name and i in indexes
    ))


def covers(question, quotes):
    return coverage_issue(question, quotes) is None


def grounded_fact(fact, quote):
    """Do not permit a summary to change the polarity or invent a quantity."""
    return fact_issue(fact, quote) is None


# Match a complete calendar or clock value before looking for individual
# numbers. Month/day components cannot serve as amounts, flags or identifiers.
_FACT_VALUE = re.compile(
    r"(?P<date>(?<![0-9])(?:[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日|"
    r"[0-9]{4}(?P<sep>[-/])[0-9]{1,2}(?P=sep)[0-9]{1,2}(?=[0-9]{1,2}[:时]|[^0-9]|$)))"
    r"|(?P<clock>[0-9]{1,2}(?::[0-9]{2}:[0-9]{2}|时[0-9]{1,2}分[0-9]{1,2}秒)(?:\.\d+)?)"
    rf"|(?P<sign>[-+−]?){_VALUE.pattern}"
)
_FACT_IDENTIFIER = re.compile(r"(?:原单|订单|子单|申请|退款单|明细|交易|流水)?(?:尾号|编号|单号|序号|id)$")
_FIELD = re.compile(r"(?:[a-z_][a-z_0-9]*|[\u3400-\u9fff]+)=$")
_DIGITS = dict(zip("零一二三四五六七八九", "0123456789", strict=True))


def _fact_values(text):
    for line in sentences(text):
        for match in _FACT_VALUE.finditer(line):
            raw = match[0]
            if match["date"]:
                try:
                    day = date(*map(int, re.findall(r"[0-9]+", raw)))
                except ValueError:
                    yield "invalid_date", raw, ""
                else:
                    yield "date", day.isoformat(), ""
                continue
            if match["clock"]:
                clock, _, fraction = raw.partition(".")
                try:
                    parsed = time(*map(int, re.findall(r"[0-9]+", clock)))
                except ValueError:
                    yield "invalid_time", raw, ""
                else:
                    yield "time", parsed.isoformat(), fraction
                continue
            number, unit = match["number"], match["unit"] or ""
            if not unit and not number[0].isdigit():
                continue
            prefix = line[max(0, match.start() - 96):match.start()]
            field = _FIELD.search(prefix) or _FACT_IDENTIFIER.search(prefix)
            if field:
                yield "identifier", raw, field[0]
                continue
            # Only explicit decimal quantities may drop trailing zeroes.
            # Keep scale, signs, order numbers and unitless literals distinct.
            if unit in {"元", "万元", "角", "%", "秒", "毫秒", "分钟", "小时"} and "." in number:
                number = number.rstrip("0").rstrip(".")
            if unit in {"条", "笔", "项", "张", "份", "次", "个", "组", "例", "套", "件", "页", "人"}:
                number = _DIGITS.get(number, number)
            yield "quantity" if unit else "number", match["sign"] + number, unit


def fact_diagnostic(fact, quote):
    """Only return server-defined labels and positions, never model or source text."""
    if fact.strip() == quote:
        return {}
    if conflicts_with_quotes([fact], [quote]):
        return {"fact_issue": "polarity"}
    values = list(_fact_values(quote))
    known = set(values)
    for position, value in enumerate(_fact_values(fact), 1):
        if value not in known:
            kind, number, unit = value
            reason = "value"
            if kind == "identifier":
                reason = "identifier_or_field"
            elif kind == "quantity" and any(k == kind and n == number and u != unit for k, n, u in values):
                reason = "unit"
            return {"fact_issue": "measurement", "measurement_index": position,
                    "measurement_kind": kind, "measurement_mismatch": reason}
    return {}


def fact_issue(fact, quote):
    return fact_diagnostic(fact, quote).get("fact_issue")


_SCOPE_NOUN = re.compile(r"项目|租户|环境|实例|站点|部署")
_DEPLOYMENT = re.compile(rf"(?:本|该|当前|目标|指定|实际)({_SCOPE_NOUN.pattern})(?:实际)?(?:[中内](?=各|每))?的?")
# A request for a specific deployment is a constraint. An unspecified
# deployment in a source does not identify the one under review.
_REQUEST_SCOPE = re.compile(rf"(?:本|该|当前|目标|指定|实际|具体|特定)({_SCOPE_NOUN.pattern})(?:实际)?(?:[中内](?=各|每))?的?")
_QUESTION_SCOPE = re.compile(rf"^(?:请问)?(?:在|对于|针对|就)?{_REQUEST_SCOPE.pattern}")
# Remove only the reporting wrapper of an enumerated request. A condition
# embedded in a facet, such as an unconfirmed order, belongs to the facet.
_UNCOVERED = re.compile(
    r"^(?:尚未|仍未|暂未|还未|未)(?:提供|说明|给出)|"
    r"(?:(?:尚未|仍未|暂未|还未|未)(?:(?:纳入|覆盖|收录)(?:本|当前|现有)?(?:图谱|知识库|证据|文档|资料)*"
    r"|提供|明确|说明|给出|(?:逐项|逐一)?(?:验证|确认))|待确认|待核实|待验证)$"
)
_UNPROVEN = re.compile(
    r"未(?:提供|明确|说明|确定|给出|披露|确认|知|配置|设置|定)|尚缺|缺少|待(?:补|确认|定|核(?:实|查|验|对|$|(?=[,、]))|验证)|"
    r"无法(?:确定|确认)|不能证明|尚未|仅供参考|不详|暂无|不适用|是否|什么|如何|何时|示例|举例|"
    r"暂缺|待完善|参见|详见|另见|见附件|占位|tbd|todo|并非|并不适用|未生效|无关|不属于"
)
_QUALIFICATION = re.compile(
    r"尚不明确|未定义|未启用|已停用|已取消|后续取消|开发中|(?:仍|还|尚)?需(?:要)?(?:进一步)?(?:核实|确认|核对)|"
    r"除外|暂未|仅为假设|暂不|尚无|未落实|不生效|不确定|无效|不准确|不成立|旧版|旧规则|已废弃|例子|"
    r"若|如果|假如|假设|一旦|在[^,]{1,80}情况下|"
    rf"(?:^|,|(?:{_SCOPE_NOUN.pattern})(?:实际)?的?)当(?!天|日|月|年|前)"
)
_OBSERVATION = re.compile(r"本次|某次|单次|实测|样本|样例|仅供|日志|观测|观察到|暂定|待核对|仅为示意")
_FOREIGN = re.compile(r"(?:其他|其它|别的|不同|另一个?|外部)(?:客户|组织|公司|商户|单位|企业|机构)")
_RULE_ACTION = re.compile(r"(?:必须|允许|不得|禁止|不允许|需要|要求|应当|须|需|先|按|通过|仅限|仅可|只可).{2,}")
_RULE_NOTE = re.compile(
    r"不(?:确定|明确|清楚|详|明)|讨论|草案|草稿|拟定|尚在|尚需|有待|负责(?:维护|管理|更新|制定)|"
    r"(?:要求|应当|必须|还需|需要|需|待|尚待|须|先|正在)(?:进一步|另行|再次)?"
    r"(?:补充|确认|明确|确定|制定|编写|完善|讨论|核实|说明|维护|核对|审批|更新)(?:中|完毕)?$"
)
_ASSIGNMENT = re.compile(r"^(?:[:=]|为|是|采用|使用|设为|设置为|配置为|执行|指向|包括|包含|要求)+")
_ABSENT_VALUE = re.compile(
    r"(?:仍|尚|还|暂|均)?(?:未能?|未曾|没有|不曾)(?:实际|现场|正式)?"
    r"(?:执行|发生|验证|核对|检查|核实|测试|完成|进行|实施|操作|运行|验收|记录)(?:过|成功)?"
    r"|(?:一般|通用|常规)(?:规则|说明|描述|流程|要求)"
)
_RULE_NAME = re.compile(r"(.{2,})(?:规则|策略|条件)$")
_EVENT_RULE = re.compile(r"(触发|生成|生效)(?:规则|条件|策略)$")
_FACET_NAME = re.compile(r"(.{2,}?)(?:统计口径|口径|(?:触发|生成|生效)?(?:规则|条件|策略)|范围|方式)$")


_EDGE = "。；;！？!?\n\r"
_TRAILING = re.compile(r"[ \t*\x60]*(?:[。；;\n\r]|$)")
_LEADING = re.compile(r"\s*(?:>\s*)*(?:(?:[-*+] |\d+[.)、])\s*)?[*\x60 ]*")


def _whole_statement(passage, start, quote):
    # A matching substring can omit negation, a condition or a caveat.
    left = max(passage.rfind(c, 0, start) for c in _EDGE) + 1
    return _LEADING.fullmatch(passage, left, start) and (
        quote[-1] in _EDGE or _TRAILING.match(passage, start + len(quote))
    )


def _context_consistent(quotes, passages, scoped, timings, clauses, unmet, quote_positions, comparisons):
    """The caller has already bound the quotes. Context may veto but never supply proof."""
    if quote_positions is not None:
        if not isinstance(quote_positions, (tuple, list)) or len(quote_positions) != len(quotes):
            return False
        for quote, position in zip(quotes, quote_positions, strict=True):
            if not isinstance(position, (tuple, list)) or len(position) != 2:
                return False
            chapter, start = position
            if (type(chapter) is not int or not 0 <= chapter < len(passages)
                    or type(start) is not int or start < 0 or not quote):
                return False
            passage = passages[chapter]
            if passage[start:start + len(quote)] != quote or not _whole_statement(passage, start, quote):
                return False
    else:
        # A legacy quote without a binding must be safe at every occurrence.
        for passage in passages:
            for quote in quotes:
                start = passage.find(quote) if quote else -1
                while start != -1:
                    if not _whole_statement(passage, start, quote):
                        return False
                    start = passage.find(quote, start + 1)
    # An opposing assertion can be in an uncited, authorized chapter. Check
    # it only after the quotes independently satisfy every requirement.
    complete = clauses + list(_clauses(passages))
    scope_ok = _scope_covered(scoped, complete, unmet)
    timing_ok = _timings_covered(timings, scoped, complete, unmet)
    return scope_ok and timing_ok and _comparisons_supported(comparisons, complete)


def _clauses(quotes):
    """Scope continues only through clauses of a single source statement."""
    from .graph_source_text import fragments, non_fact

    for quote in quotes:
        for fragment in fragments(quote):
            # A trailing caveat qualifies the preceding assertion. Inspect the
            # whole sentence before yielding even its first comma-delimited part.
            if (fragment.topic or non_fact(fragment.original) or _OBSERVATION.search(fragment.normalized)
                    or _UNPROVEN.search(fragment.normalized) or _QUALIFICATION.search(fragment.normalized)):
                continue
            parts = re.split(r"[,、]", fragment.normalized)
            if any(_ABSENT_VALUE.fullmatch(part) for part in parts):
                continue
            scope = ""
            previous = ""
            for part in parts:
                if _SCOPE_NOUN.search(part):
                    label = _DEPLOYMENT.search(part)
                    previous = ""
                    if (not label or _SCOPE_NOUN.search(part, label.end())
                            or not re.fullmatch(r"(?:在|针对|对于|适用于|仅限|根据|按|而|且|并|仅)?", part[:label.start()])):
                        scope = None
                        continue
                    scope = label[1]
                    part = part[label.end():].lstrip(":")
                if scope is None:
                    continue
                if _UNPROVEN.search(part) or _REPORT.search(part) or _FOREIGN.search(part):
                    scope = None
                    continue
                if classify(part).business:
                    part = part.replace("的", "")
                    yield scope, part, previous
                    previous = part
                else:
                    previous = ""


_COMPARE_QUESTION = re.compile(
    r"(?:(?:是否|是不是)(?:保持|完全)?(?:一致|相同|相符|相等|不同)|"
    r"(?:一致|相同|相符|相等|不同)吗|(?:是否存在|有无|是否有)差异)$"
)
_COMPARE_RESULT = re.compile(
    r"(?:(?:完全|保持)?(?:一致|相同|相符|相等)|无差异|没有差异|"
    r"(?P<negative>不(?:完全)?(?:一致|相同|相符|相等)|不同|有差异|存在差异))$"
)


def _pair(text):
    sides = re.split(r"以及|与|和|跟|及", text.replace("的", ""))
    if len(sides) == 2 and all(sides):
        # A shared trailing attribute may also be repeated on both sides.
        for facet in ("统计口径", "查询范围", "统计范围", "范围", "口径", "结果", "数量", "状态", "金额"):
            if all(word.endswith(facet) and len(word) > len(facet) for word in sides):
                sides[0] = sides[0][:-len(facet)]
                break
        return tuple(sides)


def _question_constraints(question, needs):
    # A procedure can be documented independently of the deployment.
    # Facts and measurements about a named deployment cannot.
    deployment, comparisons = "", []
    factual = any(n.kind in {"business", "measure"} for n in needs)
    for line in sentences(question, include_questions=True):
        scope = ""
        if request := _QUESTION_SCOPE.match(line):
            scope = request[1]
            line = line[request.end():].lstrip(",:")
            if factual:
                deployment = scope
        if match := _COMPARE_QUESTION.search(line):
            subject = line[:match.start()]
            if not _PROCEDURE.search(subject) and (pair := _pair(subject)):
                comparisons.append((scope, pair))
    return deployment, comparisons


def _scoped_facts_supported(deployment, needs, clauses):
    if not deployment:
        return True
    facts = [(part, classify(part)) for scope, part, _ in clauses if scope == deployment]
    return all(requirement_supported(need, facts) for need in needs if need.kind in {"business", "measure"})


def _comparisons_supported(comparisons, clauses):
    # Neither advice to compare nor a possible discrepancy is an outcome.
    # Require one definite answer about the same two objects in one clause.
    for deployment, pair in comparisons:
        answers = set()
        for scope, part, _ in clauses:
            if deployment and scope != deployment:
                continue
            if (match := _COMPARE_RESULT.search(part)) and _pair(part[:match.start()]) in (pair, pair[::-1]):
                answers.add(bool(match["negative"]))
        if len(answers) != 1:
            return False
    return True


def _scoped_clauses(quotes):
    for scope, part, _ in _clauses(quotes):
        if scope:
            yield scope, part


def _basis_claim(need, part):
    """Read a counting predicate after the entire label, including 统计口径."""
    subject = need.removesuffix("口径").removesuffix("统计")
    if not part.startswith(subject) or _RULE_NOTE.search(part):
        return None
    tail = part[len(subject):]
    tail = re.sub(r"^(?:统计)?口径(?:为|是|[:=]|采用|使用)*", "", tail)
    if re.match(r"^(?:只|仅|不)?(?:统计)?口径", tail):
        return None
    if match := re.fullmatch(r"(?P<modifier>只|仅|不)?(?P<verb>统计|计入|包含|纳入|排除|剔除|汇总|计算)(.{2,})", tail):
        exclude = match["verb"] in {"排除", "剔除"}
        if exclude and match["modifier"] == "不":
            return None
        return match[3], exclude or match["modifier"] == "不"
    if match := re.fullmatch(r"(?:仅限|仅含|仅计)(.{2,})", tail):
        return match[1], False
    if re.fullmatch(r"按.{2,}(?:统计|汇总|分组|去重|计数|计算)", tail):
        return tail, False
    return None


def _scope_value(need, part):
    """An attribute name or its documentation status is not its value."""
    if timing := TIME_NAME.fullmatch(need):
        return time_binding(Timing(*split_event(timing[1])), part) is not None
    if need.endswith("口径"):
        return (not need.endswith("统计口径") or part.startswith(need)) and _basis_claim(need, part) is not None
    rule = _RULE_NAME.fullmatch(need)
    if rule:
        if _RULE_NOTE.search(part):
            return False
        if need not in part:
            # A rule can be expressed as a constraint without the word "rule".
            return part.startswith(rule[1]) and bool(_RULE_ACTION.search(part))
    if "与" in need:
        # Conjunction variants do not change either endpoint or the direction.
        left, _, right = need.partition("与")
        if part.startswith(left + "和" + right):
            part = need + part[len(need):]
    if not part.startswith(need):
        return False
    tail = part[len(need):]
    value = _ASSIGNMENT.sub("", tail)
    if (not value or value == need or _ABSENT_VALUE.fullmatch(value)
            or re.fullmatch(r"无|空|无值|空白|错误|暂无|缺失|未定|未知|无数据|无内容|null|none|n/?a", value)
            or re.match(r"^(?:说明|示例|文档|标题|附件|如下|待|见|参考|详情|目录|[^\w/])", value)):
        return False
    if "与" in need:
        # A status or a generic claim that a mapping exists cannot supply
        # the key or the actual relationship between two fields.
        return not re.search(r"未|不|无|禁止|取消|失败|错误|待补", value) and bool(re.fullmatch(
            r"(?:按|根据|通过|以).{2,48}(?:关联|映射|绑定|匹配|对照|对应)|"
            r".{2,32}(?:对应|映射至|映射到|取自|绑定到|=|→).{2,32}", value
        ))
    if rule and need.endswith("规则"):
        # Naming the editor or the document status is not an operative rule.
        return bool(_RULE_ACTION.search(tail) or _ACTION.match(value))
    return value != tail or bool(_RULE_ACTION.match(tail))


@dataclass(frozen=True)
class _ScopeNeed:
    scope: str
    name: str
    subject: str = ""
    action: str = ""
    trigger: str = ""
    slots: int = 1


def _scope_positions(scoped):
    # Persisted diagnostics address the original list positions. When two
    # operands form one relation, either old position denotes that relation.
    index = 0
    for need in scoped:
        for _ in range(need.slots):
            index += 1
            yield index, need


_RELATION = re.compile(r".+的(?:映射|对应关系|关联关系|绑定关系|对照关系)$")


def _scope_items(text):
    """Keep the endpoints of an explicit relation together, not two independent attributes."""
    items = re.split(r"([、，,。；;]|以及|和|与|及)", text)
    i = 0
    while i < len(items):
        left = items[i]
        if (left and i + 2 < len(items) and items[i + 1] in {"与", "和"}
                and not (_FACET_NAME.fullmatch(left) or TIME_NAME.fullmatch(left))
                and not _REQUEST_SCOPE.search(items[i + 2])
                and _RELATION.fullmatch(_UNCOVERED.sub("", items[i + 2]))):
            yield left + "与" + items[i + 2], 2
            i += 3
        else:
            yield left, 1
            i += 1


def _scope_needs(missing, timings):
    missing = re.sub(r"\s+", "", missing.casefold())
    label = _REQUEST_SCOPE.search(missing)
    if not label:
        return
    scope, owner = label[1], ""
    checked = False
    last_facet = ""
    for item, slots in _scope_items(missing[label.end():]):
        if item in {"。", "；", ";"}:
            owner = last_facet = ""
            continue
        if re.fullmatch(r"[、，,]|以及|和|与|及", item):
            continue
        if next_label := _REQUEST_SCOPE.search(item):
            scope, owner, last_facet = next_label[1], "", ""
            item = item[next_label.end():]
        item = _UNCOVERED.sub("", item)
        name = re.sub(r"对应(?!关系)|具体|实际|明确|相关|的", "", item.strip("：:？?"))
        if not name:
            continue
        checked = True
        if event := TIME_NAME.fullmatch(name):
            subject, action = split_event(event[1])
            if not subject:
                # Only an adjacent named facet or a unique object in the
                # question can supply an omitted subject.
                subjects = {t.subject for t in timings if t.action == action and t.subject}
                subject = owner or (next(iter(subjects)) if len(subjects) == 1 else "")
            yield _ScopeNeed(scope, name, subject, action)
            owner, last_facet = subject, ""
        else:
            facet = _FACET_NAME.fullmatch(name)
            subject = facet[1] if facet else ""
            suffix = name[len(subject):]
            owner = subject if suffix != last_facet else ""
            last_facet = suffix
            triggers = {t.scope for t in timings if t.subject == subject and t.scope}
            yield _ScopeNeed(scope, name, subject, slots=slots,
                             trigger=next(iter(triggers)) if len(triggers) == 1 else "")
    if not checked:
        yield _ScopeNeed(scope, "")


def _binding(timing, part, previous):
    value = time_binding(timing, part)
    if value is not None or not timing.subject or not previous:
        return with_condition(timing, previous, value)
    # Ellipsis is local to adjacent clauses of one affirmative statement.
    # Require a named preceding facet and a bare predicate in the second.
    if (re.match(re.escape(timing.subject) + r"(?:统计)?口径(?:为|是|:|=)", previous)
            and not re.search(r"和|与|及|并|另|但|同步|更新", previous)):
        return time_binding(Timing("", timing.action, timing.trigger), part)
    return None


_DENIAL = re.compile(r"不允许|禁止|不得|不能|不会|不再|不应|不|未能|未|没有")


def _unique_binding(timing, deployment, clauses, *, rule=False):
    """An explicit denial is a veto only for the same bound event and outcome."""
    affirmed, denied = set(), set()
    bind = rule_binding if rule else _binding
    for scope, part, previous in clauses:
        if deployment and scope != deployment:
            continue
        value = bind(timing, part, previous)
        if value is not None:
            affirmed.add(value)
        elif negative := _DENIAL.search(part):
            # Removing a negation is only used to compare a counterclaim,
            # never to derive supporting evidence. Keep the trigger intact.
            positive = part[:negative.start()] + part[negative.end():]
            value = bind(timing, positive, previous)
            if value and (not value[0] or value[0] in part or value[0] == previous):
                denied.add(value)
    if len(affirmed) != 1 or affirmed.intersection(denied):
        return None
    result = next(iter(affirmed))
    if rule:
        # A denial of the action itself also denies its immediate variant.
        # Preserve the event and the object. A different trigger is unrelated.
        for event, (action, delay) in denied:
            if ((timing.trigger or event == result[0]) and action == result[1][0]
                    and (not delay or delay == result[1][1])):
                return None
    return result


def _scope_supported(need, clauses):
    if not need.name:
        return False
    if rule := _EVENT_RULE.search(need.name):
        result = _unique_binding(Timing(need.subject, "可见", need.trigger), need.scope, clauses, rule=True)
        if result is not None:
            _, (outcome, _) = result
            return rule[1] == "触发" or outcome == rule[1]
        # With no timing request, the named rule may instead establish
        # a procedural constraint, such as a required validation step.
        if need.trigger:
            return False
    if need.action:
        return _unique_binding(Timing(need.subject, need.action), need.scope, clauses) is not None
    parts = (part for scope, part, _ in clauses if scope == need.scope)
    if need.name.endswith("口径"):
        # A shortened label can still contradict an explicitly named basis.
        claims = set()
        supported = False
        for part in parts:
            if claim := _basis_claim(need.name, part):
                item, excluded = claim
                if (item, not excluded) in claims:
                    return False
                claims.add(claim)
                supported |= not need.name.endswith("统计口径") or part.startswith(need.name)
        return supported
    return any(_scope_value(need.name, part) for part in parts)


def _scope_covered(scoped, clauses, unmet=None):
    failed = {need for need in scoped if not _scope_supported(need, clauses)}
    if unmet is not None:
        unmet.update(failed)
    return not failed


def _timings_covered(timings, scoped, clauses, unmet=None):
    # A shared trigger can govern multiple schedules in the same deployment.
    # An assertion must establish it, and an explicit mismatch never qualifies.
    required, established = set(), set()
    covered = True
    for need in timings:
        related = [s for s in scoped if s.subject == need.subject]
        scopes = {s.scope for s in related}
        if scoped and (len(scopes) != 1 or (need.deployment and need.deployment not in scopes)):
            covered = False
            if unmet is not None:
                unmet.update(related)
            continue
        deployment = need.deployment or next(iter(scopes), "")
        if need.scope:
            required.add((deployment, need.scope))
        actions = {s.action for s in related if s.action} if need.action == "可见" else set()
        rules = {s for s in related if s.name.endswith("规则") or _EVENT_RULE.search(s.name)}
        use_rule = need.action == "可见" and bool(rules)
        for action in actions or {need.action}:
            timing = Timing(need.subject, action, need.scope)
            rule = use_rule and not actions
            value = _unique_binding(timing, deployment, clauses, rule=rule)
            if value is None:
                covered = False
                if unmet is not None:
                    unmet.update(s for s in related if s.action == action or (rule and s in rules))
            elif value[0]:
                established.add((deployment, need.scope))
    return covered and required <= established


def scoped_requirements(missing, quotes):
    """Each explicit deployment requirement needs a scoped, affirmative clause."""
    return _scope_covered(list(_scope_needs(missing, ())), list(_clauses(quotes)))
