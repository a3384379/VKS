"""Exercise the bundled MCP App in a sandbox with a host message channel."""

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright
from vks_api.mcp_gateway import APIBridge, GatewayError
from vks_connect.library import read_library
from vks_connect.library_mcp import CONNECTOR_VERSION
from vks_connect.sidebar import open_studio, sidebar_page

from tests.mcp import test_library_graph_reading
from tests.ui.test_frontend_browser import chromium_path

graph_payload = test_library_graph_reading.graph_payload


def mount_panel(page):
    # Give sandboxed srcdoc frames a real parent origin, including in offline tests.
    url = "http://127.0.0.1:49152/"
    page.route(url, lambda route: route.fulfill(
        content_type="text/html",
        body='<iframe title="VKS" sandbox="allow-scripts" style="width:100%;height:95vh"></iframe>',
    ))
    page.goto(url)


STUDIO = "http://127.0.0.1:5193"
PROJECT = "10000000-0000-0000-0000-000000000001"
RELEASE = "10000000-0000-0000-0000-000000000002"
DOCUMENT = "10000000-0000-0000-0000-000000000003"
REVISION = "10000000-0000-0000-0000-000000000004"
SECTION = "10000000-0000-0000-0000-000000000005"
FRAGMENT = f"project={PROJECT}&release={RELEASE}&view=documents&doc={REVISION}&section={SECTION}&reader=standard"
LINK = STUDIO + "/#" + FRAGMENT
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/Ep8AAAAASUVORK5CYII="
LOCATOR = {
    "project_id": PROJECT,
    "release_id": RELEASE,
    "document_id": DOCUMENT,
    "document_revision_id": REVISION,
    "section_revision_id": SECTION,
    "content_sha256": "a" * 64,
}
MARKDOWN = """## 收费标准公式

**先核对收费标准**

核对[计费说明](https://example.com/)中的 `计费基数`。

- 核对计费期间

> 确认后再提交。

| 要素 | 说明 |
| --- | --- |
| 基数 | 以收费设置为准 |
| 单价 | 以收费标准为准 |

```javascript
// 示例计费
const total = 50;
```

```mermaid
%%{init: {"flowchart": {"useMaxWidth": false}}}%%
flowchart LR
  A[选择账单] --> B[确认收费]
```

![原文图片](attachments/费用.png)
![外部图片](https://untrusted.example/track.png)

<script>document.body.dataset.executed = "yes"</script>
"""


