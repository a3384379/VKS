"""Package the VKS manual and simulated Studio prototype for Materials."""

import argparse
import html
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
PROTOTYPE = ROOT / "prototype"
VIEWS = {
    "index": ("项目中心", "打开星桥园区项目，或预览新建项目。", ("prototype", "new-project")),
    "new-project": ("新建项目", "项目名称与说明使用模拟数据。", ("prototype", "index")),
    "prototype": ("原型浏览", "打开模拟工单台，体验搜索、状态筛选、表单保存和数据恢复。", ("desk", "links")),
    "documents": ("文档阅读与引用", "通过文档目录、正文、引用和嵌入检查原文位置。", ("library", "links")),
    "materials": ("资料管理与保存版本", "示例包含两类资料包和两次保存版本。", ("prototype", "documents")),
    "links": ("关联管理", "示例展示三个业务控件与原文的关系。", ("desk", "documents")),
    "graphs": ("图谱", "查看星桥服务台的模拟收据更正流程。", ("receipt-graph",)),
    "receipt-graph": ("图谱 · 金额一致", "核对通过后补发收据。还有一条人工核对分支。", ("receipt-manual", "desk")),
    "receipt-manual": ("图谱 · 人工核对", "保留原单与依据缺口。", ("receipt-graph", "documents")),
    "library": ("知识工作台 · 资料库", "模拟知识文档可按标题、业务模块和资料类型筛选。", ("documents", "evidence")),
    "evidence": ("知识工作台 · 证据检索", "查看收据更正查询的原文和来源范围。", ("documents",)),
    "changes": ("知识工作台 · 批量编辑", "用模拟正文生成一份可比较的修改计划。", ("documents",)),
    "maintenance": ("知识工作台 · 自动维护", "模拟 AI 自动检查，在依据不足时保留原文并留下记录。", ("receipt-manual",)),
    "directory": ("知识工作台 · 资料同步", "在「设备与记录」查看模拟来源的检查时间和应用记录，演练立即检查与暂停。", ("materials",)),
    "ai": ("AI 设置", "分别查看 API Key、Codex 授权以及知识检索的设置位置。", ("evidence",)),
}
NAVIGATION = ("index", "prototype", "documents", "library", "materials", "links", "graphs", "ai")
WORKBENCH_NAV = ("library", "evidence", "changes", "maintenance", "directory")
SUPPLEMENTAL_ACTIONS = {
    "changes": [("changes-example", "生成模拟修改计划")],
    "ai": [("assistant-setup", "演练模型未就绪")],
}
WIDTH, HEIGHT = 1360, 880


def title(view):
    return "星桥模拟工单台" if view == "desk" else VIEWS[view][0]


def link(view, label=None, current=False):
    destination = "receipt-graph" if view == "graphs" else view
    return f'<a href="{destination}.html"{" aria-current=page" if current else ""}>{html.escape(label or title(view))}</a>'


def control(hotspot, *, positioned):
    key, dest = hotspot["id"], hotspot["dest"]
    if key == "nav-graphs" and dest == "graphs":
        dest = "receipt-graph"
    label = html.escape(hotspot["label"])
    fields = f'id="{key}"' if positioned else ""
    if positioned:
        values = ("left", "top", "width", "height")
        scale = (WIDTH, HEIGHT, WIDTH, HEIGHT)
        css = ";".join(
            f"{name}:{100 * hotspot[property] / span:.5f}%"
            for name, property, span in zip(values, ("x", "y", "width", "height"), scale)
        )
        fields += f' class="hotspot" style="{css}" aria-label="{label}"'
        text = ""
    else:
        text = label
    if dest:
        return f'<a {fields} href="{dest}.html">{text}</a>'
    return f'<button {fields} type="button" data-action="{key}">{text}</button>'


def page(view, hotspots):
    name, description, destinations = VIEWS[view]
    primary = "".join(link(item, current=view == item or item == "graphs" and view in ("receipt-graph", "receipt-manual")) for item in NAVIGATION)
    if view in WORKBENCH_NAV:
        nav = "".join(link(item, VIEWS[item][0].split(" · ")[1], view == item) for item in WORKBENCH_NAV)
        primary += f'</nav><nav aria-label="知识工作台演示">{nav}'
    actions = "".join(control(item, positioned=True) for item in hotspots)
    examples = [row for row in hotspots if not row["id"].startswith(("nav-", "tab-"))]
    examples.extend(
        {"id": key, "label": text, "dest": ""}
        for key, text in SUPPLEMENTAL_ACTIONS.get(view, [])
        if key not in {item["id"] for item in examples}
    )
    action_links = "".join(control(item, positioned=False) for item in examples)
    action_links += "".join(link(item) for item in destinations if item not in {row["dest"] for row in examples})
    return f"""<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{name} · VKS 4.1 演示</title><link rel="stylesheet" href="guide.css"><script defer src="guide.js"></script></head>
<body><main class="wrap">
<header class="topline"><div><h1>{name}</h1><p class="caption">{description}</p></div><span class="badge">VKS 4.1 · 模拟数据</span></header>
<nav aria-label="Studio 原型导览">{primary}</nav>
<section aria-label="本页可操作入口" class="actions">{action_links}</section>
<div id="result" class="status" role="status" tabindex="-1"></div>
<figure class="stage" style="margin-top:14px"><img src="screens/{view}.png" alt="知境 Studio 的{name}演示画面" width="{WIDTH}" height="{HEIGHT}">{actions}</figure>
<dialog aria-labelledby="demo-title"><form><h2 id="demo-title"></h2><p></p>
<label><span></span><input name="value" maxlength="120"></label>
<div class="actions"><button type="button" id="cancel-demo">取消</button><button type="button" id="confirm-demo" class="primary">确认演练</button></div></form></dialog>
</main></body></html>
"""


def write_zip(path, entries):
    with ZipFile(path, "w") as archive:
        for name, raw in sorted(entries.items()):
            info = ZipInfo(name, (2026, 12, 3, 0, 0, 0))
            archive.writestr(info, raw, compress_type=ZIP_DEFLATED)


def build(output):
    hotspots = json.loads((PROTOTYPE / "hotspots.json").read_text(encoding="utf-8"))
    if set(hotspots) != set(VIEWS):
        raise ValueError("演示页面和热点清单不一致")
    documents = {path.name: path.read_bytes() for path in (ROOT / "manual").glob("*.md")}
    assets = {name: (PROTOTYPE / name).read_bytes() for name in ("desk.html", "guide.js", "guide.css")}
    for view, entries in hotspots.items():
        ids = {entry["id"] for entry in entries}
        if len(ids) != len(entries) or any(item["dest"] not in {*VIEWS, "desk", ""} for item in entries):
            raise ValueError(f"无效演示入口 {view}")
        if any(
            not (
                0 <= row["x"] < row["x"] + row["width"] <= WIDTH and 0 <= row["y"] < row["y"] + row["height"] <= HEIGHT
            )
            for row in entries
        ):
            raise ValueError(f"演示热点超出捕获画面 {view}")
        name = f"screens/{view}.png"
        assets[name] = (PROTOTYPE / name).read_bytes()
        assets[f"{view}.html"] = page(view, entries).encode()
    output.mkdir(parents=True, exist_ok=True)
    write_zip(output / "vks-manual.zip", documents)
    write_zip(output / "vks-prototype.zip", assets)
    print(f"{len(documents)} 篇 Markdown · {len(VIEWS) + 1} 个原型场景 · {sum(map(len, hotspots.values()))} 个画面热点")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="打包输出目录")
    build(parser.parse_args().output)
