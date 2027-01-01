"""Bounded grammatical equivalence for whole cited rules.

Keys are local proof terms, never replacements for the authorized passage.
Keep the source order of all actions, operands, conditions and exceptions.
"""

import re

# Numeric comparisons only. A negative prefix, a different operator or a
# different unit is meaningful. In particular, never round or convert values.
_COMPARISONS = {
    "至多": ("禁止超过", "禁止高于", "禁止大于", "不得超过", "不得高于", "不得大于",
           "不超过", "不高于", "不大于", "小于等于", "小于或等于", "至多", "最多", "≤"),
    "至少": ("禁止少于", "禁止低于", "禁止小于", "不得少于", "不得低于", "不得小于",
           "不少于", "不低于", "不小于", "大于等于", "大于或等于", "至少", "最少", "≥"),
    "超过": ("大于", "超过", "高于"),
    "小于": ("小于", "少于", "低于"),
}
_LIMITS = {alias: value for value, names in _COMPARISONS.items() for alias in names}
_LIMIT = re.compile(r"(?<![不未无非勿禁])(?:" + "|".join(_LIMITS) + r")(?=[+-]?\d)")
_MODAL = re.compile(
    r"(?<![不未无非免勿何必])(?:务必|必须|须(?=[\u4e00-\u9fff])|不得|严禁|禁止|不允许|不需要|不必|"
    r"只允许|仅允许|只可(?!能)|仅可(?!能)|只限于|仅限于|只适用于|仅适用于)"
)
_MEANING = {
    "务必": "必须", "须": "必须", "不得": "禁止", "严禁": "禁止", "不允许": "禁止",
    "不需要": "无需", "不必": "无需", "只允许": "仅允许", "只可": "仅可",
    "只限于": "仅限于", "只适用于": "仅适用于",
}
# A preposed time adjunct and an embedded one may exchange places with the
# same explicit subject. Never infer a missing actor, action or object.
_EVENT = r"[^,。;:前后时]{2,24}(?:之前|之后|前|后|时)"
_DUTY = r"(?:必须|禁止|允许|无需|需要|仅可|仅允许|自动|应当|不得|可以)"
_EMBEDDED = re.compile(rf"([^,。;:在]{{1,16}})在({_EVENT})({_DUTY}.+)")
_FRONTED = re.compile(rf"在?({_EVENT}),(.+)")
_QUALIFIED = re.compile(r"(?:若|如果)([^,则]+)(?:,则?|则)(.+)")
# "将" is also a future marker. Accept it only in an explicit disposal
# construction, with both an object and a complement after the action.
_DISPOSAL = re.compile(
    rf"([^,;:]{{0,16}}{_DUTY})[把将]([^,;:]{{1,24}}?)"
    r"((?:保存到|发送至|发送到|移至|转交给|修改为|更改为|设置为|变更为).+)"
)
_CONJUNCTION = re.compile(rf",?(?:并且|且)(?={_DUTY})")
_REQUIRED = re.compile(r"(?<![不未无非免何必])需(?:要)?(?=提交|核实|核对|确认|登记|填写|检查|选择|提供|上传|保存|执行)")

_UNSAFE = re.compile(r'[×÷*=<>/+^$\[\]{}"“”「」\\]|(?<=\w)-(?=\w)')


def _phrase(text):
    if _UNSAFE.search(text):
        return text
    text = _LIMIT.sub(lambda m: _LIMITS[m[0]], text)
    text = _REQUIRED.sub("需要", text)
    text = _MODAL.sub(lambda m: _MEANING.get(m[0], m[0]), text)
    text = _CONJUNCTION.sub(",且", text)
    if match := _DISPOSAL.fullmatch(text):
        text = f"{match[1]}把{match[2]}{match[3]}"
    if match := _QUALIFIED.fullmatch(text):
        text = f"如果{match[1]},{match[2]}"
    elif match := _EMBEDDED.fullmatch(text):
        actor, event, action = match.groups()
        if not re.search(r"仅|只|不|未|非|如果|若|除|当|必须|允许|禁止|可|需|应", actor):
            text = f"{event},{actor}{action}"
    elif match := _FRONTED.fullmatch(text):
        text = f"{match[1]},{match[2]}"
    text = re.sub(r"之([前后])(?=,)", r"\1", text)
    return text


