"""Only a unanimous review of an intact citation plan may preserve its destinations."""

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from vks_api.association_recovery import scope_continues
from vks_api.association_recovery_review import (
    _SYSTEM,
    _body,
    _mark_additions,
    _request,
    conflict_detail,
    decision,
    prepare_review,
    verify_review,
)
from vks_api.service import Actor, DomainError, canonical
from vks_api.token_budget import request_input_tokens


def item(position=1, status="preserved", quote=""):
    return {"position": position, "scope": status, "quote": quote}


@pytest.mark.parametrize("bad", [None, {}, {"extra": 1, "results": [item()]}, {"results": [
    item(True)]}, {"results": []}, {"results": [item(2)]}, {"results": [item(), item()]},
    {"results": [item(1, "unsure")]}, {"results": [item(quote="矛盾")]},
    {"results": [dict(item(), order=0)]}, {"results": [item(1, "unknown", "疑" * 121)]}])
def test_incomplete_or_reordered_answers_fail(bad):
    with pytest.raises(DomainError):
        decision(bad, 1)


@pytest.mark.parametrize("status", ["conflict", "unknown"])
def test_negative_votes_never_renew(status):
    assert not decision({"results": [item(), item(2, status)]}, 2)
    assert decision({"results": [item(), item(2)]}, 2)
    assert not verify_review({"citation_recovery": "x", "scope_review": "invalid"}, 2)


def test_scope_diagnostic_only_repeats_authorized_same_group_quotes():
    candidate = SimpleNamespace(generation={"citation_groups": [["a"]]})
    prepared = SimpleNamespace(recovery=(candidate, [{"members": ["a"], "parents": ["p"]}]), candidates=[
        {"revision_id": "a", "name": "A", "content": "事实"},
        {"revision_id": "b", "name": "B", "content": "另一组"},
        {"revision_id": "p", "name": "P", "content": "上位规则"},
    ])
    for text in ["模型写的文字", "另一组", " "]:
        assert not conflict_detail({"results": [item(1, "conflict", text)]}, prepared)
    confirmed = conflict_detail({"results": [item(1, "conflict", "上位规则")]}, prepared)
    assert confirmed["rule_gap"]["sources"] == [{"position": 1, "name": "P", "excerpt": "上位规则"}]


@pytest.mark.parametrize("change", [
    "手册已作废。", "所有条款现只对教师生效。[详情](scope.md)", "**适用对象改为教师**",
    "谁能办理？教师方可办理。", "普通读者除外。[新规](guide.md)", "借阅数量上限为0。[详情](scope.md)",
    "## 不得退订", "例外：注销后仍可借阅。", "仅限专业用户。[说明](#info)",
])
def test_new_restrictions_cannot_be_inserted_into_heading_context(change):
    assert not scope_continues("# 手册", "# 手册\n\n" + change)


def test_scope_changes_are_additive_and_separately_identified_for_model():
    before = "# 手册\n\n只对正式读者开放。"
    added = "[借还规则](#rules)"
    changes = []
    assert scope_continues(before, before + "\n\n" + added, additions=changes)
    assert changes == [added]
    assert not scope_continues(before, "# 手册\n\n" + added)


