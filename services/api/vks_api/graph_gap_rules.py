"""Conservative checks on verbatim graph evidence, independent of model confidence."""

import re
from dataclasses import dataclass

from .graph_parse_cache import ParseCache
from .graph_source_text import fragments

_SEPARATOR = re.compile(r"[,、:|]+")
_MODAL = re.compile(r"不得不|不能不|不允许|不可以|禁止|不得|严禁|不应|不能|不可|允许|可以|必须|应当")
_POSITIVE = {"允许", "可以", "必须", "应当", "不得不", "不能不"}
# Bare negation belongs to an action, not to a noun or an event condition.
# Do not interpret e.g. a failed prerequisite as a prohibition.
_NEGATED_ACTION = re.compile(r"^(?:并且|并|且|也|仍|均|都)?(?:不再(?!次)|不予|不)(?!仅|论|管|足|同|一致)(.+)$")
_CONDITION = re.compile(r"^(.+?(?:之后|之前|以后|以前|时(?!后|前|时)|后|前|情况下|期间|内))")


def sentences(text, *, include_questions=False):
    for fragment in fragments(text, include_questions=include_questions):
        yield fragment.normalized


@dataclass(frozen=True, slots=True)
class Rule:
    condition: str
    operation: str
    positive: bool
    actor: str = ""

    def opposes(self, other):
        if self.positive == other.positive:
            return False
        # An unconditional constraint also applies to a qualified action.
        if self.condition and other.condition and self.condition != other.condition:
            # Event onset and its immediate consequence can overlap. Never
            # conflate before/after, different events or negated conditions.
            same_event = (
                self.condition.endswith(("时", "后"))
                and other.condition.endswith(("时", "后"))
                and self.condition[:-1] == other.condition[:-1]
            )
            if not same_event:
                return False
        if self.actor and other.actor and self.actor != other.actor:
            return False
        if self.operation == other.operation:
            return True
        # A noun nested inside a different predicate is not the action.
        # Allow omitted modifiers only between a common verb and its object.
        short, long = self.operation, other.operation
        if len(short) > len(long):
            short, long = long, short
        # Both matches below must start with the same verb or subject.
        # Only an explicit instrument prefix can precede that subject.
        if short[:1] != long[:1] and not long.startswith(_INSTRUMENT_PREFIXES):
            return False
        if match := _ACTION.match(short):
            verb = match["verb"]
            if long.startswith(verb) and long.endswith(short[len(verb):]):
                return True
        # Condensed object + predicate (e.g. 仓库查询) may expand to
        # 通过仓库编号查询库存. Require the same predicate, in order.
        if match := _FINAL_ACTION.fullmatch(short):
            subject, verb = match.groups()
            return any(
                long.startswith(prefix + subject) and verb in long[len(prefix + subject):]
                for prefix in _INSTRUMENTS
            )
        return False


def rules(sentence):
    """Keep the condition across comma-separated actions, not across sentences."""
    condition = actor = ""
    positive = True
    parts = re.split(r"([,、:|])", sentence)
    for index in range(0, len(parts), 2):
        clause = parts[index]
        if not clause:
            continue
        # Only enumeration continues a previous modal. A new subject cannot
        # replace a temporal condition introduced in the preceding clause.
        if not index or parts[index - 1] != "、":
            positive = True
        modal = _MODAL.search(clause)
        prefix = clause[: modal.start()] if modal else clause
        temporal = _CONDITION.match(prefix)
        if temporal:
            condition = temporal[1]
            prefix = prefix[temporal.end() :]
            actor = ""
        if modal:
            if prefix.endswith(("且", "并", "同时")):
                prefix = ""
                actor = ""
            actor = prefix or actor
            operation = clause[modal.end() :]
            positive = modal[0] in _POSITIVE
        elif not temporal and clause.startswith(("若", "如果", "当")) and index + 2 < len(parts):
            condition, actor = clause, ""
            continue
        else:
            operation = prefix
        if negative := _NEGATED_ACTION.fullmatch(operation):
            operation = negative[1]
            positive = not positive
        if operation:
            yield Rule(condition, operation, positive, actor)


_NEGATIVE = ("不",) + tuple(m for m in _MODAL.pattern.split("|") if m not in _POSITIVE)
_LIMIT = ("上限", "最多", "至多", "至少", "不超过", "限额", "最大值")


@dataclass(frozen=True)
class Witness:
    index: int
    text: str
    rule: Rule
    path: str = ""