@pytest.mark.parametrize("host_support", [True, False])
def test_codex_sidebar_retrieves_locally_without_opening_a_conversation(host_support):
    library_ref = "f" * 64
    file_url = "file:///tmp/library.html"
    with (
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 440, "height": 1000})
        mount_panel(page)
        page.evaluate(
            """({html, library_ref, file_url, hostSupport}) => {
              const view = document.querySelector("iframe");
              const send = (payload) => view.contentWindow.postMessage({jsonrpc: "2.0", ...payload}, "*");
              const tool = (id, data, metadata = {}) => send({id, result:{structuredContent:{data, ...metadata}}});
              const row = {title:"引用方章节", document_title:"收费手册", section_id:"source",
                file_url:file_url + "#section=source", excerpt:"原文引用句", retrieval_origin:"reference",
                traversal:{depth:1, steps:[{direction:"incoming"}]}};
              const target_scope = {scope_fingerprint:"historical-scope"};
              const pinned = {title:"历史章节", document_title:"历史手册", section_id:"history",
                document_revision_id:"stored", target_scope, file_url:file_url + "#doc=host&embed=pin",
                excerpt:"历史片段", retrieval_origin:"reference",
                traversal:{depth:1, steps:[{direction:"outgoing", edge_kind:"embed",
                  reference_id:"pin", source_document_revision_id:"host"}]}};
              const library = {library_ref, file_url, file_name:"成品库.html", project_name:"收费", version:"v24",
                can_analyze:true, host_capabilities:{external_analysis:true},
                capabilities:{saved_views:"ready", document_references:true,
                  reference_directions:["outgoing","incoming","both"], reference_depth_max:3}};
              window.messages = [];
              window.addEventListener("message", ({source, data}) => {
                if (source !== view.contentWindow) return;
                window.messages.push(data);
                const {id, method, params} = data;
                if (method === "ui/initialize") {
                  send({id, result:{hostCapabilities:{experimental:hostSupport ? {"openai/message":{}} : {}}}});
                } else if (method === "ui/notifications/initialized") {
                  send({method:"ui/notifications/tool-result", params:{_meta:{"vks/library":{library}}}});
                } else if (method === "ui/message") {
                  send({id, error:{code:-32603, message:"Projectless thread directory must be a real directory"}});
                } else if (method === "tools/call") {
                  switch (params.name) {
                    case "vkl_get_library_context":
                      tool(id, library);
                      break;
                    case "vkl_list_library_views":
                      tool(id, {items:[{name:"收费规则", view_id:"billing", row_version:3, compatible:true}], next_offset:null});
                      break;
                    case "vkl_search_library":
                      tool(id, [row, pinned], {retrieval:{used:"keyword", requested_direction:"both"}});
                      break;
                    case "vkl_read_library_section":
                      tool(id, {section_id:params.arguments.section_id, offset:0, next_offset:null, content:row.excerpt});
                      break;
                    case "vkl_read_library_references":
                      tool(id, {items:[{source:{section_title:"另一处引用", document_title:"独立手册",
                        section_revision_id:"citation", file_url:file_url + "#section=citation"},
                        resolution_status:"resolved"}], next_cursor:null});
                      break;
                    case "vkl_read_library_embeds":
                      tool(id, {items:[{reference_id:"pin",
                        target:{document_revision_id:"stored", source_scope:target_scope}, markdown:"**历史原文**"}]});
                      break;
                    case "vkl_library_chatgpt_plan":
                      tool(id, {connected:true, can_ask:true, account:"测试", models:[{id:"mock", name:"测试模型"}]});
                      break;
                    case "vkl_analyze_library":
                      tool(id, {answer:"需要复核 [1]。", sources:[{...row, number:1}]});
                      break;
                    case "vkl_choose_library":
                      tool(id, {...library, library_ref:"e".repeat(64), can_analyze:false, capabilities:{}});
                  }
                }
              });
              view.srcdoc = html;
            }""",
            {"html": sidebar_page(), "library_ref": library_ref, "file_url": file_url, "hostSupport": host_support},
        )
        app = page.frame_locator('iframe[title="VKS"]')
        app.get_by_label("冻结视图").select_option(label="收费规则")
        app.get_by_label("仅沿视图内的引用").check()
        app.get_by_label("引用深度").select_option("2")
        app.get_by_label("引用方向").select_option("both")
        query = app.get_by_label("检索成品库")
        query.fill("哪些条款依赖这个规则？")
        query.press("Enter")
        expect(app.get_by_text("反向引用 · 1 跳")).to_be_visible()
        app.get_by_role("button", name="引用方章节").click()
        chapter = app.get_by_role("dialog", name="引用方章节")
        expect(chapter.get_by_text("原文引用句")).to_be_visible()
        link = chapter.get_by_role("link", name="在成品库打开原文章节")
        expect(link).to_have_attribute("href", file_url + "#section=source")
        chapter.get_by_role("button", name="被引用").press("Enter")
        chapter.get_by_role("button", name="另一处引用").press("Enter")
        citation = app.get_by_role("dialog", name="另一处引用")
        expect(citation.get_by_role("heading", name="另一处引用")).to_be_focused()
        citation.get_by_role("button", name="返回上一处").press("Enter")
        expect(chapter.get_by_role("heading", name="引用方章节")).to_be_focused()
        chapter.get_by_role("button", name="关闭").click()
        app.get_by_role("button", name="历史章节").click()
        history = app.get_by_role("dialog", name="历史章节")
        expect(history.locator("strong")).to_have_text("历史原文")
        expect(history.get_by_role("link", name="在成品库打开固定来源")).to_have_attribute(
            "href", file_url + "#doc=host&embed=pin",
        )
        history.get_by_role("button", name="关闭").click()
        assert page.evaluate(
            "window.messages.find(m => m.params?.name === 'vkl_read_library_embeds').params.arguments",
        ) == {"library_ref": library_ref, "document_revision_id": "host", "reference_id": "pin"}
        options = {
            "library_ref": library_ref, "view_id": "billing", "view_row_version": 3,
            "dependency_scope": "within_view", "reference_depth": 2, "reference_direction": "both",
        }
        search_args = page.evaluate("window.messages.find(m => m.params?.name === 'vkl_search_library').params.arguments")
        assert {key: search_args[key] for key in options} == options
        expect(app.get_by_role("button", name="交给 Codex 分析")).to_be_hidden()
        expect(app.get_by_role("button", name="复制提问")).to_be_hidden()
        app.get_by_text("在面板内分析 · ChatGPT 订阅", exact=True).click()
        app.get_by_label("订阅模型").select_option("mock")
        analyze = app.get_by_role("button", name="在面板内分析", exact=True)
        analyze.click()
        expect(app.locator("#status")).to_contain_text("资料发送许可")
        assert not page.evaluate("window.messages.some(m => m.params?.name === 'vkl_analyze_library')")
        app.get_by_label("允许发送问题和必要的原文章节片段给 OpenAI").check()
        analyze.click()
        expect(app.locator("#status")).to_have_text("分析完成 · 使用 ChatGPT 额度")
        assert page.evaluate(
            "window.messages.find(m => m.params?.name === 'vkl_analyze_library').params.arguments",
        ) == {**options, "question": "哪些条款依赖这个规则？", "model": "mock", "allow_external": True}
        app.get_by_role("button", name="更换成品库").click()
        expect(app.get_by_label("引用方向")).to_be_hidden()
        expect(app.get_by_label("冻结视图")).to_be_hidden()
        expect(app.get_by_text("此成品库没有可用的引用索引，可直接检索原文。")).to_be_visible()
        app.get_by_role("button", name="本地检索").click()
        expect(app.locator("#status")).to_contain_text("找到")
        assert page.evaluate(
            "window.messages.filter(m => m.params?.name === 'vkl_search_library').at(-1).params.arguments",
        ) == {"library_ref": "e" * 64, "query": "哪些条款依赖这个规则？", "limit": 8, "retrieval_mode": "auto"}
        expect(app.locator("#plan-analyze")).to_be_disabled()
        assert not page.evaluate("window.messages.some(m => m.method === 'ui/message')")


