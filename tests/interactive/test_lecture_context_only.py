"""Do not offer static prototype disclaimers as evidence of execution."""

import json
from types import SimpleNamespace

import pytest
from vks_api.association_grounding import SourceSlot
from vks_api.explanation_repairs import GAP, INSTRUCTION, Support, _patch, _replacement, _request
from vks_api.service import DomainError

_LABEL = "控件核对。页面有登记按钮。"
_NOTICE = "核对时先确认当前页面。不能据此认定服务端已执行或交易已完成。"
_PATH = "原型路径为 /guide。"
_TARGET = {"route": "/", "selector": "#go", "label": "登记"}


def _lecture():
    return SimpleNamespace(
        candidate={"explanation": _LABEL, "section_ids": [], "unknowns": []},
        gaps=[SimpleNamespace(claim=_LABEL, line=0, trailing=False)],
    )


@pytest.mark.parametrize("protocol", ["responses", "chat"])
def test_only_result_bearing_prototype_passages_are_context(protocol):
    config = {"protocol": protocol, "model_id": "synthetic", "max_output_tokens": 800}
    slots = [SourceSlot(rid, "登记", (_LABEL, _NOTICE, _PATH), (0, 0, 0)) for rid in ("p", "d")]
    roles = {"p": "prototype", "d": "document"}
    body = _request(config, {"target": _TARGET}, _lecture(), slots, roles)
    system, user = body["input" if protocol == "responses" else "messages"]
    assert "context_only=true" in system["content"] and "source 和 passage 均填 0" in system["content"]
    proto, doc = json.loads(user["content"])["sources"]
    passages = [{"passage": n, "text": t} for n, t in enumerate((_LABEL, _NOTICE, _PATH), 1)]
    assert doc == {"source": 2, "name": "登记", "role": "document", "passages": passages}
    assert proto == {"source": 1, "name": "登记", "role": "prototype",
                     "passages": [passages[0], {**passages[1], "context_only": True}, passages[2]]}
    with pytest.raises(DomainError) as error:
        _patch(_lecture(), slots, [Support(gap=1, source=1, passage=2, quote=_NOTICE)], roles)
    assert error.value.code == GAP
    unresolved = _patch(_lecture(), slots, [Support(gap=1, source=0, passage=0, quote="")], roles)
    assert unresolved["unknowns"] == [_LABEL] and not unresolved["section_ids"]
    assert _replacement(_LABEL, slots[0], 1, _LABEL, "prototype") == ("登记", _LABEL)
    with pytest.raises(DomainError):
        _replacement("登记已完成。", slots[0], 1, _LABEL, "prototype")


@pytest.mark.parametrize(("role", "text"), [
    ("document", _NOTICE),
    ("prototype", _LABEL),
    ("prototype", "控件核对。页面有[提交](成功.md)按钮。"),
])
def test_unaffected_lecture_requests_retain_the_same_messages(role, text):
    config = {"protocol": "responses", "model_id": "synthetic", "max_output_tokens": 800}
    slot = SourceSlot("r", "登记", (text,), (0,))
    body = _request(config, {"target": _TARGET}, _lecture(), [slot], {"r": role})
    expected = {
        "target": _TARGET,
        "context": _LABEL,
        "gaps": [{"gap": 1, "claim": _LABEL}],
        "sources": [{"source": 1, "role": role, "name": "登记", "passages": [{"passage": 1, "text": text}]}],
    }
    assert body["input"] == [
        {"role": "system", "content": INSTRUCTION},
        {"role": "user", "content": json.dumps(expected, ensure_ascii=False)},
    ]
