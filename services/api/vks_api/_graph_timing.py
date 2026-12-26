"""Literal, clause-local event and timing matches for graph coverage."""

import re
from dataclasses import dataclass
from decimal import Decimal

from .graph_gap_rules import _VERBS

WHEN = re.compile(r"什么时(?:间|点|候|刻|机)|何时|几时")
TIME_NAME = re.compile(r"(.{2,})(?:时间|时点|时机|时刻)$")
_VERB = re.compile(_VERBS + r"|回写|刷新|发布|生效|入库|出库|触发|开通|完成|到账|执行|展示|显示|出现|可见|可用")
_VISIBLE = re.compile(r"看到|看见|见到|查看|查到|可见|显示|展示|出现")
_EVENT = re.compile(r"(?P<name>[\w]{2,40}?)(?:之|以)?(?P<order>[前后]|(?<![小即同定实])时)(?![间点候刻机])")
_NUMBER = r"(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万]+)"
_HOUR = r"(?:[01]?\d|2[0-3])"
_HAN_HOUR = r"(?:[零一二两三四五六七八九]|十[一二三四五六七八九]?|二十[一二三]?)"
_CLOCK = rf"(?:(?P<clock>{_HOUR}):[0-5]\d(?::[0-5]\d)?|(?P<hour>{_HOUR}|{_HAN_HOUR})[点时](?:[0-5]?\d分)?)"
_INTERVAL = rf"(?P<low>{_NUMBER})(?:(?:至|到|[-~])(?P<high>{_NUMBER}))?(?:毫秒|秒|分钟|小时|天|工作日|周|个月|年|日)(?:内|前|后)?"
_VALUE = re.compile(
    r"(?:每(?:天|日|周[一二三四五六日]?|月|小时)|当日|次日|翌日|当天)?(?P<period>上午|下午|晚上|凌晨)?"
    rf"{_CLOCK}|当日|次日|翌日|当天|立即|即时|实时|同步执行|{_INTERVAL}"
)
_ASSIGN = re.compile(r"^(?:[:=]|为|是|设为|设置为|配置为|定为|固定为|安排在)+")
_UNCERTAIN = re.compile(
    r"不|未|无|若|如(?:果|遇)|假设|补充|(?<!规)则|待|禁止|严禁|不得|可能|预估|预计|拟|计划|示例|举例|"
    r"观测|观察|实测|样本|日志|本次|某次|曾经|记录于|尚需|请确认|仅供|暂定|假定|待核对|重试|超时"
)


@dataclass(frozen=True)
class Timing:
    subject: str
    action: str
    trigger: str = ""


def split_event(name):
    """Keep the complete object. Two names with the same suffix need not coincide."""
    for match in _VERB.finditer(name):
        if match.end() == len(name):
            return name[:match.start()], match[0]
        if not match.start():
            return name[match.end():], match[0]
    return "", name


def timing_questions(part, context):
    ask = WHEN.search(part)
    if not ask:
        return
    before = part[:ask.start()].removeprefix("请问")
    after = re.sub(r"^(?:才|就|将|可以|能够|能|会|可(?!见|用)|开始)+", "", part[ask.end():])
    trigger = ""
    if event := _EVENT.match(before):
        trigger = event[0]
        before = before[event.end():]
    elif _EVENT.fullmatch(context):
        trigger = context
    body = (before + after).replace("的", "")
    if location := re.fullmatch(r"在?(.+?)(?:中|里|上)(?:" + _VISIBLE.pattern + r")(?:结果|记录|数据)?", body):
        subject, action = location[1], "可见"
    elif visible := _VISIBLE.match(body):
        subject, action = body[visible.end():], "可见"
    elif visible := re.fullmatch(r"(.+?)(?:" + _VISIBLE.pattern + r")(?:结果|记录|数据)?", body):
        subject, action = visible[1], "可见"
    else:
        subject, action = split_event(body)
    for item in re.split(r"以及|和|与|及", subject):
        yield Timing(item, action, trigger)


def _same_trigger(raw, trigger):
    # A bare event can be qualified as successful. Never drop a result
    # explicitly supplied by the question, or reverse before and after.
    event, expected = _EVENT.fullmatch(raw), _EVENT.fullmatch(trigger)
    return (event and expected and event["order"] == expected["order"]
            and event["name"] in (expected["name"], expected["name"] + "成功", expected["name"] + "完成"))


def _number(raw):
    if raw[0].isdigit():
        return Decimal(raw)
    digits = "零一二三四五六七八九"
    raw = raw.replace("两", "二").replace("〇", "零")
    if re.fullmatch(r"[零一二三四五六七八九]", raw):
        return digits.index(raw)
    if re.fullmatch(r"[一二三四五六七八九]?十[一二三四五六七八九]?", raw):
        high, low = raw.split("十")
        return digits.index(high or "一") * 10 + digits.index(low or "零")
    return None