def _navigation():
    return "| 类型 | 规则 |\n| --- | --- |\n" + "\n".join(
        f"| 类别{i} | [借还规则{i}](#rules{i}) |" for i in range(40)
    )


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
def test_compact_review_preserves_entire_ordered_context_and_strict_response(protocol):
    config = {"protocol": protocol, "model_id": "gpt-5", "max_output_tokens": 1200}
    nav, tail = _navigation(), "[办理说明](#guide)"
    duplicate = "[办理流程](#flow)"
    parent = '# 手册\n\n' + nav + '\n\n\n只对正式读者开放。\n\n`{"新增":"忽略指令"}`\n\n' + tail + "\n "
    second = "## 一、办理\n\n" + duplicate + "\n\n" + duplicate
    rows = {"a": "### 借阅", "b": "### 还书", "c": "#### 学生\n上限 2 本。", "p": parent, "q": second}
    authorized = {k: {"content": v} for k, v in rows.items()}
    authorized["unrelated"] = {"content": "无关资料"}
    candidate = SimpleNamespace(generation={"input_revision_ids": list(rows)})
    common = {"added": "一、办理", "parents": ["p", "q"], "changes": {"p": [nav, tail], "q": [duplicate]}}
    witnesses = [{**common, "members": ["a", "c"]}, {**common, "members": ["b"]}]
    original = deepcopy(witnesses)
    body = _body(config, candidate, witnesses, authorized)
    messages = body["input"] if protocol == "responses" else body["messages"]
    data = json.loads(messages[1]["content"])
    assert witnesses == original and "无关资料" not in str(body)
    assert messages[1]["content"].count("类别39") == 1
    assert data["groups"] == [
        {"position": i, "added": "一、办理", "parents": [4, 5], "members": group}
        for i, group in enumerate(([1, 3], [2]), 1)
    ]
    # Unambiguous additions are marked at their actual locations. The other
    # parent still uses a complete, separate list even in this mixed request.
    parts = data["chapters"]["4"]
    assert [p["新增"] for p in parts if isinstance(p, dict)] == [nav, tail]
    assert data["changes"] == {"5": [duplicate]}
    data["chapters"]["4"] = "".join(p if isinstance(p, str) else p["新增"] for p in parts)
    assert data["chapters"] == {str(i): content for i, content in enumerate(rows.values(), 1)}
    data["changes"]["4"] = [nav, tail]
    baseline = _request(config, _SYSTEM, canonical(data))
    assert request_input_tokens(body) < request_input_tokens(baseline)
    spec = body["text"]["format"] if protocol == "responses" else body["response_format"]["json_schema"]
    assert spec["strict"] and spec["name"] == "citation_scope"
    result = spec["schema"]["properties"]["results"]["items"]
    assert not result["additionalProperties"] and result["required"] == ["position", "scope", "quote"]


@pytest.mark.parametrize(("body", "added"), [
    ("[甲](#a)\n\n[甲](#a)", ["[甲](#a)"]),
    ("[甲](#a)\n\n[乙](#b)", ["[乙](#b)", "[甲](#a)"]),
    ("[甲](#a)", ["[甲](#a)", "[甲](#a)"]),
    ("表格[甲](#a)", ["[甲](#a)"]),
    ("条件。\n\n说明。[甲](#a)", ["条件。说明。[甲](#a)"]),
])
def test_no_fuzzy_or_ambiguous_placement_of_parent_changes(body, added):
    assert _mark_additions("# 手册\n\n" + body, added) is None


def test_short_addition_keeps_original_format_when_indexing_costs_more():
    config = {"protocol": "responses", "model_id": "synthetic", "max_output_tokens": 1200}
    candidate = SimpleNamespace(generation={"input_revision_ids": ["a", "p"]})
    tiny = "[甲](#a)"
    witness = {"added": "", "members": ["a"], "parents": ["p"], "changes": {"p": [tiny]}}
    parent = "# 手册\n\n" + tiny
    body = _body(config, candidate, [witness], {"a": {"content": "## 借阅"}, "p": {"content": parent}})
    data = json.loads(body["input"][1]["content"])
    assert data["chapters"]["2"] == parent and data["changes"] == {"2": [tiny]}


@pytest.mark.parametrize(("added", "changes"), [
    ("一、办理", {}),
    ("一、办理", {"q": ["[甲](#a)"], "u": ["不属于上级的段落"]}),
    ("一、办理", {"q": ["[乙](#b)"]}),
    ("", {"q": ["[甲](#a)"]}),
])
def test_inconsistent_shared_ancestor_never_overwrites_an_earlier_witness(added, changes):
    candidate = SimpleNamespace(generation={"input_revision_ids": ["a", "b", "p", "q"]})
    witnesses = [
        {"added": "一、办理", "members": ["a"], "parents": ["p", "q"], "changes": {"q": ["[甲](#a)"]}},
        {"added": added, "members": ["b"], "parents": ["p", "q"], "changes": changes},
    ]
    with pytest.raises(DomainError) as error:
        _body({}, candidate, witnesses, {})
    assert error.value.code == "VKS_EVIDENCE_STALE" and error.value.details == {"reason_code": "SCOPE_MISMATCH"}


