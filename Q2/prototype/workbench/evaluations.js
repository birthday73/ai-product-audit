"use strict";

const pluginDetails = {
  conclusion_quality: { name: "结论质量", summary: "联合正确率、机审率和机审正确率",
    metrics: { all: "审核单元", correct: "联合正确", accuracy: "联合正确率",
      machine_review_rate: "机审率", machine_accuracy: "机审正确率" } },
  evidence_grounding: { name: "证据依据", summary: "材料、页码、坐标及可核验事实",
    metrics: { valid_structure_count: "合法引用", grounded_count: "事实已核验",
      unsupported_count: "证据不支持", unverified_count: "待核验", invalid_reference_count: "无效引用" } },
  version_comparison: { name: "版本对比", summary: "B001 修复前后归档的差异",
    metrics: { repaired: "已修复", new_errors: "新增错误", unchanged: "正确状态未变",
      baseline_accuracy: "基线正确率", candidate_accuracy: "候选正确率" } },
};
const evaluationStatuses = { running: "运行中", completed: "已完成", failed: "失败", interrupted: "已中断" };
let evaluationState;
let evaluationId = "";
let evaluationRequest = 0;
let evaluationPoll;
let evaluationBusy = false;

function renderPluginSettings() {
  $("run-evaluations").disabled = evaluationBusy || !evaluationState ||
    evaluationState.runs.some(run => run.status === "running");
  if (!evaluationState) return;
  $("evaluation-config").replaceChildren(...evaluationState.plugins.map(plugin => {
    const details = pluginDetails[plugin.plugin_id];
    const item = node("div", "evaluation-config-row");
    const desc = node("div", "", details?.name || plugin.plugin_id);
    desc.append(node("span", "case-rule", (details?.summary || plugin.plugin_id) + " · v" + plugin.plugin_version));
    const toggle = node("label", "plugin-toggle");
    const checkbox = node("input");
    checkbox.type = "checkbox";
    checkbox.checked = plugin.enabled;
    checkbox.disabled = evaluationBusy;
    checkbox.setAttribute("aria-label", "启用" + (details?.name || plugin.plugin_id));
    checkbox.dataset.pluginId = plugin.plugin_id;
    checkbox.addEventListener("change", () =>
      evaluationAction({ action: "configure", plugin_id: plugin.plugin_id, enabled: checkbox.checked }));
    toggle.append(checkbox, document.createTextNode(plugin.enabled ? "已启用" : "已停用"));
    item.append(desc, toggle);
    return item;
  }));
}

function renderEvaluationReport(report) {
  const download = $("evaluation-download");
  download.hidden = !report || report.status === "running";
  if (!download.hidden) {
    download.href = "/api/evaluations?id=" + encodeURIComponent(report.id);
    download.download = "audit-evaluation-" + report.id + ".json";
  }
  $("evaluation-run-id").textContent = report ? "任务 " + report.id + " · " +
    evaluationStatuses[report.status] + (report.error ? " · " + report.error : "") : "运行公开评估后可查看报告。";
  $("evaluation-reports").replaceChildren(...(report?.reports || []).map(renderPluginReport));
}

function renderPluginReport(report) {
  const details = pluginDetails[report.plugin_id];
  const card = node("article", "evaluation-result");
  card.dataset.pluginId = report.plugin_id;
  card.append(node("h3", "", details?.name || report.plugin_id));
  const disabled = report.errors.some(error => error.code === "plugin_disabled");
  const failed = !disabled && report.errors.length > 0;
  card.append(node("span", "badge " + (failed ? "error" : disabled ? "ambiguous" : "pass"),
    disabled ? "已停用" : failed ? "执行失败" : "已生成报告"));
  addPair(card, "插件调用次数", report.invocation_count);
  for (const [key, label] of Object.entries(details?.metrics || {})) {
    if (!(key in report.metrics)) continue;
    const value = report.metrics[key];
    const formatted = value === null ? "不适用" :
      key.includes("accuracy") || key === "machine_review_rate" ?
        new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 2 }).format(value) : value;
    addPair(card, label, formatted);
  }
  for (const error of report.errors) {
    if (error.code !== "plugin_disabled") {
      card.append(node("p", "", error.code + (error.detail ? " · " + error.detail : "")));
    }
  }
  if (failed) card.append(node("p", "", "可再次运行评估，或停用该插件后运行其余插件。"));
  return card;
}

async function refreshEvaluations() {
  clearTimeout(evaluationPoll);
  const request = ++evaluationRequest;
  try {
    const response = await fetch("/api/evaluations");
    if (!response.ok) throw new Error();
    const state = await response.json();
    if (request !== evaluationRequest) return;
    evaluationState = state;
    if (!state.runs.some(run => run.id === evaluationId)) evaluationId = state.runs[0]?.id || "";
    $("evaluation-history").replaceChildren(...(state.runs.length ? state.runs.map(run =>
      option(run.id, new Date(run.submitted_at).toLocaleString("zh-CN") + " · " + evaluationStatuses[run.status]))
      : [option("", "暂无历史")]));
    $("evaluation-history").value = evaluationId;
    renderPluginSettings();
    $("evaluation-status").textContent = "";
    if (evaluationId) {
      const result = await fetch("/api/evaluations?id=" + encodeURIComponent(evaluationId));
      if (!result.ok) throw new Error();
      const report = await result.json();
      if (request !== evaluationRequest) return;
      renderEvaluationReport(report);
    } else renderEvaluationReport(null);
    if (state.runs.some(run => run.status === "running") && !$("evaluations-view").hidden) {
      evaluationPoll = setTimeout(refreshEvaluations, 650);
    }
  } catch {
    if (request === evaluationRequest) $("evaluation-status").textContent = "暂时无法读取评估状态，可重新打开本页重试。";
  }
}

async function evaluationAction(payload) {
  if (evaluationBusy) return;
  evaluationBusy = true;
  evaluationRequest++;
  clearTimeout(evaluationPoll);
  renderPluginSettings();
  $("evaluation-status").textContent = payload.action === "run" ? "正在启动评估…" : "正在保存插件设置…";
  try {
    const response = await fetch("/api/evaluations", { method: "POST",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    if (!response.ok) throw new Error();
    const result = await response.json();
    if (payload.action === "run") evaluationId = result.id;
    await refreshEvaluations();
  } catch {
    $("evaluation-status").textContent = "操作失败，请重新打开本页确认状态。";
  } finally {
    evaluationBusy = false;
    renderPluginSettings();
  }
}

$("run-evaluations").addEventListener("click", () => evaluationAction({ action: "run" }));
$("evaluation-history").addEventListener("change", event => {
  evaluationId = event.target.value;
  refreshEvaluations();
});
