import assert from "node:assert/strict";
import test from "node:test";
import fs from "node:fs/promises";
import { transform } from "esbuild";

const source = await fs.readFile(
  new URL("../../studio/src/bindingModuleTree.ts", import.meta.url),
  "utf8",
);
const compiled = await transform(source, { loader: "ts", format: "esm" });
const { bindingModuleTree, bindingPageKey, moduleKnowledge } = await import(
  "data:text/javascript;base64," + Buffer.from(compiled.code).toString("base64")
);
const row = (
  id,
  route,
  label,
  selector = "body",
  pack = "pack",
  frames = ["actualPage"],
) => ({
  id,
  package_id: pack,
  target: { route, label, selector, frame_path: frames },
});

test("module selection covers descendant feature pages and embedded controls without flattening them", () => {
  const rows = [
    row("add", "/actual/物业缴费/items.html", "新增", "#add"),
    row(
      "module",
      "/actual/物业缴费/items.html",
      "收费项目管理 · 真实模板离线原型",
    ),
    row("embedded", "/actual/物业缴费/items.html", "确定", "#ok", "pack", [
      "actualPage",
      "dialog",
    ]),
    row("reduce", "/actual/物业缴费/reduce.html", "减免类型"),
    row("report", "/actual/物业报表/stat.html", "统计"),
  ];
  const tree = bindingModuleTree(rows);
  const fees = tree.roots.find((n) => n.label === "物业缴费");
  assert.equal(tree.roots.length, 2);
  assert.deepEqual(fees.children.map((n) => n.label).sort(), [
    "减免类型",
    "收费项目管理",
  ]);
  assert.deepEqual([...fees.bindingIds].sort(), [
    "add",
    "embedded",
    "module",
    "reduce",
  ]);
  const page = tree.byPage.get(bindingPageKey(rows[0]));
  assert.deepEqual([...page.bindingIds].sort(), ["add", "embedded", "module"]);
  assert.deepEqual(page.path, ["物业缴费", "收费项目管理"]);
});

test("source titles name pages with no saved module binding, while unreadable/unbound metadata creates no nodes", () => {
  const rows = [
    row("control", "/actual/物业缴费/item.html", "删除", "#delete"),
  ];
  const tree = bindingModuleTree(
    rows,
    [],
    [
      {
        package_id: "pack",
        route: rows[0].target.route,
        label: "收费项目管理",
      },
      {
        package_id: "pack",
        route: "/actual/隐藏模块/private.html",
        label: "Hidden name",
      },
    ],
  );
  assert.equal(tree.roots.length, 1);
  assert.equal(tree.roots[0].children[0].label, "收费项目管理");
  assert.equal(tree.nodes.size, 2);
});

test("equal module and page labels from different source packages keep independent selections", () => {
  const rows = [
    row("a", "/actual/物业缴费/list.html", "列表", "body", "a"),
    row("b", "/actual/物业缴费/list.html", "列表", "body", "b"),
  ];
  const tree = bindingModuleTree(rows, [
    { id: "a", name: "管理前端" },
    { id: "b", name: "员工前端" },
  ]);
  assert.equal(tree.roots.length, 2);
  assert.notEqual(tree.roots[0].label, tree.roots[1].label);
  for (const root of tree.roots) {
    assert.equal(root.bindingIds.size, 1);
    assert.equal(root.children[0].path[0], root.label);
  }
});

test("nested directories decode safely and retain every business level", () => {
  const tree = bindingModuleTree([
    row(
      "a",
      "/actual/%E7%89%A9%E4%B8%9A%E7%BC%B4%E8%B4%B9/收费配置/items.html",
      "收费项",
    ),
  ]);
  assert.deepEqual(tree.roots[0].children[0].children[0].path, [
    "物业缴费",
    "收费配置",
    "收费项",
  ]);
  assert.doesNotThrow(() =>
    bindingModuleTree([row("b", "/actual/%bad/x.html", "X")]),
  );
});

test("standalone and legacy pages remain selectable without inventing a business category", () => {
  const tree = bindingModuleTree(
    [row("a", "/", "首页"), row("b", "/list.html", "旧列表")],
    [{ id: "pack", name: "收费前端" }],
  );
  assert.equal(tree.roots[0].label, "收费前端");
  assert.equal(tree.roots[0].bindingIds.size, 2);
  const mixed = bindingModuleTree([
    row("a", "/", "首页"),
    row("b", "/actual/物业缴费/list.html", "列表"),
  ]);
  assert.ok(mixed.roots.some((n) => n.label === "其他页面"));
});

test("page selection identity survives metadata loading and the shallow page wins over iframe titles", () => {
  const rows = [
    row("deep", "/actual/物业缴费/items.html", "弹窗", "body", "pack", [
      "actualPage",
      "dialog",
    ]),
    row("page", "/actual/物业缴费/items.html", "收费项目", "body"),
  ];
  const first = bindingModuleTree(rows);
  const later = bindingModuleTree(
    rows,
    [],
    [
      {
        package_id: "pack",
        route: rows[0].target.route,
        label: "完整功能名称",
        frame_path: ["actualPage"],
      },
    ],
  );
  assert.equal(first.roots[0].children[0].label, "收费项目");
  assert.equal(first.roots[0].children[0].id, later.roots[0].children[0].id);
  assert.equal(later.roots[0].children[0].label, "完整功能名称");
});

