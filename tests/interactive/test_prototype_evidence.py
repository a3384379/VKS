import base64
import gzip
import json

from vks_api.prototype_evidence import inspect_pages, labels


def pack(path, modules):
    payload = {"pages": {"example.html": {"html": f'<script>mount("{path}")</script>'}}}
    bundle = '__REAL_SFC_BUNDLES__["demo"]=' + json.dumps({"modules": modules}, ensure_ascii=False)
    return b"".join(
        b'<script id="prototypePack'
        + key
        + b'" type="application/octet-stream">'
        + base64.b64encode(gzip.compress(body.encode()))
        + b"</script>"
        for key, body in [(b"Payload", json.dumps(payload)), (b"Resource-0", bundle)]
    )


def test_exact_route_template_and_single_parent_only():
    path = "stock/pick.vue"
    modules = {
        path: {"template": '<form title="货位选择"><button>确认领用</button></form>', "code": "本地代码"},
        "other/pick.vue": {"template": "<p>不同业务</p>"},
        "parent.vue": {"template": "<h1>仓储管理</h1>", "imports": [{"resolved": path}]},
    }
    assert inspect_pages(pack(path, modules), ["/example.html", "/other.html"]) == {
        "/example.html": (["货位选择", "确认领用"], ["仓储管理"], [])
    }
    modules["second.vue"] = modules["parent.vue"]
    assert inspect_pages(pack(path, modules), ["/example.html"])["/example.html"][1] == []
    assert inspect_pages(pack("unknown/pick.vue", modules), ["/example.html"]) == {}


def test_no_script_expression_or_demo_input_as_caption():
    assert labels(
        '<script>秘密代码</script><!--内部备注--><input value="模拟数据">'
        "<p>{{动态字段}}</p><b>单据编号</b><i>单据编号</i>"
    ) == ["单据编号"]


def test_refuse_ambiguous_module_and_damaged_archive():
    from vks_api.prototype_evidence import inspect_safely

    template = {"template": "<p>单据编号</p><b>开始时间</b>"}
    raw = pack('one.vue");mount("two.vue', {"one.vue": template, "two.vue": template})
    assert inspect_safely(raw, ["/example.html"]) == {}
    assert inspect_safely(b'<script id="prototypePackPayload">H4sIAAAAAA==</script>', ["/example.html"]) == {}


def test_marker_scope_includes_package_and_full_route():
    from vks_api.prototype_evidence import marker

    assert (
        len(
            {
                marker({"package_id": name, "target": {"route": path}})
                for name in ("first", "second")
                for path in ("root/a.html", "other/a.html")
            }
        )
        == 4
    )


def test_structural_evidence_requires_exact_choice_and_emitted_field():
    from vks_api.prototype_evidence import control_facts

    module = {
        "template": """
        <el-dialog @close="hide"><el-form-item label="库位">
         <el-select v-model="draft.slot"></el-select>
        </el-form-item>
        <button @click="hide">返回</button><button @click="send">转交</button></el-dialog>""",
        "code": """methods: {
          hide() { this.$emit("update:visible", false); },
          send() { this.$emit("picked", this.draft.slot); this.hide(); }
        }""",
    }
    captions = labels(module["template"])
    facts = "".join(control_facts(module, captions))
    assert "下拉选择" in facts and "返回”通知上层关闭" in facts and "转交”将“库位”的选值" in facts
    assert "draft.slot" not in facts and "picked" not in facts
    module["code"] = module["code"].replace("draft.slot", "draft.other")
    assert "转交" not in "".join(control_facts(module, captions))


def test_deferred_lecture_only_once_and_never_for_already_saved_content():
    from vks_api.knowledge_prototype_review import deferred_explanations

    rows = [{"id": name} for name in ("new", "saved", "missing", "exhausted")]
    assert deferred_explanations(rows, {"saved": True}, ["saved", "missing", "exhausted", "exhausted"]) == [
        {"id": "missing"}
    ]


def test_conditional_controls_do_not_leak_expressions_or_infer_runtime_state():
    from vks_api.prototype_evidence import control_facts

    module = {"template": '<button :disabled="!record.available" @click="move">移库</button>'}
    facts = "".join(control_facts(module, ["移库"]))
    assert "动态禁用" in facts and "record" not in facts
    assert not control_facts(module, [])