@pytest.mark.parametrize("chapter_size", [64000, 64001])
def test_codex_preview_renders_saved_definitions_and_reads_beyond_the_window(tmp_path, graph_payload, chapter_size):
    fixed, _ = read_library(test_library_graph_reading.write_payload(tmp_path / "library.html", graph_payload))
    current_graph = next(iter(fixed.graphs.graphs))
    current_evidence = fixed.graphs.read_graph(current_graph, "evidence", "normal", evidence_key="policy")
    with (
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 440, "height": 900}, offline=True)
        mount_panel(page)
        page.evaluate(
            """({html, currentEvidence, chapterSize}) => {
              const frame = document.querySelector("iframe");
              const send = (payload) => frame.contentWindow.postMessage({jsonrpc:"2.0", ...payload}, "*");
              const library_ref = "f".repeat(64), file_url = "file:///tmp/export.html";
              const library = {library_ref, file_url, file_name:"导出.html", project_name:"收费", version:"v24",
                section_count:2, capabilities:{business_graphs:"ready"}, host_capabilities:{external_analysis:false}};
              const origin = {release_no:"v12"};
              const evidenceStart = "应遵守限额[^limit]，详见[办理规则][rules]。\\n\\n";
              const evidence = Array.from(evidenceStart + "资".repeat(32000 - Array.from(evidenceStart).length)
                + "\\n\\n**后段证据**");
              const doc = Array.from("🧾".repeat(32000) + "\\n\\n**后段全文**");
              const chapter = Array.from("🧾".repeat(64000) + (chapterSize > 64000 ? "末" : ""));
              const visiblePage = (value, offset) => ({
                offset, total_chars:value.length, content:value.slice(offset, offset + 4000).join(""),
              });
              window.requested = [];
              window.addEventListener("message", ({source, data}) => {
                if (source !== frame.contentWindow) return;
                const {id, method, params} = data;
                if (method === "ui/initialize") send({id, result:{hostCapabilities:{}}});
                if (method === "ui/notifications/initialized") {
                  send({method:"ui/notifications/tool-result", params:{_meta:{"vks/library":{library}}}});
                }
                if (method !== "tools/call") return;
                const args = params.arguments;
                window.requested.push(params);
                let result;
                switch (params.name) {
                  case "vkl_list_library_graphs":
                    result = {items:[{title:"办理流程",graph_ref:"graph",source_scope:origin}]};
                    break;
                  case "vkl_read_library_graph":
                    if (args.operation === "overview") {
                      result = {title:"办理流程",source_scope:origin,origin_exact:true,
                        default_scenario_key:"path",scenarios:[{label:"办理",key:"path"}]};
                    } else if (args.operation === "scene") {
                      result = args.part === "evidence"
                        ? {items:[{label:"当前证据",key:"current"},{label:"历史证据",key:"limit"},
                            {label:"无定位证据",key:"unlinked"}]}
                        : {scene:{applicability:"适用业务",start_step:"start"}};
                    } else if (args.evidence_key === "current") {
                      result = currentEvidence;
                    } else {
                      const offset = args.cursor ? Number(args.cursor) : 0;
                      const linked = args.evidence_key === "limit";
                      result = {...visiblePage(evidence, offset), source_scope:origin, source_relation:"historical",
                        reference_source:"[^limit]: 单次上限 5000 元。\\n\\n[rules]: https://example.com/rule",
                        reference_source_truncated:true, has_images:true,
                        file_url:linked ? file_url + "#graphEvidence=evidence" : null,
                        next_cursor:offset + 4000 < evidence.length ? String(offset + 4000) : null};
                    }
                    break;
                  case "vkl_trace_library_flow":
                    result = {nodes:[],edges:[],impacts:[]};
                    break;
                  case "vkl_search_library":
                    result = [{title:"计费章节",document_title:"收费文档",section_id:"rules",
                      document_revision_id:"doc",file_url:file_url + "#section=rules"}];
                    break;
                  case "vkl_read_library_section":
                    result = {section_id:"rules",offset:args.offset,
                      next_offset:args.offset + 8000 < chapter.length ? args.offset + 8000 : null,
                      content:chapter.slice(args.offset, args.offset + 8000).join("")};
                    break;
                  case "vkl_read_library_document":
                    result = args.operation === "toc"
                      ? {title:"收费文档",items:[],has_full_markdown:true,next_offset:null}
                      : {...visiblePage(doc, args.offset),title:"收费文档",file_url:file_url + "#doc=doc",
                        next_offset:args.offset + 4000 < doc.length ? args.offset + 4000 : null};
                    break;
                }
                send({id,result:{structuredContent:{data:result}}});
              });
              frame.srcdoc = html;
            }""",
            {"html": sidebar_page(), "currentEvidence": current_evidence, "chapterSize": chapter_size},
        )
        app = page.frame_locator('iframe[title="VKS"]')
        app.get_by_text("业务流程", exact=True).click()
        app.get_by_role("button", name="办理流程", exact=True).click()
        app.get_by_text("场景证据", exact=True).click()
        app.get_by_text("当前证据", exact=True).click()
        current = app.locator("details").filter(has=app.get_by_text("当前证据", exact=True)).last
        expect(current.get_by_text("单次金额上限 5000 元。")).to_be_visible()
        rule = current.locator("a").filter(has_text="办理规则")
        expect(rule).to_have_text("办理规则")
        assert rule.get_attribute("href") is None
        assert current.evaluate("""(_, data) => {
          const targets = [];
          VksReaderMarkdown.render(data.content, {
            referenceSource: data.reference_source,
            link: (href) => { targets.push(href); },
          });
          return targets;
        }""", current_evidence) == ["https://example.com/rules"]

        app.get_by_text("历史证据", exact=True).click()
        evidence = app.locator("details").filter(has=app.get_by_text("历史证据", exact=True))
        evidence = evidence.last
        expect(evidence.get_by_text("单次上限 5000 元。")).to_be_visible()
        expect(evidence.locator("a").filter(has_text="办理规则")).to_have_text("办理规则")
        expect(evidence.get_by_text("脚注和链接定义因长度限制仅显示部分。", exact=False)).to_be_visible()
        expect(evidence.get_by_text("原文含图片，预览省略图片。", exact=False)).to_be_visible()
        expect(evidence.get_by_role("link", name="在成品库打开原文")).to_have_attribute(
            "href", "file:///tmp/export.html#graphEvidence=evidence",
        )
        for _ in range(8):
            evidence.get_by_role("button", name="继续读取").click()
        expect(evidence.get_by_text("后段证据", exact=True)).to_be_visible()
        expect(evidence.get_by_text("显示第 32001–", exact=False)).to_be_visible()
        expect(evidence.get_by_text("应遵守限额", exact=False)).to_have_count(0)
        app.get_by_text("无定位证据", exact=True).press("Enter")
        expect(app.get_by_text("此证据缺少可定位的原文入口。", exact=False)).to_be_visible()

        app.get_by_label("检索成品库").fill("计费")
        app.get_by_role("button", name="本地检索").click()
        app.get_by_role("button", name="计费章节").click()
        dialog = app.get_by_role("dialog")
        calls = ("window.requested.filter(p => p.name === 'vkl_read_library_section')"
                 ".map(p => p.arguments.offset)")
        expect(dialog.get_by_text("显示第 1–8000 字。", exact=True)).to_be_visible()
        assert page.evaluate(calls) == [0]
        more = dialog.get_by_role("button", name="继续阅读")
        for offset in range(8000, chapter_size, 8000):
            more.click()
            start = offset // 32000 * 32000 + 1
            end = min(chapter_size, offset + 8000)
            expect(dialog.get_by_text(f"显示第 {start}–{end} 字。", exact=True)).to_be_visible()
        expect(more).to_have_count(0)
        assert page.evaluate(calls) == list(range(0, chapter_size, 8000))
        if chapter_size > 64000:
            expect(dialog.get_by_text("末", exact=True)).to_be_visible()
        assert "�" not in dialog.inner_text()
        dialog.get_by_role("button", name="文档目录").click()
        dialog.get_by_role("button", name="读取已导出的全文").click()
        for _ in range(8):
            dialog.get_by_role("button", name="继续阅读").click()
        expect(dialog.get_by_text("后段全文", exact=True)).to_be_visible()
        expect(dialog.get_by_text("显示第 32001–", exact=False)).to_be_visible()
        expect(dialog.get_by_role("link", name="在成品库打开全文")).to_have_attribute("href", "file:///tmp/export.html#doc=doc")
        assert page.evaluate("window.requested.filter(p => p.name === 'vkl_read_library_image').length") == 0
        assert page.evaluate(
            "window.requested.filter(p => p.name === 'vkl_read_library_document' && p.arguments.operation === 'read')"
            ".map(p => p.arguments.offset)",
        ) == list(range(0, 32001, 4000))