def _claims(text, label=None):
    for part in fragments(text):
        sentence = part.normalized
        # Topics are usable for coverage, but not implicit affirmative rules.
        if part.topic and not (_MODAL.search(sentence) or _PREDICATE.search(sentence)
                               or _ACTION.match(sentence) or _NEGATED_ACTION.match(sentence)):
            continue
        if _CONDITION.fullmatch(part.qualifier):
            sentence = part.qualifier + "," + sentence
        for rule in rules(sentence):
            yield part.original, rule
        if label and sentence.startswith(label.casefold()):
            for rule in rules(sentence[len(label):]):
                yield part.original, rule


_passage_syntax = ParseCache(1024, 2 * 1024 * 1024)


def _passage_claims(text):
    """Reuse lexical analysis only, never the location or outcome of a comparison."""
    if len(text) > 16 * 1024:
        yield from _claims(text)
        return
    parsed = _passage_syntax.get(text)
    if parsed is not None:
        yield from parsed
        return

    # Keep early conflicts lazy. An interrupted or failed scan never publishes
    # an incomplete passage. Count retained characters and a per-rule allowance
    # since a short table can expand to many rules with repeated qualifiers.
    pending = []
    weight = len(text)
    for original, rule in _claims(text):
        yield original, rule
        weight += 64 + len(original) + len(rule.actor) + len(rule.condition) + len(rule.operation)
        if weight <= 128 * 1024:
            pending.append((original, rule))
    if weight <= 128 * 1024:
        _passage_syntax.remember(text, tuple(pending), weight)


def find_conflict(quotes, passages, *, paths=None, label=None):
    """Return the original matching pair, including the exact source positions in the input list."""
    from .graph_proofs import contradictory

    if not quotes or not passages:
        return None
    checks_bounds = any(marker in q for q in quotes for marker in _LIMIT)
    check_all = any(marker in q for q in quotes for marker in _NEGATIVE)
    cited = None
    polarity = {}
    initials = {}
    for i, passage in enumerate(passages):
        if not (check_all or checks_bounds or any(m[0] in passage for m in _NEGATIVE)):
            continue
        if cited is None:
            cited = [Witness(j, text, rule) for j, q in enumerate(quotes)
                     for text, rule in (_claims(q, label) if label else _passage_claims(q))]
            # Preserve witness order. Bounds can contradict even at the
            # same polarity, so only prune the ordinary modal comparisons.
            polarity = {flag: [w for w in cited if w.rule.positive != flag] for flag in (True, False)}
            # A long operation can start with the instrument or the subject.
            # Index both initials in witness order. A prefixed passage still
            # checks the whole group, since either side could be the long one.
            for flag, group in polarity.items():
                if len(group) > 1:
                    index = initials[flag] = {}
                    for witness in group:
                        action = witness.rule.operation
                        starts = {action[:1]}
                        if action.startswith(_INSTRUMENT_PREFIXES):
                            starts.update(action[len(p):len(p) + 1] for p in _INSTRUMENT_PREFIXES if action.startswith(p))
                        for initial in starts:
                            index.setdefault(initial, []).append(witness)
        path = paths[i] if paths else ""
        for text, rule in _passage_claims(passage):
            bounds = checks_bounds and any(m in text for m in _LIMIT)
            candidates = cited if bounds else polarity[rule.positive]
            if not bounds and rule.positive in initials and not rule.operation.startswith(_INSTRUMENT_PREFIXES):
                candidates = initials[rule.positive].get(rule.operation[:1], ())
            for quote in candidates:
                if rule.opposes(quote.rule) or (bounds and contradictory([quote.text, text])):
                    return quote, Witness(i, text, rule, path)
    return None


def conflicts_with_quotes(quotes, passages):
    return find_conflict(quotes, passages) is not None


def branch_claim(condition, outcome):
    return "，".join(part for part in (condition, outcome) if part)


def branch_claims(condition, outcome):
    """A structured destination names the step entered by a transition."""
    yield branch_claim(condition, outcome)
    if outcome and not (_MODAL.match(outcome) or _NEGATED_ACTION.match(outcome)
                        or outcome.startswith(("进入", "转入"))):
        for verb in ("进入", "转入"):
            yield branch_claim(condition, verb + outcome)


