"""Repeated syntax must not carry permissions, source positions or conclusions."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from vks_api import business_graph_supplements as supplement
from vks_api import graph_gap_migration as migration
from vks_api import graph_gap_rules as rules
from vks_api.graph_parse_cache import ParseCache
from vks_api.prototype_previews import PrototypePreviews
from vks_api.service import DomainError

from tests.interactive.test_business_graph_supplements import gap, manifest


def test_cached_markdown_rebuilds_visible_sections_and_revision_membership(monkeypatch):
    monkeypatch.setattr(migration, "_block_syntax", ParseCache(3, 65536))
    monkeypatch.setattr(supplement, "_gap_syntax", ParseCache(3, 8192))
    release, page, key = uuid4(), "a" * 64, "b" * 64
    header = manifest("example", release, "v7", page)
    body = gap(key, "待验证")
    doc = SimpleNamespace(entity_id="e", content=header + body)
    anchor = SimpleNamespace(id="h", content=body[body.index("## "):body.index("### ")],
                             metadata_json={"heading_path": ["question"]})
    child = SimpleNamespace(id="old", content="第一版", metadata_json={"heading_path": ["question", "answer"]})
    session = SimpleNamespace(get=lambda *args: None)
    service = supplement.GraphSupplements(SimpleNamespace(links=SimpleNamespace(service=object())))
    loads = []

    def sections(s, actor, pid, choices, entity, revision):
        loads.append((actor, child.id))
        return [anchor, child], {"h", child.id} if actor == "owner" else {"h"}

    monkeypatch.setattr(service, "_sections", sections)
    target = "example", release, page, key

    def read(actor):
        return migration._blocks(service, session, actor, "p", {}, doc)

    original = read("owner")
    assert original[target][0] == {"h", "old"}
    raw = doc.content.encode()
    with pytest.raises(TypeError):
        migration._parsed_blocks(raw)[2][key] = "changed"
    with monkeypatch.context() as guard:
        guard.setattr(supplement, "_supplement_blocks", lambda raw: pytest.fail("reparsed document"))
        guard.setattr(supplement, "_fields", lambda *args: pytest.fail("reparsed gap"))
        assert read("restricted") == {}
        child.id = "new"
        assert read("owner")[target][0] == {"h", "new"}
    assert loads == [("owner", "old"), ("restricted", "old"), ("owner", "new")]
    doc.content = doc.content.replace("人工记录", "修订记录")
    assert read("owner")[target][1] != original[target][1]
    doc.content = header.replace("模块键", "缺失字段") + body
    with pytest.raises(DomainError, match="清单"):
        read("owner")
    assert migration._block_syntax.get(doc.content.encode()) is None


def test_oversize_markdown_and_invalid_headers_do_not_displace_small_entries(monkeypatch):
    monkeypatch.setattr(migration, "_block_syntax", ParseCache(1, 128 * 1024))
    monkeypatch.setattr(supplement, "_gap_syntax", ParseCache(1, 8192))
    header = manifest("example", uuid4(), "v4", "a" * 64)
    key = "e" * 64
    body = gap(key, "待验证")
    anchor = body[body.index("## "):body.index("### ")]
    raw = (header + body).encode()
    large = raw + b"q" * 65536
    small = migration._parsed_blocks(raw)
    assert migration._parsed_blocks(large)[2][key].endswith("q")
    assert migration._parsed_blocks(raw) is small
    parsed = supplement.parse_gap(anchor)
    assert parsed[0] == key
    assert supplement.parse_gap(anchor + "x" * 4096) == parsed
    assert supplement.parse_gap(anchor.replace("缺口编号", "原编号")) is None
    assert supplement.parse_gap(anchor) is parsed


def test_warm_passage_preserves_conflict_order_paths_and_conditions(monkeypatch):
    monkeypatch.setattr(rules, "_passage_syntax", ParseCache(8, 4096))
    source = "冻结期间禁止释放库存。\n解冻后允许释放库存。"
    assert rules.find_conflict(["冻结期间禁止释放库存"], [source]) is None
    cached = rules._passage_syntax.get(source)
    assert cached
    quotes = ["冻结期间允许打印清单", "冻结期间允许释放库存"]
    for i in (0, 2):
        q, match = rules.find_conflict(quotes, [""] * i + [source, source],
                                      paths=["unused"] * i + [f"where-{i}", "later"])
        assert (q.index, q.text) == (1, quotes[1])
        assert (match.index, match.path, match.text) == (i, f"where-{i}", "冻结期间禁止释放库存")
        assert rules._passage_syntax.get(source) is cached
    assert rules.find_conflict(quotes, [source.replace("冻结期间", "取消后")]) is None
    assert rules.find_conflict(["解冻后禁止释放库存"], [source])[1].text == "解冻后允许释放库存"


def test_stopped_scan_never_publishes_a_partial_rule_list(monkeypatch):
    monkeypatch.setattr(rules, "_passage_syntax", ParseCache(8, 4096))
    text = "禁止释放库存。禁止提交订单。"
    assert rules.find_conflict(["允许释放库存"], [text])
    assert rules._passage_syntax.get(text) is None
    assert rules.find_conflict(["允许提交订单"], [text])[1].text == "禁止提交订单"
    assert list(rules._passage_claims(text)) == list(rules._claims(text))
    assert rules._passage_syntax.get(text)
    assert rules.find_conflict(["允许提交订单"], [text])[1].text == "禁止提交订单"


@pytest.mark.parametrize("text", ["禁止提交订单。" * 3000, "禁止打印。" * 2000])
def test_long_or_dense_evidence_is_checked_to_the_end_without_retention(monkeypatch, text):
    monkeypatch.setattr(rules, "_passage_syntax", ParseCache(8, 2 * 1024 * 1024))
    text += "禁止释放库存。"
    assert list(rules._passage_claims(text)) == list(rules._claims(text))
    assert rules._passage_syntax.get(text) is None
    assert rules.find_conflict(["允许释放库存"], [text])[1].text == "禁止释放库存"


@pytest.mark.parametrize("prefix", ["", "按", "依据", "使用", "通过", "根据"])
def test_operation_prefilter_keeps_instrument_and_scope(prefix):
    compact = rules.Rule("入库后", "仓库查询", True, "经办人")
    full = prefix + "仓库编号查询库存"
    opposite = rules.Rule("入库时", full, False, "经办人")
    assert compact.opposes(opposite) and opposite.opposes(compact)
    assert not compact.opposes(rules.Rule("入库前", full, False, "经办人"))
    assert not compact.opposes(rules.Rule("入库时", full, False, "审核人"))
    assert not compact.opposes(rules.Rule("入库时", "删除" + full, False, "经办人"))
    assert rules.Rule("", "查询库存", True).opposes(rules.Rule("", "查询可用库存", False))


def test_overview_shares_pages_only_after_authorization_and_package_lookup(monkeypatch):
    previews = PrototypePreviews.__new__(PrototypePreviews)
    session = SimpleNamespace(info={"vks_read_only": True})
    package = {"id": "a", "package_key": "pkg", "revision_id": "r1", "sha256": "b" * 64, "format": "html"}
    checks = []
    registered = []

    def packages(s, actor, pid, choices, **kwargs):
        return [dict(package)] if choices else []

    def visible(s, actor, pid, selected):
        checks.append((actor, selected["revision_id"]))
        return actor == "owner"

    def pages(s, selected):
        registered.append(selected["revision_id"])
        return [{"page_ref": selected["revision_id"], "frame_path": ["root"]}]

    previews.links = SimpleNamespace(_packages=packages)
    monkeypatch.setattr(previews, "_package_visible", visible)
    monkeypatch.setattr(previews, "_registered_pages", pages)
    shared = {}

    def read(actor="owner", choice="chosen", targets=shared):
        return list(previews._html_pages(session, actor, "p", choice, shared_targets=targets))

    first, = read()
    assert read(choice="other")[0] is first
    assert read("restricted") == [] and read(choice=None) == []
    assert checks == [("owner", "r1"), ("owner", "r1"), ("restricted", "r1")]
    assert read(targets={})[0] is not first
    independent, = read(targets=None)
    independent.page["frame_path"].append("new")
    assert first.page["frame_path"] == ["root"]
    package["name"] = "different"
    assert read()[0].package["name"] == "different"
    package["revision_id"] = "r2"
    assert read()[0].page["page_ref"] == "r2"
    assert registered == ["r1", "r2"]
    session.info.clear()
    assert read()[0] is not read()[0]
