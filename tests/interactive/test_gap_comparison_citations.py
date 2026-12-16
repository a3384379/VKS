"""Compare two excerpts of one source without losing a React row on re-render."""

import subprocess
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from tests.ui.test_frontend_browser import chromium_path


def test_compare_same_chapter_citations(tmp_path):
    root = Path(__file__).resolve().parents[2]
    host = """
import React from "react";
import { createRoot } from "react-dom/client";
import { GraphGapComparison } from "./apps/studio/src/GraphGapComparison";
const current = { analysis_set_id: "workspace", modules: [{ graph_key: "billing", module_label: "账单",
    gaps: [{key: "gap", status: "待验证", question: "如何处理？"}] }] };
createRoot(document.getElementById("app")).render(<GraphGapComparison project="p" current={current} />);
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
        if "/materials/versions?" in url:
            data = {"versions": [{"id": key, "name": key} for key in ("new", "legacy")]}
        elif "/gaps/overview?" in url:
            release = url.split("release_id=")[-1]
            refs = [
                {"key": "same", "claim": text, "document_label": "规则", "label": "原文"}
                for text in ("保存凭证", "核对流水")
            ]
            if release == "new":
                for index, ref in enumerate(refs):
                    ref["citation_id"] = str(index) * 64
            data = {
                "release_id": release,
                "modules": [
                    {
                        "graph_key": "billing",
                        "gaps": [
                            {"key": "gap", "status": "已核实", "verification_evidence": refs},
                        ],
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
                page.locator(".gap-compare summary").click()
                expect(page.locator("blockquote")).to_have_count(2)
                expect(page.locator("blockquote").first).to_contain_text("保存凭证")
                expect(page.locator("blockquote").last).to_contain_text("核对流水")
            assert not errors
        finally:
            browser.close()
