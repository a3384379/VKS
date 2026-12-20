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