def test_duplicate_labels_and_untrusted_package_paths_are_not_evidence():
    from vks_api.prototype_evidence import control_facts, inspect_safely

    module = {"template": '<button :disabled="blocked" @click="run">执行</button><button>执行</button>'}
    assert not control_facts(module, ["执行"])
    raw = pack("test.vue", {"test.vue": {"template": "<p>标题</p><p>内容</p>"}})
    assert not inspect_safely(raw + raw, ["/example.html"])
    assert not inspect_safely(raw, ["/example.html?input=data"])


def test_static_site_control_identity_and_relative_navigation():
    from vks_api.material_site import site_html
    from vks_api.prototype_evidence import inspect_targets, marker

    body = '<title>仓储工作区</title><a id="pick" href="../pick.html">领用记录</a>'
    page = {"route": "/area/home.html", "selector": "#pick", "label": "领用记录"}
    item = {"package_id": "test", "target": page}

    def site(html):
        return site_html("area/home.html", [("area/home.html", html.encode()), ("pick.html", b"<main/>")])

    raw = site(body)
    facts = inspect_targets(raw, [item])[marker(item)][2]
    assert "链接" in facts[0] and "pick.html" in facts[1]
    assert not inspect_targets(site(body + body), [item])
    assert not inspect_targets(raw + b"<script></script>", [item])
    assert not inspect_targets(site(body.replace('id="pick"', 'id="other" id="pick"')), [item])
    for change in ({"label": "库存"}, {"route": "/../area/home.html"}, {"frame_path": ["other"]},
                   {"state": "open"}, {"selector": ".pick"}):
        other = {**item, "target": {**page, **change}}
        assert marker(item) != marker(other)
        assert not inspect_targets(raw, [other])


def test_literal_action_help_is_bounded_to_page_and_ambiguous_definitions_are_ignored():
    from vks_api.material_site import site_html
    from vks_api.prototype_evidence import inspect_targets, marker

    html = '<button data-action="find" id="go">查询库存</button><script src="menu.js"></script>'
    code = '"find": {title: "查询", help: "先选仓库"}\n'
    item = {"package_id": "stock", "target": {"route": "/home.html", "selector": "#go", "label": "查询库存"}}
    for copies in (1, 2):
        raw = site_html("home.html", [("home.html", html.encode()), ("menu.js", (code * copies).encode())])
        facts = inspect_targets(raw, [item])[marker(item)][2]
        assert ("先选仓库" in "".join(facts)) == (copies == 1)


def test_changed_chapter_can_only_refresh_an_unchanged_navigation_pointer():
    from types import SimpleNamespace

    from vks_api.prototype_evidence import citation_survives

    old = SimpleNamespace(entity_id="one", name="调拨", content="## 调拨\n\n适用范围\n\n旧正文")
    new = SimpleNamespace(entity_id="one", name="调拨", content="## 调拨\n\n适用范围\n\n新正文")
    pointer = SimpleNamespace(content="操作、适用条件与原文见「调拨」。[1]")
    assert citation_survives(old, new, pointer)
    assert citation_survives(old, new, SimpleNamespace(content="流程及步骤详见「调拨」。[1]"))
    assert not citation_survives(old, new, SimpleNamespace(content="调拨无需确认，详见「调拨」。[1]"))
    new.content = new.content.replace("适用范围", "变更范围")
    assert not citation_survives(old, new, pointer)
    new.content = old.content
    new.entity_id = "other"
    assert not citation_survives(old, new, pointer)


def test_automatic_retry_does_not_opt_out_of_detail_loss_protection():
    from vks_api.association_text import reassociation_detail_loss
    from vks_api.knowledge_prototype_review import verification_instruction

    baseline = "".join(f"## 第{i}步\n" + "核对所选项目与金额。" * 20 + "\n" for i in range(6))
    for deferred in (True, False):
        instruction = verification_instruction(deferred)
        assert reassociation_detail_loss(baseline, "查看操作。", instruction)