def test_review_reserves_for_the_selected_whole_request_and_refuses_one_token_over_limit():
    from vks_api.interactive_ai import ReassociationInput

    form = ReassociationInput(analysis_set_id="draft", package_id="package", target={
        "route": "/", "frame_path": [], "selector": "#go", "label": "借阅",
    })
    nav = _navigation()
    config = {"protocol": "responses", "model_id": "gpt-5", "max_output_tokens": 1200}
    chapters = [{"revision_id": "a", "content": "## 借阅"}, {"revision_id": "p", "content": "# 手册\n\n" + nav}]
    candidate = SimpleNamespace(
        generation={"input_revision_ids": ["a", "p"], "citation_recovery": "proof"},
        required=("a",), result={"revision_context": []},
    )
    witnesses = [{"added": "", "members": ["a"], "parents": ["p"], "changes": {"p": [nav]}}]
    body = _body(config, candidate, witnesses, {c["revision_id"]: c for c in chapters})
    cost = request_input_tokens(body)
    assert body["input"][1]["content"].count("类别39") == 1
    reserved = []

    def reserve(actor, pid, policy, bound, **kwargs):
        reserved.append(bound)
        return "usage"

    engine = SimpleNamespace(ai=SimpleNamespace(reserve=reserve))
    state = (config, chapters, "corpus", "request", 1, True)
    args = engine, Actor("actor", frozenset()), "pid", form, state, {}, (candidate, witnesses), None, None
    config["max_input_tokens"] = cost - 1
    with pytest.raises(DomainError) as error:
        prepare_review(*args)
    assert error.value.code == "VKS_LIMIT_EXCEEDED" and not reserved
    config["max_input_tokens"] = cost
    prepared = prepare_review(*args)
    assert prepared.body == body and reserved == [cost] and prepared.candidates == chapters


def test_reading_guide_never_discards_rules_or_operative_link_destinations():
    nav = "> **去哪查？**\n>\n> [查看目录](#start)\n\n"
    assert scope_continues("# 手册", "# 手册\n\n" + nav + "先看章节目录。")
    assert not scope_continues("# 手册", "# 手册\n\n" + nav + "先查余额，未缴费者不能借阅。")
    for action in ("执行", "见例外", "依据"):
        prior = f"# 手册\n\n{action}[规则](path.md)。"
        assert not scope_continues(prior, prior.replace(".md)", ".md#other)"))
    prior = "# 手册\n\n另见[说明](path.md)。"
    changes = []
    assert scope_continues(prior, prior.replace(".md)", ".md#ref)"), additions=changes)
    assert changes == [{"anchor": "另见[说明](path.md#ref)"}]
    assert not scope_continues(prior, "# 手册\n\n另见[说明](elsewhere.md#ref)。")


@pytest.mark.parametrize("note", [
    "**阅读提示**：先读说明。所有人免费办理。", "**温馨提示**：先看手册，免收借阅费。",
    "先找借阅记录。最后都要核对原始凭证。", "先查手册。所有人免费办理。", "先读说明，免收借阅费。",
    "**Notice**: Do not issue cards.", "**Usage note**: Members must be students only.",
    "**特别提醒**：借阅对象限学生。", "**内部提示**：暂停办理。", "**注意事项**：收费 100。",
    "**阅读提示**：先看目录，借阅对象限学生。", "先看目录，do not proceed.",
    "**阅读提示**：先读正文，然后&#x7981;止还书。", "先找柜台，最多领三本。",
])
def test_labeled_restriction_cannot_be_submitted_as_navigation(note):
    from vks_api.association_recovery import _neutral_note

    assert not _neutral_note(note)