def assert_readable_text(locator):
    contrast = locator.evaluate("""element => {
      const rgb = color => color.match(/[\\d.]+/g).map(Number);
      const luminance = color => rgb(color).slice(0, 3).reduce((sum, channel, i) => {
        const s = channel / 255;
        const linear = s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
        return sum + linear * [0.2126, 0.7152, 0.0722][i];
      }, 0);
      let surface = element;
      while (getComputedStyle(surface).backgroundColor === "rgba(0, 0, 0, 0)") {
        surface = surface.parentElement;
      }
      const text = luminance(getComputedStyle(element).color);
      const background = luminance(getComputedStyle(surface).backgroundColor);
      return (Math.max(text, background) + 0.05) / (Math.min(text, background) + 0.05);
    }""")
    assert contrast >= 4.5, f"{locator}: contrast {contrast:.2f}:1"


def test_sidebar_renders_pinned_chapters_and_opens_studio():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright))
        try:
            page = browser.new_page(viewport={"width": 440, "height": 1000}, color_scheme="dark")
            page.route(
                "http://127.0.0.1:49152/",
                lambda route: route.fulfill(
                    content_type="text/html",
                    body='<iframe title="VKS" sandbox="allow-scripts" style="width:100%;height:100vh"></iframe>',
                ),
            )
            page.goto("http://127.0.0.1:49152/")
            page.evaluate(
                """({html, studio, link, locator, markdown, png}) => {
                  const view = document.querySelector("iframe");
                  window.messages = [];
                  const send = (payload) => view.contentWindow.postMessage({jsonrpc:"2.0",...payload}, "*");
                  window.changeHostTheme = theme => send({method:"ui/notifications/host-context-changed",params:{theme}});
                  window.addEventListener("message", ({source, data}) => {
                    if (source !== view.contentWindow) return;
                    const {id, method, params} = data;
                    window.messages.push({method, params});
                    if (method === "ui/initialize") {
                      send({id, result:{protocolVersion:params.protocolVersion,hostContext:{theme:"dark"}}});
                    } else if (method === "ui/notifications/initialized") {
                      send({method:"ui/notifications/tool-result",params:{_meta:{"vks/workspace":{
                        studioBaseUrl:studio,defaultProjectId:locator.project_id,
                        projects:[{id:locator.project_id,name:"收费"}]
                      }}}});
                    } else if (method === "tools/call") {
                      let result;
                      switch (params.name) {
                        case "get_project_version_context":
                          result = {project_id:locator.project_id,release_id:locator.release_id,
                            name:"v23",storage_format:"legacy_manifest"};
                          break;
                        case "get_project_context":
                          result = {scope:{project_id:locator.project_id,release_id:locator.release_id,
                            release_label:"v23"}};
                          break;
                        case "search_knowledge":
                          result = [
                            {entity:{name:"收费标准公式"},excerpt:"-> 被截断的图表片段",locator,studio_url:link},
                            {entity:{name:"外部引用"},studio_url:"https://untrusted.example/"},
                          ];
                          break;
                        case "get_workspace_document": {
                          const offset = params.arguments.offset;
                          const next = offset === 0 ? 60 : null;
                          result = {offset,next_offset:next,document_id:locator.document_id,
                            entity_revision_id:locator.document_revision_id,sections:[{locator,
                              section_revision_id:locator.section_revision_id,
                              content:markdown.slice(offset,next || undefined)}]};
                          break;
                        }
                        case "read_vks_document_image":
                          send({id,result:{content:[{type:"image",mimeType:"image/png",data:png}]}});
                          return;
                        case "open_vks_studio":
                          if (!params.arguments.fragment) {
                            send({id,result:{isError:true}});
                            return;
                          }
                          result = {requested:true};
                          break;
                      }
                      send({id,result:{structuredContent:{data:result}}});
                    }
                  });
                  view.srcdoc = html;
                }""",
                {
                    "html": sidebar_page(),
                    "studio": STUDIO,
                    "link": LINK,
                    "locator": LOCATOR,
                    "markdown": MARKDOWN,
                    "png": PNG,
                },
            )
            app = page.frame_locator('iframe[title="VKS"]')
            expect(app.get_by_text("保存版本 v23", exact=True)).to_be_visible()
            expect(app.locator("html")).to_have_attribute("data-theme", "dark")
            app.get_by_label("搜索保存版本").fill("收费标准公式")
            app.get_by_role("button", name="搜索").click()
            expect(app.locator("#status")).to_have_text("找到 2 个章节")
            expect(app.locator("#results .rich-markdown")).to_have_count(0)
            assert page.evaluate("!window.messages.some(m => m.params?.name === 'get_workspace_document')")
            title = app.get_by_role("button", name="收费标准公式", exact=True)
            title.click()
            preview = app.get_by_role("dialog", name="收费标准公式")
            expect(preview.locator("strong")).to_have_text("先核对收费标准")
            expect(preview.locator("ul li")).to_have_text("核对计费期间")
            expect(preview.get_by_role("cell", name="单价")).to_be_visible()
            image = app.get_by_role("img", name="原文图片")
            image.scroll_into_view_if_needed()
            expect(image).to_have_js_property("naturalWidth", 1)
            diagram = app.get_by_role("img", name="Mermaid 图表")
            expect(diagram).to_be_attached(timeout=20_000)
            diagram.scroll_into_view_if_needed()
            assert diagram.evaluate("image => image.naturalWidth > 0")
            markdown = preview.locator(".rich-markdown")
            for theme in ("dark", "light", "dark"):
                page.evaluate("theme => window.changeHostTheme(theme)", theme)
                expect(app.locator("html")).to_have_css("color-scheme", theme)
                for selector in (
                    "p:has(> a)", "strong", "li", "blockquote p", "th", "tbody tr:first-child td",
                    "tbody tr:nth-child(2) td", "p code", "pre code", ".md-code-language", ".hljs-comment",
                    ".hljs-keyword", ".hljs-number", "a", ".md-image-note", ".md-diagram-head button",
                    ".md-diagram summary",
                ):
                    assert_readable_text(markdown.locator(selector).first)
            diagram.click()
            viewer = app.locator(".md-image-dialog")
            expect(viewer).to_be_visible()
            assert_readable_text(viewer.locator(".md-image-title"))
            assert_readable_text(viewer.locator(".md-image-help"))
            viewer.get_by_role("button", name="关闭").click()
            expect(viewer).to_have_count(0)
            expect(app.get_by_text("-> 被截断的图表片段", exact=True)).to_have_count(0)
            expect(app.locator("body")).not_to_have_attribute("data-executed", "yes")
            expect(app.get_by_role("img", name="外部图片")).to_have_count(0)
            page.keyboard.press("Escape")
            expect(preview).to_be_hidden()
            expect(title).to_be_focused()
            app.get_by_role("link", name="打开 Studio", exact=True).click()
            expect(app.locator("#navigation-status")).to_have_text("系统未能打开 Studio，可以复制地址。")
            expect(app.get_by_label("Studio 地址")).to_have_value(STUDIO + "/")
            title.click()
            expect(preview.get_by_text("先核对收费标准", exact=True)).to_be_visible()
            preview.get_by_role("button", name="关闭", exact=True).click()
            expect(preview).to_be_hidden()
            expect(title).to_be_focused()
            launches = page.evaluate("window.messages.filter(m => m.params?.name === 'open_vks_studio')")
            assert len(launches) == 1  # 页面顶部的跳转
            title.click()
            preview.get_by_role("link", name="在 Studio 打开原文章节").click()
            expect(preview).to_be_hidden()
            expect(app.locator("#navigation-status")).to_have_text("已请求系统浏览器打开 Studio。")
            expect(app.get_by_label("Studio 地址")).to_have_value(LINK)
            calls = page.evaluate("window.messages.filter(m => m.method === 'tools/call').map(m => m.params)")
            assert calls[0]["arguments"] == {"project_id": PROJECT, "selector": "latest_saved"}
            assert calls[1]["arguments"] == {"project_id": PROJECT, "release_id": RELEASE}
            assert calls[2]["arguments"] == {
                "project_id": PROJECT,
                "release_id": RELEASE,
                "query": "收费标准公式",
                "retrieval_mode": "keyword",
                "kinds": ["section"],
                "limit": 8,
            }
            assert [call["arguments"] for call in calls if call["name"] == "get_workspace_document"] == [
                {
                    "project_id": PROJECT,
                    "release_id": RELEASE,
                    "document_id": DOCUMENT,
                    "revision_id": REVISION,
                    "section_revision_ids": [SECTION],
                    "max_chars": 8000,
                    "offset": offset,
                }
                for offset in (0, 60)
            ]
            assert [call["arguments"] for call in calls if call["name"] == "read_vks_document_image"] == [
                {
                    "release_id": RELEASE,
                    "document_id": DOCUMENT,
                    "document_revision_id": REVISION,
                    "path": "attachments/%E8%B4%B9%E7%94%A8.png",
                }
            ]
            assert [call["arguments"] for call in calls if call["name"] == "open_vks_studio"] == [
                {"fragment": ""},
                {"fragment": FRAGMENT},
            ]
        finally:
            browser.close()


