"""Check a compound rule as a unit against one authorized paragraph or table row.

A table often factors out the subject, puts field validation in a single
cell and enumerates failures as direct objects of a rejection verb. Never
index the component words independently or use a similarity threshold.
"""

import re

from .association_equivalence import prerequisite_key
from .association_scope import table_parts

# Parse operands out of the old claim. A source cannot supply a missing
# subject, and negation and conjunction are never stripped from operands.
_NAME = r"[一-龥A-Za-z]{2,24}"
_INTRO = re.compile(
    rf"请求中的(?P<fields>{_NAME}(?:[及、]{_NAME})*)需符合(?P<verb>创建|新增|修改|更新|删除|提交)规则:"
    rf"(?P<field>{_NAME})支持(?P<object>该入口|该操作|该请求)"
)
_DENIAL = re.compile(r"如果(.{1,300}),请求(?:会)?被拒绝")
_OVERLAP = re.compile(rf"({_NAME}(?:时间|时段|期间|区间))与(同{_NAME})已有(?:期间|区间|时段)重叠")
_EMPTY = re.compile(rf"({_NAME}(?:集合|列表|数组))为空")
_OPERATORS = re.compile(r"同时|仅|或者|并且|必须|且|以及|除|若|如果|否则|任一|全部|均|但|不拒绝|可能|并非")
_SCOPE = re.compile(
    r"不适用|不再|取消|暂不|除外|除非|例外|仅|并非|取反|反例|作废|过期|废止|失效|错误示例|测试环境|"
    r"以下|上述|前述|本条|否则|不拒绝|不会拒绝|允许|无需|可选|跳过|豁免|忽略|有误|不成立|禁止"
)


def _alternatives(text):
    """Render each disjunct as an object, preserving order and cardinality."""
    if "或" not in text or _OPERATORS.search(text) or re.search(r"和|与其|及|而|非|并|未|无", text):
        return ()
    parts = re.split(r"、|,?或", text)
    if len(parts) < 2 or len(parts) != len(set(parts)):
        return ()
    result = []
    for part in parts:
        if m := _OVERLAP.fullmatch(part):
            if "不" in part:
                return ()
            result.append(m[2] + m[1] + "交集")
        elif m := _EMPTY.fullmatch(part):
            if "不" in part:
                return ()
            result.append("空" + m[1])
        elif re.fullmatch(rf"{_NAME}(?:不一致|重复|冲突|缺失|超限|为空|(?:早于|晚于|高于|低于){_NAME})", part):
            result.append(part)
        else:
            return ()
    return tuple(result)


def _distributes(value, objects):
    if value == "或".join(objects) or value == "、".join(objects[:-1]) + "或" + objects[-1]:
        return True
    # In a list of direct objects ("拒绝 A、B 和空 C") the verb applies
    # separately to the named defects. Never interpret a conjunction of
    # predicates, two joined conditions, or a conditional '且' as such a list.
    return (len(objects) >= 3 and objects[-1].startswith("空")
            and all(item.endswith(("交集", "冲突", "重复", "缺失", "超限", "不一致"))
                    or re.fullmatch(rf"{_NAME}(?:早于|晚于|高于|低于){_NAME}", item) for item in objects[:-1])
            and value == "、".join(objects[:-1]) + "和" + objects[-1])


def _format(text):
    # Keep the subject and both period boundaries. A monthly input alone
    # does not establish that the entire month is selected.
    text = re.sub(r"使用(?=[年月日]格式(?:,|$))", "", text)
    return re.sub(r"按月传入并扩展到月初、月末(?=,|$)", "按月入参并扩到月首/月末", text)


def _request(block, number):
    from .association_protection import _clauses_with_sources

    clauses = list(_clauses_with_sources(block, True))
    if len(clauses) < 2 or any(h or refs != {number} for h, _, refs in clauses):
        return None
    intro = _INTRO.fullmatch(clauses[0][1])
    denial = _DENIAL.fullmatch(clauses[-1][1])
    if not intro or not denial or _OPERATORS.search(clauses[0][1]):
        return None
    objects = _alternatives(denial[1])
    fields = re.split("[及、]", intro["fields"])
    if not objects or fields[0] != intro["field"] or len(set(fields)) != len(fields):
        return None
    checks = [intro["field"] + "需支持" + intro["object"]]
    checks.extend(_format(text) for _, text, _ in clauses[1:-1])
    return intro["verb"], fields, ",".join(checks) + ",拒绝", objects