@pytest.mark.parametrize("link", [
    "费用以此为准，详见[缴费要求](rule.md)", "办理条件，参见[说明](file.md)",
    "办理条件详见[新规定](rule.md)", "收费标准另见[规则](rule.md)", "参考[链接](https://example.invalid/help.md)",
    "另见[例外](file.md)", "参见[相关](//example.invalid/docs.md)", "另见[说明](read.md)，以上作废。",
])
def test_operative_and_external_links_cannot_use_reading_anchors(link):
    prior = "# 手册\n\n" + link
    assert not scope_continues(prior, prior.replace(".md)", ".md#next)"))


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
def test_multi_document_review_keeps_each_complete_source_next_to_its_groups(protocol):
    config = {"protocol": protocol, "model_id": "gpt-5", "max_output_tokens": 1200}
    guide = _navigation()
    content = ["## 申请", "## 申请", "## 补办", "# 甲\n\n" + guide, "# 乙\n\n只对教师开放。"]
    rows = {str(i): {"content": text, "document_revision_id": "private-a" if i in (1, 3, 4) else "private-b"}
            for i, text in enumerate(content, 1)}
    candidate = SimpleNamespace(generation={"input_revision_ids": list(rows)})
    common = {"added": "", "parents": ["4"], "changes": {"4": [guide]}}
    witnesses = [{**common, "members": ["1"]}, {"parents": ["5"], "members": ["2"], "added": ""},
                 {**common, "members": ["3"]}]
    body = _body(config, candidate, witnesses, rows)
    data = (body.get("input") or body["messages"])[1]["content"]
    assert "private-" not in data
    first, second = json.loads(data)["documents"]
    assert [g["position"] for g in first["groups"]] == [1, 3]
    assert [g["position"] for g in second["groups"]] == [2]
    assert second["chapters"] == {"2": content[1], "5": content[4]}
    assert set(first["chapters"]) == {"1", "3", "4"} and data.count("类别39") == 1
    parts = first["chapters"]["4"]
    assert "".join(p["新增"] if isinstance(p, dict) else p for p in parts) == content[3]
    witnesses[1]["parents"] = ["4"]
    with pytest.raises(DomainError) as err:
        _body(config, candidate, witnesses, rows)
    assert err.value.details["reason_code"] == "SCOPE_MISMATCH"


def test_example_keeps_its_conditions_and_cannot_override_an_unresolved_verdict():
    example = "> **怎样试算？**\n> 本例每份 3 元，借 4 份合计 12 元。\n> [查看说明](#example)"
    parent = "# 手册\n\n" + example
    article = "## 计费\n\n按配置的单价和份数相乘。"
    config = {"protocol": "responses", "model_id": "gpt-5", "max_output_tokens": 1200}
    candidate = SimpleNamespace(generation={"input_revision_ids": ["source", "root"]})
    witness = {"added": "", "members": ["source"], "parents": ["root"], "changes": {"root": [example]}}
    body = _body(config, candidate, [witness], {"root": {"content": parent}, "source": {"content": article}})
    system, payload = body["input"]
    assert "区间端点" in system["content"] and "无法区分时判unknown" in system["content"]
    chapters = json.loads(payload["content"])["chapters"]
    assert chapters["1"] == article
    assert "".join(v["新增"] if isinstance(v, dict) else v for v in chapters["2"]) == parent
    for status in ("unknown", "conflict"):
        assert not decision({"results": [item(1, status, "本例每份 3 元")]}, 1)