@pytest.mark.asyncio
async def test_studio_launcher_restricts_input_to_configured_origin(monkeypatch):
    from vks_connect import sidebar

    commands = []

    async def launch(argv, stdin):
        commands.append(argv)

    monkeypatch.setattr(sidebar.sys, "platform", "darwin")
    monkeypatch.setattr(sidebar.anyio, "run_process", launch)
    with pytest.raises(ValueError):
        await open_studio(STUDIO, "https://untrusted.example/")
    with pytest.raises(ValueError):
        await open_studio(STUDIO, FRAGMENT + "&next=https://untrusted.example/")
    assert commands == []
    await open_studio(STUDIO, "")
    await open_studio(STUDIO, FRAGMENT)
    assert commands == [["/usr/bin/open", STUDIO + "/"], ["/usr/bin/open", LINK]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, media, succeeds",
    [
        (200, "image/png", True),
        (200, "image/svg+xml", False),
        (302, "image/png", False),
        (403, "application/json", False),
    ],
)
async def test_document_image_uses_saved_attachment_route(status, media, succeeds):
    def handle(request):
        assert request.url.path == f"/api/v1/documents/{DOCUMENT}/revisions/{REVISION}/attachments"
        assert dict(request.url.params) == {"release_id": RELEASE, "path": "images/费用.png"}
        assert request.headers["authorization"] == "Bearer synthetic"
        return httpx.Response(
            status,
            headers={"content-type": media, "location": "https://untrusted.example/"},
            content=b"synthetic image bytes",
        )

    bridge = APIBridge(STUDIO, "synthetic", transport=httpx.MockTransport(handle))
    args = (RELEASE, DOCUMENT, REVISION, "images/费用.png")
    if succeeds:
        assert (await bridge.document_image(*args)).content[0].mimeType == media
    else:
        with pytest.raises(GatewayError):
            await bridge.document_image(*args)