def test_dynamic_host_separates_loader_and_scoped_sibling_templates():
    from vks_api.prototype_evidence import host_facts

    script = """var q=new URLSearchParams(location.search),route=q.get('route')||'dispatch';
    var prefix='stock/src/', allowed=d.components.filter(x=>bundle.modules[x]);
    var component=q.get('component'); OfflinePrototype.mount('stock',{entry:component})"""
    modules = {"stock/src/Pick.vue": {"template": "<h2>库位选择</h2>"}}
    pages = {
        "x/list/p.html": {"html": '{"entry":"stock/src/Pick.vue"}'},
        "x/list/b.html": {"html": '{"entry":"stock/src/Pick.vue","entry":"bad.vue"}'},
        "other/list/p.html": {"html": '{"entry":"stock/src/Pick.vue"}'},
    }
    result = "".join(host_facts(script, "/x/list.html", pages, modules))
    assert "dispatch" in result and "库位选择" in result and "独立" in result
    assert "other/list" not in result and "b.html" not in result
    assert not host_facts(script + script, "/x/list.html", pages, modules)


def test_section_recall_only_queries_disclosed_headings_and_avoids_duplicate_proofs():
    from vks_api.interactive_ai import section_recall

    class Index:
        def rank(self, query, *, label):
            return [
                {"name": name, "document_revision_id": k, "revision_id": k, "content": name}
                for k, name in enumerate(("仓库入口", "批次核对", "调拨条件", "无关信息"))
            ]

    direct = [{"revision_id": 0, "content": "模板包含“调拨条件”"}]
    recalled = section_recall(Index(), "仓库入口", None, direct)
    assert [r["revision_id"] for r in recalled] == [2]
    recalled = section_recall(Index(), "仓库入口", {"summary": "## 批次核对\n## 批次核对"}, direct)
    assert [r["revision_id"] for r in recalled] == [1, 2]


def test_repaired_binding_requires_visible_unchanged_sources_and_real_citations():
    from vks_api.interactive_ai import cited_sources, preserved_sources

    context = [{"revision_id": i, "changed": i == "changed"} for i in ("a", "a", "gone", "empty", "changed", "b")]
    rows = [{"revision_id": i, "content": " " if i == "empty" else "操作步骤"} for i in ("a", "b", "empty", "changed")]
    assert preserved_sources(context, rows) == ["a", "b"]
    assert cited_sources("正文[1]。示例 `[2]` 及 [2](url)", ["a", "b"]) == {"a"}
    assert cited_sources("原文[2]，核对[1]。", ["a", "b"]) == {"a", "b"}


def test_packed_control_requires_unique_literal_identity_and_keeps_page_evidence():
    from vks_api.prototype_evidence import chapter, inspect_targets, marker

    def bundle(html):
        pages = {"home.html": {"html": html}, "other.html": {"html": '<button id="pick">领用记录</button>'}}
        raw = gzip.compress(json.dumps({"pages": pages}).encode())
        return b'<script id="prototypePackPayload" type="application/octet-stream">' + base64.b64encode(raw) + b"</script>"

    def item(**changes):
        target = {"route": "/home.html", "selector": "#pick", "frame_path": ["actualPage"], "label": "领用记录"}
        return {"package_id": "sample", "target": {**target, **changes}}

    control, page = item(), item(selector="body")
    html = '<p>仓库管理</p><button id="pick">领用记录</button>'
    evidence = inspect_targets(bundle(html), [control, page])
    assert set(evidence) == {marker(control), marker(page)}
    proof = chapter(control, *evidence[marker(control)])
    assert "#pick" in proof and "按钮" in proof and "领用记录" in proof and "home.html" in proof
    assert "仓库管理" not in proof
    assert inspect_targets(bundle(html.replace('id=', 'data-key=')), [item(selector='[data-key="pick"]')])
    for bad in (html + html, html.replace("领用记录", "退回"), html.replace("button id", "button hidden id"),
                html.replace("button id", "button v-if='ready' id"), html.replace("id=", "title=")):
        assert not inspect_targets(bundle(bad), [control])
    for invalid in (item(state="dialog"), item(open_steps=["open"]), item(route="/missing.html"),
                    item(route="/../home.html"), item(frame_path=["unknown"]), item(label="其他")):
        assert not inspect_targets(bundle(html), [invalid])
    assert not inspect_targets(bundle(html) + bundle(html), [control])
    assert not inspect_targets(b'<script id="prototypePackPayload">H4sIAAAAAA==</script>', [control])