_SUBMIT = re.compile(rf"(?:[“「](?:确定|确认|提交|保存)[”」](?:按钮)?用于)?提交({_NAME})请求")
_NOTE = re.compile(r"(?:以上|本文|本节)仅(?:描述|说明|介绍)(?:请求|操作)(?:校验)?规则(?:和|及)结果(?:核对|检查)依据")
_NEUTRAL = re.compile(r"(?:功能|操作|业务|提交|校验|处理|适用范围|说明|规则|结果|核对|检查|与|及|和)+")
_COLUMNS = (
    re.compile(r"(?:(?:操作|动作)(?:与|及))?(?:实际|业务)?请求"),
    re.compile(r"(?:字段(?:和|与|及))?(?:业务|校验|服务端|处理)?规则"),
    re.compile(r"(?:经办人|用户)?(?:查看|看)?结果(?:(?:和|与|及)恢复)?(?:的位置)?"),
)
_INVALID = re.compile(
    r"错误|临时|撤销|撤回|停用|免[填检]|免于|终止|废弃|不生效|过时|旧版|限[于定]|[只仅]|"
    r"例外|另行|假设|拟议|草案|拟定|提案|前提|待定|条件为|同时满足|即使.+仍可|可留空|相反"
)


def match_prerequisite(fact, source, baseline, pos, number):
    """Require one explicit citation and a unique complete, unqualified rule."""
    from .association_protection import _FOLLOWUP, _INTRO, _RULE
    from .association_terms import _RETRACTED

    block = baseline.blocks[pos - 1]
    suffix = f"[{number}]"
    if fact[0] or fact[1][0] or baseline.parents[pos - 1] or not block.endswith(suffix):
        return None
    prior = prerequisite_key(block[:-len(suffix)].rstrip())
    if prior is None:
        return None
    # A second predicate can invalidate a proof but never supply a missing
    # premise. Do not select among duplicates, even under different headings.
    anchors, _ = prior
    found = None
    guards = (_SCOPE, _INVALID, _INTRO, _FOLLOWUP, _RETRACTED, _RULE, re.compile(r"限|免|暂停|停用|撤销|废除|取消"))

    def ambiguous(text):
        return any(anchor in text for anchor in anchors) or any(pattern.search(text) for pattern in guards)

    if (any(pattern.search(source.name) for pattern in guards)
            or any(i != pos and ambiguous(s) for i, s in enumerate(baseline.blocks, 1))):
        return None
    for i, text in enumerate(source.blocks, 1):
        if prerequisite_key(text) == prior:
            if found or source.parents[i - 1]:
                return None
            found = source.revision_id, i
        elif ambiguous(text):
            return None
    return found


def _columns(header, row):
    if not all(x.startswith("|") and x.endswith("|") and "\\" not in x for x in (header, row)):
        return None
    labels, cells = header[1:-1].split("|"), row[1:-1].split("|")
    if len(cells) != len(labels) or len(labels) != len(_COLUMNS) or not all(cells):
        return None
    result = []
    for role in _COLUMNS:
        hits = [value for title, value in zip(labels, cells, strict=True) if role.fullmatch(title)]
        if len(hits) != 1:
            return None
        result.append(hits[0])
    return result


def _operation_names(verb, action):
    if not action.startswith(verb) or not re.fullmatch(_NAME, action[len(verb):]):
        return set()
    verbs = ("创建", "新增") if verb in {"新增", "创建"} else (verb,)
    return {v + action[len(verb):] for v in verbs}


def _mentions(field, rule):
    # An outcome column alone does not prove that an input is validated.
    return field in rule or (field.endswith("期间") and field[:-2] + "时间交集" in rule)


def _checked_fields(text):
    if match := re.fullmatch(r"用([^,。;|]+?)核(?:对(?:新记录|结果|记录|提交结果)|成功集合)(?:,.*)?", text):
        return re.split("、|及|和", match[1])
    return []


def _matches(cells, contract, prior, stable):
    action, rules, outcome = cells
    verb, fields, prefix, objects = contract
    if any(_SCOPE.search(s) or _INVALID.search(s) for s in cells):
        return False
    if any(not _mentions(field, rules) for field in fields):
        return False
    if "拒绝" in action + outcome or rules.count("拒绝") != 1:
        return False
    sentences = rules.removesuffix("。").split("。")
    last = sentences[-1]
    if not last.startswith(prefix) or not _distributes(last[len(prefix):], objects):
        return False
    checks = [names for text in outcome.removesuffix("。").split("。") if (names := _checked_fields(text))]
    if len(checks) != 1:
        return False
    if not stable:
        # Standalone, fully parsed rows must not hide free-form context.
        return (len(sentences) == 1 and checks[0] == fields
                and not re.search(r"[,。;]", outcome.removesuffix("。"))
                and action in _operation_names(verb, prior))
    # A more detailed procedure is usable only with independently reloaded
    # immutable evidence for the entire chapter, not merely a matching row.
    return set(fields) <= set(checks[0]) and not re.search(r"若|如果|当.+时|适用|必须", rules)