test("prototype menu order, scope and readable pages take precedence over file paths", () => {
  const bindings = [
    row("item", "/actual/物业缴费/items.html", "原始文件名"),
    row("child", "/actual/物业缴费/items.html", "确定", "#ok", "pack", ["actualPage", "dialog"]),
    row("cash", "/actual/物业缴费/cash.html", "收费台"),
    row("config", "/actual/物业缴费/config.html", "配置"),
    row("extra", "/actual/物业缴费/components/dialog.html", "收费对话框"),
    row("legacy", "/detail.html", "旧详情"),
    row("other", "/actual/物业缴费/items.html", "其他包", "body", "other"),
  ];
  const menu = (route, label, menu_group) => ({ package_id: "pack", label, menu_group, route });
  const tree = bindingModuleTree(bindings, [], [
    menu("/actual/hidden.html", "不可读页面", "隐藏模块"),
    menu(bindings[2].target.route, "收费台", "账单中心"),
    menu(bindings[3].target.route, "物业收费配置", "收费设置"),
    menu(bindings[0].target.route, "收费项目管理", "收费设置"),
  ]);
  assert.deepEqual(tree.roots.slice(0, 2).map(n => n.label), ["账单中心", "收费设置"]);
  assert.deepEqual(tree.roots[1].children.map(n => n.label), ["物业收费配置", "收费项目管理"]);
  assert.deepEqual([...tree.roots[1].bindingIds], ["item", "child", "config"]);
  assert.equal(tree.roots.some(n => n.label === "隐藏模块"), false);
  const path = (i) => tree.byPage.get(bindingPageKey(bindings[i])).path;
  assert.deepEqual(path(1), ["收费设置", "收费项目管理"]);
  assert.deepEqual(path(4), ["未归类组件", "物业缴费", "收费对话框"]);
  assert.deepEqual(path(5), ["其他页面", "旧详情"]);
  assert.deepEqual(path(6), ["物业缴费", "其他包"]);
});

test("charge menu owns only its exact component routes and their controls, regardless of row order", () => {
  const base = "/actual/物业缴费/";
  const prefix = base + "components/pages__BillingCenter__components__";
  const rows = [
    row("open", prefix + "add.html", "创建账单"),
    row("button", prefix + "add.html", "保存", "#save"),
    row("drawer", prefix + "DrawerDetailPage.html", "账单详情"),
    row("detail", prefix + "detailPage.html", "账单详情"),
    row("global", base + "components/components__BillingCenter__shared.html", "共享"),
    row("other", "/actual/物业报表/components/BillingCenter__components__edit.html", "另一个目录"),
    row("similar", base + "components/pages__BillingCenterDetail__components__save.html", "其他模块"),
    row("menu", base + "BillingCenter.html", "账单中心"),
    row("invoice", base + "invoice.html", "开票"),
    row("external", prefix + "add.html", "其他包", "body", "another"),
  ];
  const menu = rows.slice(7, 9).map(({ package_id, target: { route, label } }) =>
    ({ package_id, route, label, menu_group: "智能计费" }));
  const tree = bindingModuleTree(rows, [], menu);
  const group = tree.roots[0], page = group.children[0];
  assert.equal(page.label, "账单中心");
  assert.equal(page.children.length, 3);
  assert.deepEqual(new Set(page.bindingIds), new Set(["menu", "open", "button", "drawer", "detail"]));
  assert.equal(group.bindingIds.size, 6);
  const nested = tree.byPage.get(bindingPageKey(rows[0]));
  assert.deepEqual(nested.path, ["智能计费", "账单中心", "创建账单"]);
  assert.deepEqual([...nested.bindingIds], ["open", "button"]);
  assert.equal(new Set(page.children.map(n => n.label)).size, 3);
  assert.equal(tree.nodes.get(page.id), page);
  assert.equal(tree.roots.reduce((sum, n) => sum + n.bindingIds.size, 0), rows.length);
});

test("unreadable and ambiguous parents never receive components; nested and plain charge exports are supported", () => {
  const rows = [
    row("reconcile", "/actual/A/reconcile.html", "对账"),
    row("dialog", "/actual/A/components/pages__batch__reconcile__components__confirm.html", "确认"),
    row("export", "/actual/A/components/reconcile__components__export.html", "导出"),
    row("nested", "/actual/A/components/pages__batch__reconcile__preview.html", "预览"),
    row("hidden", "/actual/A/components/secret__components__edit.html", "编辑"),
    row("ambiguous", "/actual/A/components/pages__reconcile__check__components__dialog.html", "待核实"),
    row("check", "/actual/A/check.html", "核对"),
  ];
  const tree = bindingModuleTree(rows, [], ["reconcile", "secret", "check"].map(key =>
    ({package_id: "pack", route: "/actual/A/" + key + ".html", label: key, menu_group: "台账"})));
  const parent = tree.byPage.get(bindingPageKey(rows[0]));
  assert.deepEqual([...parent.bindingIds], ["reconcile", "dialog", "export", "nested"]);
  assert.deepEqual(tree.roots[0].children.map(n => n.label), ["reconcile", "check"]);
  assert.deepEqual([...tree.roots.find(n => n.label === "未归类组件").bindingIds], ["hidden", "ambiguous"]);
});

test("page knowledge excludes other frames and keeps independent components outside the active count", () => {
  const page = row("page", "/actual/物业缴费/chargeStation.html", "收费台");
  const component = row("dialog", "/actual/物业缴费/components/pages__chargeStation__components__refund.html", "退款");
  const rows = [page, component, row("other", page.target.route, "收费台", "body", "x"),
    row("embedded", page.target.route, "收费台", "body", "pack", ["other"]),
    { ...page, excluded: true }, { ...page, validity_status: "stale" },
    row("button", page.target.route, "提交", "#submit"),
    row("foreign", "/actual/其他/components/pages__chargeStation__components__x.html", "其他")];
  assert.deepEqual(moduleKnowledge(rows, "pack", page.target), { current: page, components: [component] });
  assert.equal(moduleKnowledge(rows, "pack", component.target).current, component);
  assert.equal(moduleKnowledge([...rows, page], "pack", page.target).current, undefined);
});
