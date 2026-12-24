"""Compare two excerpts of one source without losing a React row on re-render."""

import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from tests.ui.test_frontend_browser import chromium_path


def test_compare_same_chapter_citations(tmp_path):
    root = Path(__file__).resolve().parents[2]
    host = """
import React from "react";
import { createRoot } from "react-dom/client";
import { GraphGapComparison } from "./apps/studio/src/GraphGapComparison";
createRoot(document.getElementById("app")).render(<GraphGapComparison project="p" analysis="workspace" />);
"""
    bundle = tmp_path / "comparison.js"
    subprocess.run(
        [
            str(root / "node_modules/.bin/esbuild"),
            "--bundle",
            "--loader=tsx",
            "--jsx=automatic",
            "--format=esm",
            "--log-level=error",
            "--outfile=" + str(bundle),
        ],
        input=host,
        cwd=root,
        check=True,
        text=True,
    )

    def serve(route):
        url = route.request.url
        if url.endswith("/"):
            return route.fulfill(
                content_type="text/html", body='<div id="app"></div><script type="module" src="/app.js"></script>'
            )
        if url.endswith("/app.js"):
            return route.fulfill(path=bundle)
        query = parse_qs(urlsplit(url).query)
        if "/materials/versions?" in url:
            assert query["analysis_set_id"] == ["workspace"]
            data = {"versions": [{"id": key, "name": key} for key in ("new", "legacy")]}
        elif "/gaps/comparison?" in url:
            assert query["analysis_set_id"] == ["workspace"]
            release, = query["release_id"]
            assert release in ("new", "legacy")
            refs = [
                {"key": "same", "claim": text, "document_label": "规则", "label": "原文"}
                for text in ("保存凭证", "核对流水")
            ]
            if release == "new":
                for index, ref in enumerate(refs):
                    ref["citation_id"] = str(index) * 64
            diagnostics = {}
            if release == "new":
                source = {"evidence_key": "same", "condition": "提交后", "actor": "系统", "operation": "重试"}
                diagnostics = {
                    "first_issue": "unknown_id",
                    "review_conflict": {
                        "cited": dict(source, text="提交后允许重试"),
                        "opposing": dict(source, text="提交后禁止重试"),
                    },
                    "review_history": [
                        {
                            "answerability": "unknown",
                            "change": "proof_changed",
                            "recorded_at": "2026-01-01T00:00:00Z",
                        }
                    ],
                }
            data = {
                "analysis_set_id": "workspace",
                "release_id": release,
                "matched": 1,
                "unmatched": 0,
                "changed": [
                    {
                        "graph_key": "billing",
                        "label": "账单",
                        "gap": {"key": "gap", "status": "待验证", "question": "如何处理？"},
                        "before": {"key": "gap", "status": "已核实", "verification_evidence": refs, **diagnostics},
                    }
                ],
            }
        else:
            return route.abort()
        return route.fulfill(json={"data": data, "meta": {}})

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium_path(p))
        try:
            page = browser.new_page()
            errors = []
            page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.route("**/*", serve)
            page.goto("http://127.0.0.1/")
            for release in ("new", "legacy"):
                page.get_by_label("对比保存版").select_option(release)
                expect(page.get_by_text("全部模块 · 已匹配 1 条 · 状态变化 1 条")).to_be_visible()
                page.locator(".gap-compare summary").first.click()
                if release == "new":
                    expect(page.get_by_text("首次引用校验未通过", exact=False)).to_be_visible()
                    page.get_by_text("对照冲突原文").click()
                    expect(page.get_by_text("提交后允许重试")).to_be_visible()
                    expect(page.get_by_text("提交后禁止重试")).to_be_visible()
                    page.get_by_text("过往核实记录", exact=False).click()
                    expect(page.get_by_text("原结论为尚无法判断", exact=False)).to_be_visible()
                else:
                    expect(page.get_by_text("对照冲突原文")).to_have_count(0)
                expect(page.locator("blockquote").filter(has_text="保存凭证")).to_have_count(1)
                expect(page.locator("blockquote").filter(has_text="核对流水")).to_have_count(1)
            assert not errors
        finally:
            browser.close()