def find_target_conflict(target, quotes, prefix="target"):
    for i, path in enumerate(target.get("paths", ())):
        root = f"{prefix}.paths[{i}]"
        for n, scene in enumerate(path.get("scenarios", ())):
            if pair := find_target_conflict(scene, quotes, f"{root}.scenarios[{n}]"):
                return pair
        for side in ("source", "destination"):
            if pair := find_target_conflict(path[side], quotes, f"{root}.{side}"):
                return pair
        edge = path["transition"]
        claim = branch_claim(edge.get("condition"), edge.get("outcome"))
        for variant in branch_claims(edge.get("condition"), edge.get("outcome")):
            if pair := find_conflict(quotes, [variant], paths=[root + ".transition"], label=target.get("label")):
                # Keep the stored wording, even when the verb is implicit.
                return pair[0], Witness(0, claim, pair[1].rule, pair[1].path)
    fields = {f"{prefix}.{k}": target[k]
              for k in ("action", "condition", "outcome", "operation", "after", "basis", "applicability")
              if isinstance(target.get(k), str)}
    fields.update({f"{prefix}.knowledge[{i}]": item["text"]
                   for i, item in enumerate(target.get("knowledge") or ()) if item.get("text")})
    return find_conflict(quotes, list(fields.values()), paths=list(fields), label=target.get("label"))


def target_conflict(target, quotes):
    return find_target_conflict(target, quotes) is not None


_COUNT = re.compile(r"(?:\d+(?:\.\d+)?|[一二三四五六七八九十百千万]+)(?:项|个|条|张|份|次|笔|组|例|套|%|件|页)")
_METRIC = re.compile(r"测试|用例|报告|记录|样本|材料|资料|证据|依据|源码|文档|截图|附件|数据|检查|统计|案例|验证|回归")
_PROGRESS = re.compile(r"补充|上传|提交|提供|归档|整理|收集|附上|已附|已补|核对无误|全部通过|均通过")
_QUANTITY = re.compile(r"多少|几[个项条张份次笔组例套件页]|数量|总数|合计|通过率")
_PROCEDURE = re.compile(r"如何|怎么|怎样|处理方式|处理流程|什么步骤|何时|什么条件")
_RESULT = re.compile(r"(?:已|全部|均已?|全数)?(?:完成|通过|成功|无误|符合预期|上传|提交|补充|归档|核对无误|未发现异常)")
_MEASURE = re.compile(r"\d+[/／]\d+|(?:成功|失败|通过|未通过|合格|异常|总计|共)\d+|(?:通过|成功|合格|覆盖|失败)率")
_REPORTING = re.compile(r"测试|用例|回归|样本|报告|统计|验证结果")
# Imperative and causal clauses can contain quantities and evidence nouns.
_INSTRUMENT_PREFIXES = ("按", "依据", "使用", "通过", "根据")
_INSTRUMENTS = ("", *_INSTRUMENT_PREFIXES)
_VERBS = (
    r"执行|提交|上传|发送|接收|选择|点击|打开|进入|返回|更新|写入|生成|查询|回查|"
    r"调用|撤销|取消|关闭|重试|核对|打印|补打|保留|记录|转入|同步|释放|通知|保存|标记|改为|变为|设为|转为"
)
_ACTION = re.compile(r"(?P<verb>" + "|".join(_INSTRUMENT_PREFIXES) + "|" + _VERBS + r").{2,}")
_FINAL_ACTION = re.compile(r"(.{2,})(" + _VERBS + r")")
_PREDICATE = re.compile(
    r"必须|应当|不得|禁止|允许|需要|若|如果|一旦|每(?:笔|次|个)|通过.+(?:查询|回查)|(?:后|时|前).{3,}|(?:并|再|然后).{2,}"
)


@dataclass(frozen=True)
class Evidence:
    business: bool
    quantity: bool
    operation: bool

    def supports(self, question):
        if _PROCEDURE.search(question):
            return self.operation
        if _QUANTITY.search(question):
            return self.quantity
        return self.business


def classify(text):
    """Classify propositions independently of punctuation and model confidence."""
    from .graph_proofs import placeholder

    quantity = business = operation = False
    for sentence in sentences(text):
        if placeholder(sentence) or sentence.startswith("#"):
            continue
        label, separator, body = sentence.partition(":")
        if separator and _METRIC.search(label) and not _MODAL.search(label):
            sentence = body
        for clause in _SEPARATOR.split(sentence):
            if not clause or placeholder(clause):
                continue
            measured = bool(_COUNT.search(clause) or _MEASURE.search(clause))
            quantity |= measured
            if _RESULT.fullmatch(clause) or _METRIC.fullmatch(clause.removesuffix("结果")):
                continue
            # Look at what the number measures, not at a preceding topic or condition.
            if _METRIC.search(clause) and re.search(r"(?:已|均|全部|执行)(?:经|已)?(?:完成|通过|归档|完毕|上传|提交)$", clause):
                continue
            if _REPORTING.search(clause) and (
                measured or _PROGRESS.search(clause) or clause.endswith(("情况", "结果"))
            ):
                continue
            if not _PREDICATE.search(clause):
                if measured and (_METRIC.search(clause) or _MEASURE.search(clause) or _COUNT.fullmatch(clause)):
                    continue
                if _PROGRESS.search(clause) and _METRIC.search(clause):
                    continue
            if len(clause) >= 3:
                business = True
                operation |= bool(_PREDICATE.search(clause) or _ACTION.search(clause))
    return Evidence(business, quantity, operation)