def test_control_lecture_needs_business_and_inspection_citations_in_prose():
    from vks_api.interactive_ai import ExplanationInput, control_proof_complete, generation_system

    form = ExplanationInput.model_construct()
    default_system = generation_system(form)
    assert not control_proof_complete(form, "常规讲解", [])
    assert control_proof_complete(form, "常规讲解 [1]", ["business"])
    form._control_proof = "observed"
    form._business_proofs = frozenset({"business", "other"})
    assert generation_system(form) != default_system
    assert "_control_proof" not in ExplanationInput.model_json_schema()["properties"]
    ids = ["observed", "business"]
    assert not control_proof_complete(form, "操作条件[2]", ids)
    assert not control_proof_complete(form, "控件[1]，未说明操作条件", ids)
    assert not control_proof_complete(form, "控件[1] 条件[2] 结果[3]", ids)
    assert not control_proof_complete(form, "控件[1] 条件[2]", ["observed", "other-control"])
    for tail in ("[2]", "来源：[2]", "## 参考 [2]", "- [2] 原文", "~~~\n代码[2]\n~~~"):
        assert not control_proof_complete(form, "控件[1]\n\n" + tail, ids)
    assert not control_proof_complete(form, "控件[2]\n\n条件[1]", ids)
    assert not control_proof_complete(form, "控件[1]\n\n条件[2]", ids[::-1])
    assert not control_proof_complete(form, "控件[1][2]\n\n条件", ids)
    assert control_proof_complete(form, "控件[1]\n\n条件[2]", ids)
    form._business_proofs = frozenset()
    assert control_proof_complete(form, "控件[1]", ids[:1])
    assert not control_proof_complete(form, "控件[1]\n\n条件[2]", ids)


def test_navigation_repair_only_accepts_unqualified_chapter_pointers():
    from types import SimpleNamespace

    from vks_api.navigation_repair import pointer

    point = SimpleNamespace(name="查看", content="「查看」的操作和适用范围见「历史」。[1]", metadata_json={})
    assert pointer(point) == "历史"
    point.name = "保存"
    assert pointer(point) is None
    point.content = "操作、适用条件与原文见「历史」。[1]"
    assert pointer(point) == "历史"
    point.metadata_json = {"exceptions": "离线时不可用"}
    assert pointer(point) is None
    point.metadata_json = {}
    point.content += "此操作不影响已有记录。"
    assert pointer(point) is None


def test_unchanged_section_replaces_only_original_proof(monkeypatch):
    from types import SimpleNamespace

    from vks_api import navigation_repair as repair

    base = {
        "project_id": "p", "entity_id": "e", "artifact_id": "file",
        "name": "标题", "content": "正文", "semantic_content_sha256": "same",
    }
    rows = {"old": SimpleNamespace(id="old", **base), "new": SimpleNamespace(id="new", **base),
            "proof": SimpleNamespace(id="proof", stable_key="prototype.old", project_id="p", artifact_id="file")}
    session = SimpleNamespace(get=lambda model, key: rows.get(key))
    analysis = SimpleNamespace(project_id="p")
    edge = SimpleNamespace(project_id="p", relation_type="supported_by_section", excluded=False,
                           validity_status="valid", evidence_ids=["proof", "other"])
    monkeypatch.setattr(repair, "_evidence", lambda *args: "next")
    for field, value in (("content", "其他"), ("entity_id", "foreign"), ("name", "新标题"), ("semantic_content_sha256", "changed")):
        setattr(rows["new"], field, value)
        assert not repair.unchanged_reference(session, analysis, edge, "old", "new")
        setattr(rows["new"], field, base[field])
    edge.validity_status = "stale"
    assert not repair.unchanged_reference(session, analysis, edge, "old", "new")
    edge.validity_status = "valid"
    assert repair.unchanged_reference(session, analysis, edge, "old", "new")
    assert edge.evidence_ids == ["next", "other"]
