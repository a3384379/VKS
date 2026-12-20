const demo = {
  "save-full-version": {
    title: "模拟保存版本",
    help: "为当前演示组合填写版本名称。",
    field: "版本名称",
    value: "星桥演练 · 4.1 补充说明",
    run: name => `已在本页模拟保存「${name}」。保存内容：原型、手册与关联。`,
  },
  "search-query": {
    title: "模拟全局搜索与依据",
    help: "可检索收据更正、付款核对、缺口核实或访客预约。",
    field: "需要查找什么依据",
    value: "收据更正",
    run: query => {
      if (query === "缺口核实") return "模拟核实 · 补充付款流水后，付款核对已核实。\n再补收据更正资料，付款依据已迁移，仍为已核实。\n尚缺收据补发结果，可补充对应的回执。";
      const passages = [
        ["收据更正", "收据 RC-0208 为 128.00 元。抬头错误且金额一致时，保存更正记录并补发。"],
        ["付款核对", "核对 PAY-2028 与 RC-0208。流水缺失时登记缺口。"],
        ["访客预约", "XB-1031 已确认，12 月 10 日 14:00 到访北楼。"],
      ];
      const matches = passages.filter(([title,body]) => (title+body).includes(query));
      return matches.length ? matches.map(([title,body]) => `直接匹配 · ${title}\n${body}${title === "收据更正" ? "\n\n关联引用 · 付款核对\n核对 PAY-2028 与 RC-0208。流水缺失时登记缺口。" : ""}`).join("\n\n") : "当前演示资料里没有匹配原文。";
    },
  },
  "changes-example": {
    title: "模拟批量编辑计划",
    help: "查看星桥规则从「待核对」改为自定义状态的差异。",
    field: "拟修改的工单状态",
    value: "待人工复核",
    run: value => `模拟计划 · 演示业务.md · 收据更正\n修改前：待核对\n计划正文：${value}\n实际提交时应复核来源修订与引用。`,
  },
  "directory-scan": {
    title: "模拟设备检查",
    help: "查看模拟设备上次确认的文档变化。",
    run: () => "模拟检查完成，园区手册更新 1 项。可在设备与记录中核对草稿修订。",
  },
  "directory-pause": {
    title: "模拟暂停自动同步",
    help: "暂停后保留已经导入的资料。",
    run: () => "星桥园区手册的模拟设备已暂停。上次成功同步记录仍可查。",
  },
  watch: {
    title: "开启自动维护", help: "模拟开启，实际项目需要配置 AI。",
    run: () => "已模拟开启。资料变化后继续核对，人工回答保持原样。",
  },
  "watch-results": {
    title: "维护动态", help: "模拟查看补写记录。",
    run: () => "已用项目资料补充一处待补章节。可从变更记录查看差异并撤回。",
  },
  "watch-attention": {
    title: "需要关注", help: "模拟查看冲突。",
    run: () => "两份材料中的时限不同，已保留原文。",
  },
  "watch-gaps": {
    title: "知识缺口", help: "模拟按问题查看来源。",
    run: () => "付款核对与退款核对分开核实，避免同名问题混用证据。",
  },
  "maintenance-rule": {
    title: "模拟自动维护",
    help: "点确定模拟一次 AI 检查。无需创建规则。",
    run: () => "资料不足。付款核对章节给出了经办人和下一步，尚缺人工核对的完成时限。模拟正文保持原内容。",
  },
  "document-references": {
    title: "原文引用与嵌入",
    help: "来源是《资料与版本》的「导入和启用资料」章节。",
    run: () => "已显示模拟引用范围。请在外层 Studio 的文档页查看原文、修订与章节定位。",
  },
  "library-filter": {
    title: "模拟资料筛选",
    help: "输入资料标题关键词，检查命中演示资料。",
    field: "搜索资料",
    value: "演示",
    run: value => {
      const titles = ["快速开始","资料与版本","原型与关联","文档阅读与引用","知识工作台","AI 与 MCP","维护与回归","演示业务","排查与维护边界","演示操作清单"];
      const matches = titles.filter(title => title.includes(value));
      return matches.length ? matches.map(title => "《"+title+"》").join("、") : "筛选结果为空。";
    },
  },
  "assistant-setup": {
    title: "项目模型未就绪",
    help: "这个模拟项目尚未启用回答来源。可以继续查看文档。",
    run: () => "模拟流程：打开「配置项目模型」，保存并启用来源。点击「返回知识助手」回到刚才的控件和页签，再重试讲解或原问题。",
  },
  "api-key-settings": {
    title: "API Key 配置示例",
    help: "在外层 Studio 保存真实连接。这里展示保存后需要检查的内容。",
    run: () => "模拟回执：连接配置已检查。请核对当前激活的回答来源与连接测试结果。",
  },
  "codex-settings": {
    title: "Codex 授权配置示例",
    help: "授权与模型设置由外层 Studio 管理。",
    run: () => "模拟回执：已打开配置。检查宿主授权、模型和当前激活来源。",
  },
  "index-settings": {
    title: "知识检索示例",
    help: "演练中用固定关键词结果核对章节。",
    run: () => "模拟索引：文档可按关键词查询。实际嵌入索引状态请查看外层 Studio。",
  },
  "graph-reconcile": {
    title: "核对原收据与流水",
    help: "PAY-2028 与 RC-0208 的对照关系来自付款核对章节。",
    run: () => "已到账且金额一致可继续更正。若原单金额不一致或缺少流水，转入人工核对。",
  },
  "graph-reissue": {
    title: "保存更正并补发",
    help: "抬头有误，且已完成到账及金额核对。",
    run: () => "模拟回执：保存抬头更正记录，补发对应收据。",
  },
  "graph-hold": {
    title: "进入人工核对",
    help: "流水缺失或金额不一致。",
    run: () => "模拟回执：保留原收据，并登记需要补充的流水。请在业务完整性中分别核对缺失的时限依据和补齐后的回查路径。",
  },
};
const dialog = document.querySelector("dialog");
const form = dialog.querySelector("form");
const field = form.elements.value;
const box = document.querySelector("#result");
let action;
for (const control of document.querySelectorAll("[data-action]")) control.addEventListener("click", () => {
  action = demo[control.dataset.action];
  if (!action) return;
  dialog.querySelector("h2").textContent = action.title;
  dialog.querySelector("p").textContent = action.help;
  const label = form.querySelector("label");
  label.hidden = !action.field;
  label.querySelector("span").textContent = action.field || "";
  field.required = !!action.field;
  field.value = action.value || "";
  form.querySelector("#confirm-demo").textContent = action.field ? "确认演练" : "查看模拟结果";
  dialog.showModal();
});
function submitDemo() {
  if (!form.reportValidity()) return;
  if (action.field && !field.value.trim()) {
    field.focus();
    return;
  }
  box.textContent = action.run(field.value.trim());
  dialog.close();
  box.focus();
}
form.querySelector("#confirm-demo").addEventListener("click", submitDemo);
form.addEventListener("submit", event => event.preventDefault());
field.addEventListener("keydown", event => {
  if (event.key === "Enter") {
    event.preventDefault();
    submitDemo();
  }
});
form.querySelector("#cancel-demo").addEventListener("click", () => dialog.close());