def test_library_sidebar_shows_analysis_and_loads_chapters_only_for_preview():
    library_ref = "a" * 64
    file = "file:///tmp/charge-library.html"
    section = {
        "section_id": "formula", "title": "收费标准公式",
        "document_title": "收费手册", "file_url": file + "#section=formula",
    }
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright))
        try:
            page = browser.new_page(viewport={"width": 440, "height": 900})
            page.route("http://127.0.0.1:49152/", lambda route: route.fulfill(
                content_type="text/html",
                body='<iframe title="VKS" sandbox="allow-scripts" style="width:100%;height:100vh"></iframe>',
            ))
            page.goto("http://127.0.0.1:49152/")
            page.evaluate(
                """({html, library, section}) => {
                  const iframe = document.querySelector("iframe");
                  window.calls = [];
                  const send = (payload) => iframe.contentWindow.postMessage({jsonrpc:"2.0",...payload}, "*");
                  window.addEventListener("message", ({source, data}) => {
                    if (source !== iframe.contentWindow) return;
                    const {id, method, params} = data;
                    if (method === "ui/initialize") {
                      send({id, result:{hostContext:{theme:"dark"}}});
                    } else if (method === "ui/notifications/initialized") {
                      send({method:"ui/notifications/tool-result",params:{_meta:{"vks/library":{library}}}});
                    } else if (method === "tools/call") {
                      window.calls.push(params);
                      let result;
                      switch (params.name) {
                        case "vkl_get_library_context":
                          result = library;
                          break;
                        case "vkl_library_chatgpt_plan":
                          result = {can_ask:true, connected:true, account:"测试账号", pending:false,
                            models:params.arguments.action === "models" ? [{id:"test-model",name:"测试模型"}] : []};
                          break;
                        case "vkl_analyze_library":
                          result = {answer:"**计费依据**见章节 [1]。", sources:[{...section,number:1}]};
                          break;
                        case "vkl_search_library":
                          result = [{...section,excerpt:"搜索返回的原文片段"}];
                          break;
                        case "vkl_read_library_section":
                          result = {...section, offset:0, next_offset:null, content:"原文段落只在小窗读取。"};
                          break;
                        case "vkl_open_library":
                          result = {requested:true};
                          break;
                      }
                      send({id,result:{structuredContent:{data:result}}});
                    }
                  });
                  iframe.srcdoc = html;
                }""",
                {
                    "html": sidebar_page(),
                    "library": {"library_ref": library_ref, "file_url": file, "project_name": "云收费",
                                "version": "v24", "file_name": "v24.html", "can_analyze": True,
                                "host_capabilities": {"external_analysis": True}},
                    "section": section,
                },
            )
            app = page.frame_locator('iframe[title="VKS"]')
            query = app.get_by_label("检索成品库")
            query.fill("收费标准如何计算？")
            app.get_by_text("在面板内分析 · ChatGPT 订阅", exact=True).click()
            analyze = app.get_by_role("button", name="在面板内分析", exact=True)
            expect(app.get_by_label("订阅模型")).to_have_value("test-model")
            assert page.evaluate("!window.calls.some(c => c.name === 'vkl_analyze_library')")
            app.get_by_role("checkbox", name="允许发送问题", exact=False).check()
            analyze.click()
            expect(app.locator("#status")).to_have_text("分析完成 · 使用 ChatGPT 额度")
            expect(app.locator("#results strong")).to_have_text("计费依据")
            expect(app.locator(".references")).not_to_have_attribute("open", "")
            expect(app.get_by_text("原文段落只在小窗读取。")).to_have_count(0)
            assert page.evaluate("!window.calls.some(c => c.name === 'vkl_read_library_section')")
            assert page.evaluate("window.calls.find(c => c.name === 'vkl_analyze_library').arguments") == {
                "library_ref": library_ref, "question": "收费标准如何计算？", "model": "test-model", "allow_external": True,
            }
            app.get_by_role("button", name="预览引用 [1] 收费标准公式").click()
            modal = app.get_by_role("dialog", name="收费标准公式")
            expect(modal.get_by_text("原文段落只在小窗读取。")).to_be_visible()
            source = modal.get_by_role("link", name="在成品库打开原文章节")
            expect(source).to_have_attribute("href", section["file_url"])
            source.click()
            expect(app.get_by_label("成品库地址")).to_have_value(section["file_url"])
            expect(modal).to_be_hidden()
            assert page.evaluate("window.calls.find(c => c.name === 'vkl_open_library').arguments") == {
                "library_ref": library_ref, "section_id": "formula",
            }
            app.get_by_role("button", name="本地检索").click()
            expect(app.locator("#status")).to_have_text("找到 1 个章节")
            expect(app.get_by_role("button", name="收费标准公式", exact=True)).to_be_visible()
            expect(app.get_by_text("搜索返回的原文片段")).to_have_count(0)
            expect(app.locator("#results .rich-markdown")).to_have_count(0)
        finally:
            browser.close()