def _value(raw, trigger):
    """Keep the trigger and schedule together so competing times cannot be merged."""
    raw = raw.removeprefix("在").removeprefix("于")
    event = ""
    if raw and not _VALUE.fullmatch(raw):
        match = _EVENT.match(raw)
        if not match or (trigger and not _same_trigger(match[0], trigger)):
            return None
        # An ill-formed clock or range ending in 时/后 is not a business event.
        if re.search(r"[\d零〇一二两三四五六七八九十]|分钟|小时|工作日", match["name"]):
            return None
        event, raw = match[0], raw[match.end():]
        if not raw:
            return event, ""
    value = _VALUE.fullmatch(raw)
    if not value:
        return None
    if value["high"]:
        low, high = _number(value["low"]), _number(value["high"])
        if low is None or high is None or low > high:
            return None
    if period := value["period"]:
        hour = _number(value["hour"] or value["clock"])
        if hour is None or hour > 12 or (hour == 0 and period in ("下午", "晚上")):
            return None
    return event, raw


def with_condition(timing, previous, binding):
    if binding is None or not _EVENT.fullmatch(previous):
        return binding
    if binding[0] or (timing.trigger and not _same_trigger(previous, timing.trigger)):
        return None
    return previous, binding[1]


def time_binding(timing, part):
    """Accept a time beside the requested predicate, never an arbitrary prefix."""
    if not timing.action or _UNCERTAIN.search(part):
        return None
    subject, action = timing.subject, timing.action
    actions = ("可见", "显示", "展示", "出现") if action == "可见" else (action,)
    for verb in actions:
        # Anchoring both ends avoids treating an action involving a different
        # object, a retry deadline or a field format as the requested time.
        for name in {subject + verb, verb + subject}:
            if part.startswith(name):
                tail = part[len(name):]
                if label := re.match(r"时间|时点|时机|时刻", tail):
                    tail = tail[label.end():]
                    if not _ASSIGN.match(tail) and not tail.startswith(("在", "于")):
                        continue
                if (value := _value(_ASSIGN.sub("", tail), timing.trigger)) is not None:
                    return value
            if part.endswith(name) and (value := _value(part[:-len(name)], timing.trigger)) is not None:
                return value
        if (subject and part.startswith(subject) and part.endswith(verb)
                and (value := _value(part[len(subject):-len(verb)], timing.trigger)) is not None):
            return value
    return None


# A contraction has to name the exact business object specified by the
# question and its rule. Never infer an alias from a shared final character.
_SHORT_OUTCOMES = {("票据", "出票"): "生成"}
_OUTCOME = re.compile(r"生成|显示|展示|发布|出具|开具|提供|可查看|可查询|可见|可用|生效")
_RULE_LABEL = re.compile(r"(?:触发|生成|生效)(?:规则|条件|策略)(?:为|是|要求|:|=)?")
_RULE_MODIFIER = re.compile(r"立即|即时|马上|即刻|自动|即可|才|就")


def _consequence(name, text, *, subject_first):
    """Read only a complete positive action on the requested object."""
    if not subject_first and text.startswith(name):
        subject_first = True
        text = text[len(name):]
    if not subject_first and text.startswith("系统") and not text[2:].startswith(name):
        text = text[2:]
    text = text.removeprefix("会")
    # Keep an asserted delay distinct from an immediate result.
    if match := _RULE_MODIFIER.match(text):
        delay = "立即" if match[0] in ("立即", "即时", "马上", "即刻", "即可") else ""
        # 即可查看 carries both immediate availability and the modal 可.
        text = text[match.end() - 1:] if match[0] == "即可" else text[match.end():]
        text = text.removeprefix("自动")
    elif match := _VALUE.match(text):
        delay = match[0]
        if not _value(delay, ""):
            return None
        text = text[match.end():]
    else:
        delay = ""
    if subject_first:
        action = text
    elif (name, text) in _SHORT_OUTCOMES:
        action = _SHORT_OUTCOMES[name, text]
    elif text.endswith(name):
        action = text[:-len(name)]
    elif text.startswith(name):
        action = text[len(name):]
    else:
        return None
    if _OUTCOME.fullmatch(action):
        return action, delay
    return None


def rule_binding(timing, part, previous=""):
    """Bind an event, its order and a positive outcome in the same statement.

    A rule heading is optional. When a clause is elliptical, only an event
    immediately preceding it in the same scope can supply the trigger.
    """
    name = timing.subject
    if not name or _UNCERTAIN.search(part):
        return None
    subject_first = False
    event = _EVENT.fullmatch(previous)
    if part.startswith(name):
        tail = part[len(name):]
        if label := _RULE_LABEL.match(tail):
            part = tail[label.end():]
        elif event or tail.startswith(("在", "于")):
            part, subject_first = tail, True
    candidate = part.removeprefix("在").removeprefix("于")
    if event:
        if _UNCERTAIN.search(previous):
            return None
    else:
        event = _EVENT.match(candidate)
        if not event:
            return None
        candidate = candidate[event.end():]
    if timing.trigger and not _same_trigger(event[0], timing.trigger):
        return None
    outcome = _consequence(name, candidate, subject_first=subject_first)
    if outcome is not None:
        return event[0], outcome
    return None
