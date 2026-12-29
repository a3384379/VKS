import hashlib
import json
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator
from openapi_spec_validator import validate

from scripts.build_contracts import build

ROOT = Path(__file__).resolve().parents[2]


def test_original_design_integrity():
    design = ROOT / "docs/design"
    manifest = json.loads((design / "package_manifest.json").read_text())
    assert len(manifest["files"]) == manifest["file_count"] == 44
    for item in manifest["files"]:
        content = (design / item["path"]).read_bytes()
        assert len(content) == item["size_bytes"], item["path"]
        assert hashlib.sha256(content).hexdigest() == item["sha256"], item["path"]


def test_standard_schema_and_openapi_validation():
    root = ROOT / "packages/contracts"
    for path in root.glob("*.schema.json"):
        Draft202012Validator.check_schema(json.loads(path.read_text()))
    validate(yaml.safe_load((root / "openapi_1.0.yaml").read_text()), base_uri=(root / "openapi_1.0.yaml").as_uri())


def test_offline_reference_schema_example():
    root = ROOT / "packages/contracts"
    schema = json.loads((root / "document_references.schema.json").read_text(encoding="utf-8"))
    example = json.loads((root / "document_references.example.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    validator.validate(example)
    assert not validator.is_valid({**example, "index_state": "partial"})
    assert not validator.is_valid({**example, "generated_at": "invalid"})


def test_reference_ids_match_across_portable_and_offline_schemas():
    from packages.analyzers.document_references import valid_reference_id

    root = ROOT / "packages/contracts"
    portable = json.loads((root / "document_reference_manifest.schema.json").read_text(encoding="utf-8"))
    offline = json.loads((root / "document_references.schema.json").read_text(encoding="utf-8"))
    validators = (Draft202012Validator(portable["$defs"]["referenceId"]), Draft202012Validator(offline["$defs"]["id"]))
    for value in ("ref-中文", "ref-1\n", "ref/1", "", "a" * 97, "A.b_:-0", "a" * 96):
        assert all(validator.is_valid(value) is valid_reference_id(value) for validator in validators)


def test_mcp_contracts_are_self_contained_and_do_not_approve():
    # Test what the Site gateway and connector actually load. Regeneration
    # during pytest used to conceal a stale checked-in catalog.
    catalog = json.loads((ROOT / "packages/contracts/mcp_tools.resolved.json").read_text())
    assert catalog == build(write=False), "Run python scripts/build_contracts.py and commit the resolved catalog"
    original = json.loads((ROOT / "packages/contracts/mcp_tools.json").read_text())
    assert len(original["tools"]) == 18
    assert {t["name"] for t in original["tools"]} <= {t["name"] for t in catalog["tools"]}
    tools = {t["name"]: t for t in catalog["tools"]}
    assert len(catalog["tools"]) == len(tools) == 69
    assert {
        "open_workspace", "list_workspace_documents", "save_workspace_snapshot",
        "list_business_graphs", "inspect_business_graph", "get_business_graph_improvement_plan", "get_business_graph_authoring", "save_business_graph",
        "get_business_graph_gap", "submit_business_graph_gap_evidence", "reassess_business_graph_gaps", "import_business_graph_supplements", "get_document_references", "check_document_references",
    } <= tools.keys()
    for tool in catalog["tools"]:
        Draft202012Validator.check_schema(tool["inputSchema"])
        Draft202012Validator.check_schema(tool["outputSchema"])
        assert '"$ref"' not in json.dumps(tool["outputSchema"])
        assert tool["name"] not in {"approve", "publish", "review_relation"}
    assert catalog["authorization"]["annotations_are_security_boundary"] is False
    search = next(tool["inputSchema"] for tool in catalog["tools"] if tool["name"] == "search_knowledge")
    kinds = search["properties"]["kinds"]["items"]["enum"]
    assert len(kinds) == len(set(kinds)) and "business_point" in kinds
    validate_search = Draft202012Validator(search).is_valid
    baseline = {
        "project_id": "10000000-0000-4000-8000-000000000001",
        "release_id": "20000000-0000-4000-8000-000000000002",
    }
    graph_overview = Draft202012Validator(tools["list_business_graphs"]["inputSchema"]).is_valid
    current = {"project_id": baseline["project_id"], "analysis_set_id": baseline["release_id"]}
    assert graph_overview(baseline) and graph_overview(current)
    for scope in (baseline, current):
        assert graph_overview({**scope, "view": "review"})
        assert graph_overview({**scope, "view": "full"})
        assert not graph_overview({**scope, "view": "unknown"})
    assert not graph_overview({"project_id": baseline["project_id"]})
    assert not graph_overview({**baseline, **current})
    assert graph_overview({**current, "if_graph_digest": "a" * 64})
    assert graph_overview({**current, "view": "review", "if_graph_digest": "a" * 64})
    assert not graph_overview({**baseline, "if_graph_digest": "a" * 64})
    for invalid in (None, 0, "", "a" * 63, "A" * 64, "0" * 64 + "\n"):
        assert not graph_overview({**current, "if_graph_digest": invalid})
    target = {"graph_key": "example", "gap_id": "b" * 64}
    batch = {"selection_version": 1, "gaps": [target], "authoring_graph_key": "example"}
    assert graph_overview({**current, "review_batch": batch, "if_graph_digest": "a" * 64, "view": "review"})
    assert graph_overview({**current, "review_batch": batch, "structured_only": True})
    assert not graph_overview({**current, "structured_only": True})
    assert not graph_overview({**current, "review_batch": batch, "structured_only": 1})
    assert not graph_overview({**baseline, "review_batch": batch, "structured_only": True})
    assert not graph_overview({**baseline, "review_batch": batch})
    for invalid in (None, {}, {**batch, "selection_version": True}, {**batch, "release_id": baseline["release_id"]},
                    {**batch, "gaps": []}, {**batch, "gaps": [target, target]},
                    {**batch, "gaps": [{**target, "gap_id": f"{i:064x}"} for i in range(9)]}):
        assert not graph_overview({**current, "review_batch": invalid})
    inline = Draft202012Validator(tools["import_business_graph_supplements"]["inputSchema"]).is_valid
    batch = {
        **current, "idempotency_key": "synthetic-batch", "expected_selection_version": 1,
        "documents": [{"filename": "example.md", "markdown": "# Example\n\nSynthetic material."}],
    }
    assert inline(batch)
    assert not inline({**batch, "documents": []})
    assert not inline({**batch, "documents": [{"filename": "example.md"}]})
    assert not inline({**batch, "documents": [{"filename": "example.md", "markdown": "# Example", "path": "/tmp/example.md"}]})
    assert tools["import_business_graph_supplements"]["annotations"] == {
        "readOnlyHint": False, "openWorldHint": False, "idempotentHint": True,
    }
    assert validate_search({**baseline, "query": "字" * 1500, "limit": 50})
    for mode in ("keyword", "hybrid", "auto"):
        assert validate_search({**baseline, "query": "字" * 1000, "limit": 20, "retrieval_mode": mode})
        assert not validate_search({**baseline, "query": "字" * 1001, "retrieval_mode": mode})
        assert not validate_search({**baseline, "query": "字", "limit": 21, "retrieval_mode": mode})


def test_v2_openapi_snapshot_and_journey_contract_match_runtime():
    from packages.journey_dsl import Journey
    from scripts.freeze_v2_contracts import document
    root = ROOT / 'packages/contracts'
    frozen = json.loads((root / 'openapi_2.0.json').read_text())
    assert frozen == document()
    validate(frozen)
    assert json.loads((root / 'journey.schema.json').read_text()) == Journey.model_json_schema()
    assert all(path.startswith('/api/v2/') for path in frozen['paths'])
    from vks_api.task_planning import PLAN_SCHEMA
    assert json.loads((root / 'knowledge_plan.schema.json').read_text()) == PLAN_SCHEMA



def test_v3_http_and_mcp_contracts_match_runtime():
    from scripts.freeze_v3_contracts import document, mcp_document

    root = ROOT / "packages/contracts"
    frozen = json.loads((root / "openapi_3.0.json").read_text())
    assert frozen == document(3)
    validate(frozen)
    assert json.loads((root / "mcp_tools.v3.json").read_text()) == mcp_document()


def test_v4_http_and_mcp_contracts_match_runtime():
    from scripts.freeze_v4_contracts import document, mcp_document

    root = ROOT / "packages/contracts"
    frozen = json.loads((root / "openapi_4.0.json").read_text())
    assert frozen == document(4)
    validate(frozen)
    assert json.loads((root / "mcp_tools.v4.json").read_text()) == mcp_document()


def test_v5_http_and_mcp_contracts_match_runtime():
    from scripts.freeze_v5_contracts import document, mcp_document

    root = ROOT / "packages/contracts"
    frozen = json.loads((root / "openapi_5.0.json").read_text())
    assert frozen == document(5)
    validate(frozen)
    assert json.loads((root / "mcp_tools.v5.json").read_text()) == mcp_document()