def test_online_sidebar_search_preview_and_studio_share_the_resolved_version():
    latest = "10000000-0000-0000-0000-000000000006"
    with (
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 440, "height": 900})
        page.route(STUDIO + "/", lambda route: route.fulfill(
            content_type="text/html",
            body='<iframe title="VKS" sandbox="allow-scripts" style="width:100%;height:95vh"></iframe>',
        ))
        page.goto(STUDIO + "/")
        page.evaluate(
            r"""({html, project, latest, legacy, locator, link, studio, png}) => {
              const frame = document.querySelector("iframe");
              window.calls = [];
              const send = packet => frame.contentWindow.postMessage({jsonrpc:"2.0",...packet},"*");
              window.addEventListener("message", ({source,data}) => {
                if (source !== frame.contentWindow) return;
                const {id,method,params} = data;
                if (method === "ui/initialize") {
                  send({id,result:{protocolVersion:params.protocolVersion}});
                  return;
                }
                if (method === "ui/notifications/initialized") {
                  send({method:"ui/notifications/tool-result",params:{_meta:{"vks/workspace":{
                    studioBaseUrl:studio,defaultProjectId:project,projects:[{id:project,name:"混合保存版本"}]
                  }}}});
                  return;
                }
                if (method !== "tools/call") return;
                window.calls.push(params);
                const args = params.arguments;
                let result;
                switch (params.name) {
                  case "get_project_version_context":
                    result = args.release_id === legacy
                      ? {project_id:project,release_id:legacy,name:"旧版",storage_format:"legacy_manifest"}
                      : {project_id:project,release_id:latest,name:"新版",storage_format:"state_root"};
                    break;
                  case "get_project_context":
                    result = {scope:{project_id:project,release_id:legacy,release_label:"旧版"}};
                    break;
                  case "search_version_documents":
                    result = {scope:{release_id:latest},items:[{
                      title:"新版检索结果",excerpt:"新版摘录",kind:"section",
                      document_title:"新版手册",document_id:locator.document_id,
                      document_revision_id:locator.document_revision_id,revision_id:locator.section_revision_id,
                    }]};
                    break;
                  case "read_version_document": {
                    const markdown = args.section_revision_id
                      ? "**新版固定正文**\n\n![同版图片](images/证据.png)"
                      : "**第一章全文**";
                    result = {scope:{release_id:latest},document_id:locator.document_id,document_revision_id:locator.document_revision_id,
                      section_revision_id:args.section_revision_id,markdown,offset:args.offset,next_offset:null,
                      total_chars:Array.from(markdown).length};
                    break;
                  }
                  case "read_vks_document_image":
                    send({id,result:{content:[{type:"image",mimeType:"image/png",data:png}]}});
                    return;
                  case "search_knowledge":
                    result = [{entity:{name:"旧版检索结果"},locator,studio_url:link}];
                    break;
                  case "get_workspace_document":
                    result = {document_id:locator.document_id,entity_revision_id:locator.document_revision_id,
                      offset:args.offset,next_offset:null,sections:[{locator,section_revision_id:locator.section_revision_id,
                        content:"**旧版固定正文**"}]};
                    break;
                  case "open_vks_studio":
                    result = {requested:true};
                    break;
                }
                send({id,result:{structuredContent:{data:result}}});
              });
              frame.srcdoc = html;
            }""",
            {"html": sidebar_page(), "project": PROJECT, "latest": latest, "legacy": RELEASE,
             "locator": LOCATOR, "link": LINK, "studio": STUDIO, "png": PNG},
        )
        app = page.frame_locator('iframe[title="VKS"]')
        expect(app.get_by_text("保存版本 新版", exact=True)).to_be_visible()
        app.get_by_label("搜索保存版本").fill("原文")
        app.get_by_role("button", name="搜索", exact=True).click()
        expect(app.get_by_text("新版摘录", exact=True)).to_be_visible()
        app.get_by_role("button", name="新版检索结果", exact=True).click()
        expect(app.get_by_text("新版固定正文", exact=True)).to_be_visible()
        dialog = app.get_by_role("dialog", name="新版检索结果")
        expect(dialog.get_by_role("img", name="同版图片")).to_be_visible()
        expect(dialog.get_by_text("第一章全文")).to_have_count(0)
        dialog.get_by_role("button", name="读取整篇文档").click()
        expect(app.get_by_text("第一章全文", exact=True)).to_be_visible()
        app.get_by_role("button", name="返回上一处").click()
        expect(dialog.get_by_text("新版固定正文", exact=True)).to_be_visible()
        dialog.get_by_role("link", name="在 Studio 打开固定版文档").click()
        expect(app.get_by_label("Studio 地址")).to_have_value(
            STUDIO + f"/#project={PROJECT}&view=versions&version_tab=history&version_read=yes&selected_release={latest}"
                     f"&history_domain=documents&history_object={DOCUMENT}"
        )
        app.get_by_label("固定保存版 ID").fill(RELEASE)
        app.locator("#choose-version").click()
        expect(app.get_by_text("保存版本 旧版", exact=True)).to_be_visible()
        app.get_by_label("搜索保存版本").fill("原文")
        app.get_by_role("button", name="搜索", exact=True).click()
        app.get_by_role("button", name="旧版检索结果", exact=True).click()
        expect(app.get_by_text("旧版固定正文", exact=True)).to_be_visible()
        calls = page.evaluate("window.calls")
        by_name = {call["name"]: call["arguments"] for call in calls}
        for name in ("search_version_documents", "read_version_document"):
            assert by_name[name]["project_id"] == PROJECT and by_name[name]["release_id"] == latest
        excerpt_calls = [call["arguments"] for call in calls if call["name"] == "read_version_document"]
        assert [args.get("section_revision_id") for args in excerpt_calls] == [SECTION, None, SECTION]
        image = by_name["read_vks_document_image"]
        assert image["project_id"] == PROJECT and image["release_id"] == latest and image["document_revision_id"] == REVISION
        for name in ("get_project_context", "search_knowledge", "get_workspace_document"):
            assert by_name[name]["project_id"] == PROJECT and by_name[name]["release_id"] == RELEASE