def _envelope(baseline, pos, number, stable):
    """Bind one action and one optional editorial scope to the contract."""
    from .association_protection import _clauses_with_sources

    operation = None
    context = []
    for i, block in enumerate(baseline.blocks, 1):
        if i == pos:
            continue
        if i in baseline.parents:
            if not _NEUTRAL.fullmatch(block.strip("* ")):
                return None
            continue
        clauses = list(_clauses_with_sources(block, True))
        if not clauses:
            return None
        if _NOTE.fullmatch(clauses[-1][1]) and not clauses[-1][2]:
            # A missing-documentation disclaimer cannot license a second
            # business statement in the same paragraph.
            if len(clauses) == 1 or (stable and len(clauses) == 2 and re.fullmatch(
                    r"(?:资料|文档|原文)未(?:说明|明确)[^,。;:]+", clauses[0][1]) and not clauses[0][2]):
                continue
            return None
        for header, text, refs in clauses:
            if header or refs != {number} or _INVALID.search(text) and not stable:
                return None
            if match := _SUBMIT.fullmatch(text):
                if operation:
                    return None
                operation = match[1]
            elif stable:
                context.append(text)
            else:
                return None
    return (operation, context) if operation else None


def _field_name_matches(label, code, terms):
    if label == code:
        return True
    mapped = terms.get(code)
    if not mapped:
        return False
    # This verifies only a noun. Field type, plurality, grouping and
    # order must be satisfied separately by the enclosing production.
    return mapped == label or (code.endswith("Date") and mapped.endswith("日") and mapped + "期" == label)