_HEADERS = {
    "计算式": "计算公式", "公式": "计算公式",
    "适用的条件": "适用条件", "例外情形": "例外情况", "限制的条件": "限制条件",
}
_RULE_COLUMNS = {
    "条件", "适用条件", "规则", "业务规则", "限制", "限制条件", "说明", "要求", "备注", "例外", "例外情况", "操作要求",
}


def _cell(label, value):
    if label not in _RULE_COLUMNS or _UNSAFE.search(value):
        return value
    # Sentence-final punctuation in a prose cell is formatting. Do not
    # change delimiters inside a calculation, identifier or data column.
    return tuple(_phrase(p) for p in re.split(r"[。;]", value.removesuffix("。")))


def equivalence_key(fact):
    """Index a whole scoped rule or each uniquely named column of a whole row."""
    context, (header, text) = fact
    if not header:
        if text.startswith("|"):
            return None
        return context, tuple(_phrase(part) for part in text.split("\n"))
    if not all(s.startswith("|") and s.endswith("|") and "\\" not in s for s in (header, text)):
        return None
    labels = [_HEADERS.get(value, value) for value in header[1:-1].split("|")]
    cells = text[1:-1].split("|")
    if len(labels) != len(cells) or len(set(labels)) != len(labels) or "" in labels:
        return None
    # Identifiers, formulae, names, units and arbitrary data cells are opaque.
    return context, tuple(sorted(
        (label, _cell(label, value))
        for label, value in zip(labels, cells, strict=True)
    ))


# A statement of insufficiency and the list of *necessary* inputs form one
# rule, even when the author uses a semicolon between them. The broad detector
# is only for grouping. Recognition for paraphrases is deliberately narrower.
INSUFFICIENT = re.compile(r"(?:单独|仅凭|仅靠)[^,，。;；]{0,40}(?:不能|无法|不会|不足以)|(?:不能|无法|不会)单独")
_PREREQUISITE = re.compile(r"^(?:还|仍|同时|另外|并)?(?:须|需(?!求|知)|必须|务必|要求|应当)")
_HEAD = re.compile(
    r"(?:(?:单独|仅凭|仅靠)([一-龥]{2,32}?)(?:不能|无法|不会|不足以)|"
    r"([一-龥]{2,32}?)(?:不能|无法|不会)单独)([一-龥]{2,32})"
)
_INPUTS = re.compile(
    r"(仍|还)?(?:必须|须|务必)(同时)?(有|具有|具备|找到|提供|包含|提交|核对|满足)([一-龥、]{5,220})"
)
_LOGIC = re.compile(
    r"不|未|无|非|免|或|且|并|例外|除|任|只|仅|均|都|全部|至少|至多|若|如果|则|之前|之后|"
    r"方可|才|可选|可能|可以|必须|须|还需|仍需|同时|先后|依次|之一|任意|每个|任一|等$"
)


def attached_requirement(previous, text):
    return bool(_PREREQUISITE.match(text) and INSUFFICIENT.search(previous))


def prerequisite_key(text):
    """Proof for one plain two-part assertion. Do not infer synonyms or actors."""
    # Preserve the entire negative predicate, including actor, action, timing,
    # directness and modality. A reordered verb or a changed object is not proof.
    pair = re.fullmatch(r"(?:因此[,，])?([一-龥]{6,72})[,，;；]([一-龥、]{6,240})。?", text)
    if not pair or not (head := _HEAD.fullmatch(pair[1])) or not (inputs := _INPUTS.fullmatch(pair[2])):
        return None
    subject, action = head[1] or head[2], head[3]
    more, simultaneous, verb, fields = inputs.groups()
    # Require one explicit final conjunction and preserve order and count.
    ends = re.split(r"以及|及|和|与", fields)
    if len(ends) != 2 or "、" in ends[1]:
        return None
    items = [*ends[0].split("、"), ends[1]]
    if any(_LOGIC.search(s) for s in (subject, action, *items)):
        return None
    if not all(2 <= len(s) <= 24 for s in items) or len(items) > 10:
        return None
    conditions = tuple(re.sub(r"^(有效|适用)的(?=.{2})", r"\1", s) for s in items)
    if len(set(conditions)) != len(conditions):
        return None
    # Do not infer simultaneous performance, or treat possession as proof of
    # a separate operation such as finding or checking the same inputs.
    if verb in {"有", "具有"}:
        verb = "具备"
    return (subject, action), (text.startswith("因此"), pair[1], more, simultaneous, verb, conditions)