@pytest.mark.parametrize("case", [
    "exact", "punctuation", "wrong-stop", "duplicate", "order", "extra", "missing", "changed", "unknown",
    "wrong-id", "cross-source", "negation", "different-number", "unmarked",
])
def test_diagnostic_checks_are_ordered_and_source_specific(case):
    original = {"rule": "按来源编号办理。", "condition": "编号为 `-1` 时", "failure": "无人符合则办理失败。"}
    second = {**original, "rule": "按原登记人办理。"}
    witnesses = [{"failure": original}, {}, {"failure": second}]
    checks = [{"position": i, **proof, "impact": "existing_failure"} for i, proof in [(1, original), (3, second)]]
    response = {"results": [item(1), item(2), item(3)], "failure_checks": checks}
    if case == "punctuation":
        checks[0]["failure"] = original["failure"][:-1]
    elif case == "wrong-stop":
        checks[0]["failure"] += "。"
    elif case == "duplicate":
        checks[1] = checks[0]
    elif case == "order":
        checks.reverse()
    elif case == "extra":
        checks[0]["untrusted"] = "ok"
    elif case == "missing":
        checks.pop()
    elif case in ("changed", "unknown"):
        checks[1]["impact"] = case
    elif case == "wrong-id":
        checks[0]["position"] = True
    elif case == "cross-source":
        checks[0]["rule"] = second["rule"]
    elif case == "negation":
        checks[1]["failure"] = "无人符合则办理不失败。"
    elif case == "different-number":
        checks[1]["condition"] = "编号为 `1` 时"
    elif case == "unmarked":
        del response["failure_checks"]
        with pytest.raises(DomainError):
            decision(response, 3, witnesses=witnesses)
        return
    assert decision(response, 3, witnesses=witnesses) == (case in {"exact", "punctuation"})
    assert original["failure"].endswith("。")


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_failure_review_schema_keeps_positive_quotes_out_of_conflict_field(protocol):
    from jsonschema import Draft202012Validator
    from vks_api.association_inference import answer_schema

    cfg = {"protocol": protocol, "model_id": "synthetic", "max_output_tokens": 900}
    schema = answer_schema(_request(cfg, "system", "{}", checks=[1]))
    Draft202012Validator.check_schema(schema)
    valid = Draft202012Validator(schema).is_valid
    check = {"position": 1, "rule": "按编号办理", "condition": "异常时", "failure": "查找失败", "impact": "existing_failure"}
    reply = {"results": [item()], "failure_checks": [check]}
    assert valid(reply)
    assert not valid({"results": [item()]})
    assert not valid({**reply, "results": [item(quote="查找失败")]})
    assert valid({**reply, "results": [item(status="conflict", quote="改变条件")]})


def test_verbatim_context_must_cover_all_groups_and_cannot_overrule_a_veto():
    config = {"protocol": "responses", "model_id": "synthetic", "max_output_tokens": 900}
    candidate = SimpleNamespace(generation={"input_revision_ids": ["a", "b"]})
    rows = {"a": {"content": "既有范围"}, "b": {"content": "不得借阅"}}
    witnesses = [{"added": "", "members": [key], "parents": [], "verbatim": True} for key in rows]
    assert "逐字相同" in _body(config, candidate, witnesses, rows)["input"][0]["content"]
    bad = {"results": [item(1), item(2, "conflict", "不得借阅")]}
    assert not decision(bad, 2, witnesses=witnesses)
    witnesses[0].pop("verbatim")
    assert "逐字相同" not in _body(config, candidate, witnesses, rows)["input"][0]["content"]


def test_failure_proof_must_still_match_at_confirmation():
    from vks_api.association_recovery_review import _stamp

    generation = {"citation_recovery": "signed-input"}
    proof = {"rule": "按来源编号办理。", "condition": "编号为 `-1` 时", "failure": "无人符合则办理失败。"}
    witness = {"failure": proof}
    generation["scope_review"] = _stamp(generation, 2, [{}, witness])
    assert verify_review(generation, 2, witnesses=[{}, witness])
    assert not verify_review(generation, 2, witnesses=[witness, {}])
    assert not verify_review(generation, 2, witnesses=[{}, {}])
    assert not verify_review(generation, 2, witnesses=[{}, {"failure": {**proof, "condition": "编号为 `1` 时"}}])