def _procedure(cells, context, contract, terms):
    """Check the other clauses of a stable, more detailed procedure.

    A stable chapter is not proof of an arbitrary sentence. For ordinary
    rows require exact independent clauses. For technical procedure tables
    bind the route, interface, preconditions and return values separately.
    """
    action, rules, outcome = cells
    verb, fields, _, _ = contract
    route, _, interface = action.partition(",")
    path = route.split("→")[:-1]
    if not path and not interface:
        return (not rules.removesuffix("。").count("。")
                and outcome.removesuffix("。") in context and len(context) == 1
                and _checked_fields(context[0]) == fields and "," not in context[0])
    if len(path) != 1 or not re.fullmatch(_NAME, path[0]):
        return False
    methods = {"创建": "POST", "新增": "POST", "提交": "POST", "删除": "DELETE",
               "更新": "(?:PUT|PATCH)", "修改": "(?:PUT|PATCH)"}
    api = re.fullmatch(r"[\w.]+调用" + methods[verb] + r"(?: |(?=/))[\w./{}-]+。发送([^。]+)。?", interface)
    if not api or re.search(r"未发送|不发送|无需|免填|不填|忽略|不返回|可能不|例外|另需|仍可", "".join(cells)):
        return False
    # Free prose ahead of the contract must not introduce extra actors
    # or override it. A technical call path has no such authority.
    preceding = rules.removesuffix("。").split("。")[:-1]
    if not preceding or not re.fullmatch(r"[\w./]+(?:→[\w./]+)+", preceding[0]):
        return False
    requirements = [v for v in re.split("[。;]", "。".join(preceding[1:])) if v]
    results = [v for v in re.split("[。;]", outcome) if v]
    if len(requirements) != len(set(requirements)) or len(results) != len(set(results)):
        return False
    requirements, results = set(requirements), set(results)
    checked = [names for clause in results if (names := _checked_fields(clause))]
    if len(checked) != 1:
        return False
    identifiers = {m[1] for s in results if (m := re.fullmatch(r"有(正式\w+ID)即可伴失败详情返回成功", s))}
    selected = None
    # Bare result projections must agree exactly. A longer sequence has
    # to account for every action and every check below.
    for result in list(results):
        if _checked_fields(result) == fields and not re.search(r"[,;]", result) and "核对" in result:
            results.remove(result)
    parsed = []
    for text in context:
        if not text.startswith(path[0] + "的该入口会提交"):
            parsed.append(text)
            continue
        if selected:
            return False
        m = re.fullmatch(rf"所选({_NAME})及按({_NAME})分组的(创建|新增|修改|更新|删除|提交)信息,包含(.+)",
                         text.partition("的该入口会提交")[2])
        payload = re.fullmatch(r"[\w.]+、所选([\w.]+)和按(.+)分组的([\w.]+)\[\],各组有([\w./]+)", api[1])
        if not m or not payload or m[1] not in checked[0] or m[2] != payload[2] or m[3] != verb:
            return False
        selected, key = m[1], m[2]
        attrs, codes = re.split("、|和|及", m[4]), payload[4].split("/")
        if (not _field_name_matches(selected, payload[1], terms) or attrs[0] != key
                or not (payload[3] in {"明细", "记录", "数据"} or payload[3].endswith("List"))
                or len(attrs) != len(codes) or len(set(attrs)) != len(attrs) or len(set(codes)) != len(codes)
                or not all(_field_name_matches(a, b, terms) for a, b in zip(attrs, codes, strict=True))):
            return False
    if not selected:
        return False
    for text in parsed:
        if text in requirements:
            requirements.remove(text)
            continue
        if text in results:
            results.remove(text)
            continue
        if match := re.fullmatch(rf"({_NAME})中,显式选择的({_NAME})范围与({_NAME})\2范围取交集", text):
            operation, obj, scope = match.groups()
            found = [s for s in requirements if re.fullmatch(
                re.escape(operation + "显式选" + obj[0] + "时与该" + scope + obj + "范围取交集")
                + r",空列表走查全" + re.escape(scope + obj) + "的分支", s)]
            if obj != selected or len(found) != 1:
                return False
            requirements.remove(found[0])
            continue
        if match := re.fullmatch(r"(.+)请求还要求(.+)", text):
            clause = "含" + match[1] + "的请求要求" + match[2]
            if clause not in requirements:
                return False
            requirements.remove(clause)
            continue
        if match := re.fullmatch(r"(创建|新增|修改|更新|删除|提交)结果可能是部分成功:即使有(\w+)失败,只要返回(正式\w+ID),也可能返回成功并附失败详情", text):
            clause = "有" + match[3] + "即可伴失败详情返回成功"
            if match[1] != verb or match[2] != selected or clause not in results:
                return False
            results.remove(clause)
            continue
        if match := re.fullmatch(r"(\w+)失败记录会独立保存", text):
            if match[1] != selected:
                return False
            clause = selected + "失败落独立记录且异步保存"
        elif match := re.fullmatch(r"提交后应按(.+)核对实际成功范围,并在(.+)后定位(.+)", text):
            names = re.split("、|及|和", match[1])
            for i, name in enumerate(names):
                if name.startswith("已返回的") and "正式" + name.removeprefix("已返回的") in identifiers:
                    names[i] = "已返回ID"
            suffix = "核成功集合,待" + match[2] + "后按" + match[3] + "进一步查"
            found = [s for s in results if s.endswith(suffix) and _checked_fields(s) == names
                     and s.removesuffix(suffix).startswith("用") and "," not in s.removesuffix(suffix)]
            if len(found) != 1:
                return False
            clause = found[0]
        elif match := re.fullmatch(r"(.+)前先回查(.+),避免重复提交已成功的(.+)", text):
            if match[3] not in (key, selected):
                return False
            clause = match[1] + "前回查" + match[2] + ",避免重打成功" + match[3]
        else:
            return False
        if clause not in results:
            return False
        results.remove(clause)
    # A terminal cluster of source-line locators is retained verbatim.
    locator = r"[\w/ ]{1,24}L\d+(?:[–-]\d+)?"
    return not requirements and all(re.fullmatch(rf"{locator}(?:·{locator})+", s) for s in results)


def match_passage(fact, slots, baseline, pos, number):
    """Return a unique full row. Reject competing rows even if one matches."""
    from .association_protection import _rules

    context, (header, text) = fact
    if context or header or not (_INTRO.fullmatch(text) or _DENIAL.fullmatch(text)):
        return None
    contract = _request(baseline.blocks[pos - 1], number)
    if not contract:
        return None
    stable = len(slots) == 1 and slots[0].stable
    envelope = _envelope(baseline, pos, number, stable)
    if not envelope:
        return None
    prior, context = envelope
    names = _operation_names(contract[0], prior)
    matches = []
    for slot in slots:
        if _SCOPE.search(slot.name) or _INVALID.search(slot.name):
            return None
        for (scope, (labels, row)), _, i in _rules(slot, baseline=False, all_clauses=True):
            cells = _columns(labels, row)
            if not cells or cells[0].partition(",")[0].split("→")[-1] not in names:
                if any(name in row for name in names):
                    return None
                continue
            table = table_parts(slot.blocks[i - 1])
            if scope or slot.parents[i - 1] or not table or len(table[1]) != 1:
                return None
            matches.append((slot, i, cells))
    if len(matches) != 1:
        return None
    slot, i, cells = matches[0]
    if _matches(cells, contract, prior, False) and not context:
        return slot.revision_id, i
    if stable and _matches(cells, contract, prior, True) and _procedure(cells, context, contract, dict(slot.terms)):
        return slot.revision_id, i
    return None


def describes_contract(fact):
    scope, (header, text) = fact
    return not scope and not header and bool(_NOTE.fullmatch(text))
