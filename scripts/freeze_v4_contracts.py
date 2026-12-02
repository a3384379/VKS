"""Generate the VKS 4.0 online document-reference contracts."""

import json
import os
import tempfile

if __package__:
    from .freeze_v2_contracts import ROOT, document
else:
    from freeze_v2_contracts import ROOT, document


def mcp_document():
    from vks_api.document_reference_contracts import ReferenceCheck, ReferenceCheckPage, ReferencePage, ReferenceQuery
    from vks_api.prototype_contracts import PrototypeEnvelope

    def tool(name, description, model, result):
        inputs = model.model_json_schema()
        inputs["properties"]["project_id"] = {"type": "string", "format": "uuid"}
        inputs["required"] = [*inputs.get("required", []), "project_id"]
        return {
            "name": name,
            "description": description,
            "required_scopes": ["knowledge:read"],
            "inputSchema": inputs,
            "outputSchema": PrototypeEnvelope[result].model_json_schema(),
            "annotations": {"readOnlyHint": True, "openWorldHint": False},
        }

    return {
        "schema_version": "4.0-dev",
        "tools": [
            tool("get_document_references", "读取准确文档或章节的引用与被引用。", ReferenceQuery, ReferencePage),
            tool("check_document_references", "检查当前范围内引用的定位状态与原文内容变化。", ReferenceCheck, ReferenceCheckPage),
        ],
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="vks-v4-contract-") as directory:
        os.environ.update(VKS_DATA_DIR=directory, VKS_DATABASE_URL="sqlite:///:memory:", VKS_TASK_MODE="external")
        for name, value in (("openapi_4.0.json", document(4)), ("mcp_tools.v4.json", mcp_document())):
            (ROOT / "packages" / "contracts" / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