@pytest.mark.parametrize("message_support", ["available", "rejected", "missing"])
def test_qoder_sidebar_prefills_draft_or_preserves_copy_fallback(message_support):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True)
        page = browser.new_page(viewport={"width": 440, "height": 900}, offline=True)
        mount_panel(page)
        page.evaluate(
            """({html, messageSupport}) => {
              const frame = document.querySelector("iframe");
              const send = (payload) => frame.contentWindow.postMessage({jsonrpc:"2.0", ...payload}, "*");
              window.drafts = [];
              window.addEventListener("message", ({source, data}) => {
                if (source !== frame.contentWindow) return;
                const {id, method, params} = data;
                if (method === "ui/initialize") {
                  send({id, result:{hostCapabilities:messageSupport === "missing" ? {} : {message:{}}}});
                } else if (method === "ui/notifications/initialized") {
                  send({method:"ui/notifications/tool-result", params:{structuredContent:{data:{
                    view:"library", host:"qoder", native_picker:true, library:{section_count:2,
                      library_ref:"a".repeat(64), file_url:"file:///tmp/sample.html", file_name:"样本.html",
                      project_name:"本机项目", version:"v1", capabilities:{},
                      host_capabilities:{external_analysis:false, native_picker:true}}}}}});
                } else if (method === "ui/message") {
                  window.drafts.push(params);
                  if (messageSupport === "rejected") send({id, error:{code:-32603, message:"mock failure"}});
                  else send({id, result:{}});
                }
              });
              frame.srcdoc = html;
            }""",
            {"html": sidebar_page(), "messageSupport": message_support},
        )
        app = page.frame_locator('iframe[title="VKS"]')
        expect(app.get_by_text("本机项目 · v1 · 样本.html")).to_be_visible()
        expect(app.get_by_text("在面板内分析 · ChatGPT 订阅")).to_be_hidden()
        app.get_by_label("向成品库提问").fill("核对保存的办理流程")
        app.get_by_role("button", name="交给 Qoder 分析").click()
        if message_support == "available":
            expect(app.locator("#status")).to_have_text("已在 Qoder 打开提问草稿。")
        else:
            expect(app.get_by_role("button", name="复制提问")).to_be_visible()
            assert "核对保存的办理流程" in app.locator("#qoder-prompt").input_value()
        drafts = page.evaluate("window.drafts")
        if message_support == "missing":
            assert drafts == []
        else:
            assert len(drafts) == 1
            assert drafts[0]["_meta"] == {"qoder/message": {"target": "new", "send": False}}
            assert "a" * 64 in drafts[0]["content"][0]["text"]
        browser.close()


@pytest.mark.parametrize("starting_capability", ["absent", "stale_legacy", "denied_after_init"])
def test_codex_sidebar_shows_verified_library_info_and_removes_unavailable_analysis(starting_capability):
    with (
        sync_playwright() as playwright,
        playwright.chromium.launch(executable_path=chromium_path(playwright), headless=True) as browser,
    ):
        page = browser.new_page(viewport={"width": 375, "height": 900}, offline=True)
        mount_panel(page)
        page.evaluate(
            """({html, startingCapability}) => {
              const frame = document.querySelector("iframe");
              const send = (payload) => frame.contentWindow.postMessage({jsonrpc:"2.0", ...payload}, "*");
              const verified = {library_ref:"f".repeat(64), file_url:"file:///C:/VKS/%E6%88%90%E5%93%81%20%26.html",
                file_name:"成品 &.html", project_name:"收费资料", version:"v33", schema_version:2,
                can_analyze:true, capabilities:{}, host_capabilities:{host:"codex", external_analysis:
                    startingCapability === "denied_after_init"}};
              const initial = {...verified, schema_version:undefined, host_capabilities:
                startingCapability === "absent" ? undefined : {external_analysis:true}};
              window.calls = [];
              window.addEventListener("message", ({source, data}) => {
                if (source !== frame.contentWindow) return;
                const {id, method, params} = data;
                if (method === "ui/initialize") send({id, result:{hostCapabilities:{}}});
                else if (method === "ui/notifications/initialized") {
                  send({method:"ui/notifications/tool-result", params:{_meta:{"vks/library":{library:initial}}}});
                } else if (method === "tools/call") {
                  window.calls.push(params.name);
                  if (params.name === "vkl_get_library_context") {
                    send({id,result:{structuredContent:{data:verified}}});
                  } else if (params.name === "vkl_library_chatgpt_plan") {
                    send({id,result:{isError:true,structuredContent:{error:{code:"VKS_READONLY_PROFILE",
                        message:"该工具不在当前成品库入口的范围。"}}}});
                  }
                }
              });
              frame.srcdoc = html;
            }""",
            {"html": sidebar_page(), "startingCapability": starting_capability},
        )
        app = page.frame_locator('iframe[title="VKS"]')
        info = app.locator("#library-info")
        expect(info.locator("#info-schema")).to_have_text("2")  # Updated through the live context call.
        expect(info.locator("#info-path")).to_be_hidden()
        expect(app.get_by_role("button", name="检查成品库引用")).to_be_hidden()
        info.get_by_text("成品库信息", exact=True).click()
        expect(info.get_by_role("button", name="检查成品库引用")).to_be_visible()
        expect(info.locator("#info-project")).to_have_text("收费资料")
        expect(info.locator("#info-release")).to_have_text("v33")
        expect(info.locator("#info-path")).to_have_text(r"C:\VKS\成品 &.html")
        expect(info.locator("#info-fingerprint")).to_have_text("f" * 64)
        expect(info.locator("#info-plugin")).to_have_text(CONNECTOR_VERSION)
        analysis = app.get_by_text("在面板内分析 · ChatGPT 订阅", exact=True)
        if starting_capability == "denied_after_init":
            analysis.click()
        expect(analysis).to_be_hidden()
        expect(app.get_by_text("该工具不在当前成品库入口的范围。")).to_be_hidden()
        assert page.evaluate("window.calls") == ["vkl_get_library_context"] + (
            ["vkl_library_chatgpt_plan"] if starting_capability == "denied_after_init" else []
        )
        expect(app.get_by_role("button", name="交给 Codex 分析")).to_be_hidden()
        expect(app.get_by_role("button", name="复制提问")).to_be_hidden()
        expect(app.get_by_role("button", name="本地检索")).to_be_visible()