def substantive_quote(quote, question):
    return classify(quote).supports(question)


def rejection(question, quotes, *, target=None, passages=(), conflicts=None, diagnostics=None, missing="",
              quote_positions=None):
    """Single decision for a proposed answer, regardless of how it was found."""
    from .graph_answer_coverage import coverage_issue
    from .graph_proofs import answers_supported

    if pair := find_target_conflict(target or {}, quotes) or find_conflict(quotes, passages or quotes):
        if conflicts is not None:
            conflicts.extend(pair)
        return "conflict"
    issue = "unsupported_quote" if not quotes or not answers_supported(quotes) else coverage_issue(
        question, quotes, topic=(target or {}).get("menu") or (target or {}).get("label"), diagnostics=diagnostics,
        missing=missing, passages=passages, quote_positions=quote_positions,
    )
    if issue:
        if diagnostics is not None:
            diagnostics["coverage_issue"] = issue
        return "insufficient"
    return None


def change_block(change, step):
    """Gate the business mutation separately from retaining its source material."""
    if change.kind not in ("rule", "branch", "effect"):
        return None
    quote = change.source.quote
    if change.kind == "effect":
        from .graph_effect_quality import invalid_effect

        if issue := invalid_effect(change.label, change.operation, [quote]):
            return issue
    if not classify(quote).business:
        return "引文只说明资料进度或统计结果，请补充实际业务规则。"
    claims = [quote]
    if change.kind == "branch":
        claims.extend(branch_claims(change.condition, change.label))
    if change.kind == "rule" and change.condition:
        # Explicitly scoped rules use the structured comparison in projection.
        step = {
            **step,
            "action": "\n".join(
                line
                for line in step["action"].splitlines()
                if "：" not in line or line.partition("：")[0] == change.condition
            ),
            "knowledge": [
                k for k in step.get("knowledge") or () if not k.get("condition") or k["condition"] == change.condition
            ],
        }
    if target_conflict(step, claims):
        return "当前步骤对同一适用范围记录了相反规则，请先核对并处理已有规则。"
    return None


def branch_conflicts(graph):
    """One diagnostic for each conflicting edge, including its exact business scope."""
    from collections import defaultdict

    steps = {step.key: step for step in graph.steps}
    scopes = defaultdict(list)
    for scene in graph.scenarios:
        for key in scene.transition_keys:
            scopes[key].append(scene)
    for edge in graph.transitions:
        if edge.kind != "conditional" or not edge.outcome or edge.from_step not in steps:
            continue
        source = steps[edge.from_step]
        destination = steps[edge.to_step]
        condition = edge.condition or ""
        # The subject is frequently omitted inside the originating step.
        claims = [claim for prefix in {condition, condition.removeprefix(source.label)}
                  for claim in branch_claims(prefix, edge.outcome)]
        region = (source, destination, *scopes[edge.key])
        for row in region:
            if target_conflict(row.model_dump(), claims):
                yield edge, row, region


def branch_message(edge, row):
    return (f"条件分支 {edge.key}（{edge.from_step} → {edge.to_step}）与 {row.key} 的业务规则冲突，"
            "请核对适用条件和动作。")


def validate_branches(graph, previous=None):
    """Only unchanged conflicts outside the edit can remain in a historical graph."""
    from .service import DomainError

    conflicts = list(branch_conflicts(graph))
    if not conflicts:
        return
    existing = {edge.key: (edge, region) for edge, _, region in branch_conflicts(previous)} if previous else {}
    before = {ref.key: ref for ref in previous.evidence} if previous else {}
    after = {ref.key: ref for ref in graph.evidence}
    for edge, row, region in conflicts:
        if existing.get(edge.key) == (edge, region) and all(
            before.get(key) == after.get(key) for fact in (edge, *region) for key in fact.evidence_keys
        ):
            continue
        raise DomainError("VKS_STATE_CONFLICT", branch_message(edge, row), 409, {
            "branch_key": edge.key, "from_step": edge.from_step, "to_step": edge.to_step,
            "conflicting_target": row.key,
        })
