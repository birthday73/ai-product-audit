"use strict";

const $ = (id) => document.getElementById(id);
const labels = { pass: "通过", reject: "不通过", ambiguous: "待确认", error: "执行错误" };
const applications = { applicable: "规则适用", not_applicable: "规则不适用", unknown: "适用性待确认" };
const roles = { package_photos: "包装实拍", tag_photos: "附签实拍", certificate_pages: "证明文件" };
const metadataLabels = { market: "市场", category: "商品类别", power_mode: "供电方式",
  declared_model: "申报型号", package_longest_edge_mm: "包装最长边（mm）", material_context: "材料上下文",
  scenario: "场景申报", review_date: "审核基准日期" };
let data;
let filtered = [];
let active;
let selectedEvidence = -1;
let selectedMaterial = 0;
let tab = "rule";
let jobs = [];
let selectedRun = "";
let followRun = "";
let jobTimer;
let visit = 0;
let historyRequest = 0;
let submitting = false;
const requestIds = new Map();
const jobLabels = { queued: "排队中", running: "正在审核", completed: "已完成", failed: "执行失败" };

function currentResult() {
  const job = jobs.find(item => item.id === selectedRun);
  return job?.prediction ? job : active;
}

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function resultLabel(prediction) {
  return prediction.execution_status === "error" ? "error" : prediction.label;
}

function badge(value) {
  return node("span", "badge " + value, labels[value] || value);
}

function option(value, label) {
  const item = node("option", "", label);
  item.value = value;
  return item;
}

function setVersions() {
  const versions = [...new Set(data.rules.filter(rule => !$("rule-filter").value ||
    rule.rule_id === $("rule-filter").value).map(rule => rule.version))].sort();
  const old = $("version-filter").value;
  $("version-filter").replaceChildren(option("", "全部版本"), ...versions.map(v => option(v, "v" + v)));
  if (versions.includes(old)) $("version-filter").value = old;
}

function applyFilters() {
  const rule = $("rule-filter").value;
  const version = $("version-filter").value;
  const label = $("label-filter").value;
  const query = $("search").value.trim().toLowerCase();
  filtered = data.audits.filter(audit => {
    const task = audit.task;
    const prediction = audit.prediction;
    const searchable = [task.audit_unit_id, task.sample_id, prediction.reason,
      ...prediction.evidence.map(claim => claim.fact)].join(" ").toLowerCase();
    return (!rule || task.rule_id === rule) && (!version || task.rule_version === version) &&
      (!label || resultLabel(prediction) === label) && (!query || searchable.includes(query));
  });
  $("count-all").textContent = filtered.length;
  for (const label of ["pass", "reject", "ambiguous"]) {
    $("count-" + label).textContent = filtered.filter(audit => resultLabel(audit.prediction) === label).length;
  }
  $("queue-count").textContent = filtered.length + " 条";
  $("empty").hidden = filtered.length > 0;
  $("workspace").hidden = filtered.length === 0;
  if (filtered.length) {
    active = filtered.find(audit => audit.task.audit_unit_id === active?.task.audit_unit_id) || filtered[0];
    selectAudit(active);
  } else {
    active = undefined;
    visit++;
    clearTimeout(jobTimer);
    $("audit-list").replaceChildren();
  }
}

function renderQueue() {
  $("audit-list").replaceChildren(...filtered.map(audit => {
    const { task, prediction } = audit;
    const selected = task.audit_unit_id === active.task.audit_unit_id;
    const button = node("button", "audit-row" + (selected ? " selected" : ""));
    button.setAttribute("aria-pressed", String(selected));
    button.dataset.auditId = task.audit_unit_id;
    const top = node("span", "row-top");
    top.append(node("span", "row-rule", task.rule_id + " · v" + task.rule_version), badge(resultLabel(prediction)));
    const brief = prediction.evidence[0]?.fact || prediction.reason;
    button.append(top, node("span", "row-title", brief), node("span", "row-id", task.audit_unit_id.slice(0, 19) + "…"));
    button.addEventListener("click", () => selectAudit(audit));
    return button;
  }));
}

function selectAudit(audit, openRun = "") {
  visit++;
  clearTimeout(jobTimer);
  active = audit;
  jobs = [];
  selectedRun = "";
  followRun = openRun;
  submitting = false;
  const { task } = audit;
  $("rule-badge").textContent = task.rule_id + " · v" + task.rule_version;
  $("material-select").replaceChildren(...task.materials.map((material, index) =>
    option(String(index), (roles[material.role] || material.role) + " · 材料 " + (index + 1) + " · 第 " + material.page_index + " 页")));
  renderQueue();
  renderJobControls();
  renderResult();
  refreshJobs(visit);
}

function renderResult() {
  selectedEvidence = -1;
  selectedMaterial = 0;
  const { prediction } = currentResult();
  $("decision-label").replaceChildren(badge(resultLabel(prediction)));
  $("applicability").textContent = applications[prediction.applicability] || "执行失败";
  $("reason").textContent = prediction.reason;
  $("reason-code").textContent = prediction.reason_code;
  $("material-select").selectedIndex = 0;
  renderEvidence();
  renderTab();
  if (prediction.evidence.length) selectClaim(0);
  else renderImage();
}

function renderEvidence() {
  const { evidence } = currentResult().prediction;
  $("evidence-count").textContent = evidence.length + " 条";
  const buttons = evidence.map((claim, index) => {
    const button = node("button", "evidence-card" + (selectedEvidence === index ? " selected" : ""));
    button.setAttribute("aria-pressed", String(selectedEvidence === index));
    button.append(document.createTextNode(claim.fact));
    button.append(node("small", "", "源页 " + claim.page_index + " · " +
      (claim.bbox ? "点击定位区域" : "引用整页")));
    button.addEventListener("click", () => selectClaim(index));
    return button;
  });
  $("evidence-list").replaceChildren(...(buttons.length ? buttons : [node("p", "image-caption", "本次结论没有图像证据引用。")]));
}

function selectClaim(index) {
  selectedEvidence = index;
  const claim = currentResult().prediction.evidence[index];
  selectedMaterial = active.task.materials.findIndex(material =>
    material.material_id === claim.material_id && material.page_index === claim.page_index);
  if (selectedMaterial < 0) {
    $("image-caption").textContent = "该引用的材料或页码未在任务中找到。";
    $("bbox").hidden = true;
    return;
  }
  $("material-select").value = String(selectedMaterial);
  renderEvidence();
  renderImage();
}

function renderImage() {
  const material = active.task.materials[selectedMaterial];
  const image = $("source-image");
  const claim = currentResult().prediction.evidence[selectedEvidence];
  $("image-error").hidden = true;
  image.hidden = false;
  image.alt = (roles[material.role] || material.role) + "，源页 " + material.page_index;
  image.src = material.url;
  $("open-image").href = material.url;
  $("page-number").textContent = "源页 " + material.page_index;
  const samePage = claim?.material_id === material.material_id && claim?.page_index === material.page_index;
  const box = samePage && claim.bbox;
  $("bbox").hidden = !box;
  if (box) {
    Object.assign($("bbox").style, { left: box[0] * 100 + "%", top: box[1] * 100 + "%",
      width: (box[2] - box[0]) * 100 + "%", height: (box[3] - box[1]) * 100 + "%" });
  }
  $("image-caption").textContent = material.material_id + " · " + (box ? "绿色框标出当前引用区域" : "当前引用整页，无可用区域坐标");
}

function addPair(container, label, value, className = "") {
  const pair = node("dl", "kv");
  pair.append(node("dt", "", label), node("dd", className,
    typeof value === "object" ? JSON.stringify(value, null, 2) : String(value ?? "未记录")));
  container.append(pair);
}

function renderTab() {
  document.querySelectorAll("[data-tab]").forEach(button =>
    button.setAttribute("aria-selected", String(button.dataset.tab === tab)));
  const content = $("tab-content");
  content.setAttribute("aria-labelledby", "tab-" + tab);
  content.replaceChildren();
  const { task } = active;
  const { prediction, run } = currentResult();
  if (tab === "rule") {
    const rule = data.rules.find(rule => rule.rule_id === task.rule_id && rule.version === task.rule_version);
    content.append(node("h3", "rule-title", rule?.title || "规则原文暂不可用"),
      node("div", "rule-text", rule?.rule_text || "当前规则版本未在本地规则库中找到。"));
  } else if (tab === "meta") {
    addPair(content, "审核基准日期", task.review_date);
    Object.entries(task.metadata).forEach(([key, value]) => addPair(content, metadataLabels[key] || key, value));
  } else {
    addPair(content, "审核单元 ID", task.audit_unit_id, "hash");
    addPair(content, "样本 ID", task.sample_id, "hash");
    addPair(content, selectedRun ? "重新审核任务 ID" : "真实运行批次", run.batch);
    addPair(content, "执行产物版本", prediction.artifact_version);
    if (run.artifact_source) addPair(content, "产物来源",
      { candidate: "激活的候选产物", baseline: "冻结基线", ledger: "默认产物" }[run.artifact_source]);
    addPair(content, "运行轨迹 ID", prediction.trace_id, "hash");
    addPair(content, "耗时", Math.round(prediction.latency_ms) + " ms");
    addPair(content, "模型成本", prediction.cost_units ?? "本次运行未计量");
    addPair(content, "归档预测 SHA256", run.predictions_sha256, "hash");
    addPair(content, "归档预测文件校验", run.predictions_hash_verified ? "与归档摘要一致" : "与归档摘要不一致，请检查文件");
    addPair(content, "归档产物目录 SHA256", run.artifact_sha256, "hash");
    addPair(content, "Manifest 中的引擎 SHA256", run.engine?.sha256, "hash");
  }
}

function jobMessage(code) {
  if (code === "missing_api_key" || code === "api_key_not_configured") {
    return "此样例需要视觉模型。请在启动工作台的 PowerShell 中配置 API Key 后重启。";
  }
  if (code === "job_storage_unavailable") return "暂时无法保存任务，请检查项目目录后重试。";
  if (code?.startsWith("model_http_")) return "模型接口返回 HTTP " + code.slice("model_http_".length);
  return code || "审核执行失败";
}

function showJobStatus(message, error = false) {
  const status = $("job-status");
  status.textContent = message;
  status.hidden = !message;
  status.dataset.error = String(error);
}

function renderJobControls() {
  const runs = jobs.filter(job => job.prediction);
  $("audit-run").replaceChildren(option("", "原归档结果"), ...runs.map(job =>
    option(job.id, new Date(job.finished_at).toLocaleString("zh-CN") + " · " + jobLabels[job.status])));
  $("audit-run").value = selectedRun;
  const latest = jobs[0];
  const pending = jobs.find(job => job.status === "queued" || job.status === "running");
  $("rerun").disabled = submitting || Boolean(pending);
  $("rerun").textContent = pending ? jobLabels[pending.status] : latest?.status === "failed" ? "重试审核" : "重新审核";
  const statusJob = pending || latest;
  if (!statusJob) return showJobStatus("");
  let message = jobLabels[statusJob.status] + " · " + statusJob.id.slice(0, 8);
  if (statusJob.recovered) message += " · 已从中断恢复";
  if (statusJob.error) message += "。 " + jobMessage(statusJob.error);
  showJobStatus(message, statusJob.status === "failed");
}

async function refreshJobs(currentVisit) {
  const uid = active.task.audit_unit_id;
  const request = ++historyRequest;
  try {
    const response = await fetch("/api/audit-jobs?audit_unit_id=" + encodeURIComponent(uid));
    if (!response.ok) throw new Error("history_unavailable");
    const history = await response.json();
    if (currentVisit !== visit || request !== historyRequest) return;
    jobs = history.jobs;
    const followed = jobs.find(job => job.id === followRun);
    if (followed && (followed.status === "completed" || followed.status === "failed")) {
      followRun = "";
      if (followed.prediction) {
        selectedRun = followed.id;
        renderResult();
      }
    }
    renderJobControls();
    if (jobs.some(job => job.status === "queued" || job.status === "running")) {
      jobTimer = setTimeout(() => refreshJobs(currentVisit), 1000);
    }
  } catch {
    if (currentVisit !== visit || request !== historyRequest) return;
    showJobStatus("暂时无法读取任务状态，正在重新连接。", true);
    jobTimer = setTimeout(() => refreshJobs(currentVisit), 2000);
  }
}

async function rerun() {
  const currentVisit = visit;
  const uid = active.task.audit_unit_id;
  const requestId = requestIds.get(uid) || crypto.randomUUID();
  requestIds.set(uid, requestId);
  clearTimeout(jobTimer);
  submitting = true;
  renderJobControls();
  showJobStatus("正在提交审核任务…");
  try {
    const response = await fetch("/api/audit-jobs", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ audit_unit_id: uid, request_id: requestId }) });
    const job = await response.json();
    if (response.ok || response.status < 500) requestIds.delete(uid);
    if (currentVisit !== visit) return;
    submitting = false;
    if (!response.ok) {
      renderJobControls();
      return showJobStatus(jobMessage(job.error), true);
    }
    followRun = job.id;
    jobs = [job, ...jobs.filter(item => item.id !== job.id)];
    renderJobControls();
    await refreshJobs(currentVisit);
  } catch {
    if (currentVisit !== visit) return;
    submitting = false;
    renderJobControls();
    showJobStatus("提交状态无法确认。再次点击会检查是否已有任务。", true);
  }
}

function reset() {
  $("rule-filter").value = "";
  setVersions();
  $("version-filter").value = "";
  $("label-filter").value = "";
  $("search").value = "";
  applyFilters();
}

const comparisonLabels = { repaired: "已修复", new_error: "新增错误", unchanged: "正确状态未变" };
const comparisonBadges = { repaired: "pass", new_error: "reject", unchanged: "" };
let comparison;
let comparisonRequest = 0;

function showView(view) {
  const names = { audit: "审核工作台", compare: "结果对比", rules: "规则管理", versions: "产物版本", evaluations: "评估插件" };
  $("breadcrumb").textContent = "商品合规 / " + names[view];
  $("mobile-view").value = view;
  for (const page of Object.keys(names)) {
    $(page + "-view").hidden = page !== view;
    const button = $("nav-" + page);
    button.classList.toggle("nav-current", view === page);
    button.setAttribute("aria-pressed", String(view === page));
  }
  if (view === "compare") loadComparison();
  if (view === "rules") refreshRules();
  if (view === "versions") refreshVersions();
  if (view === "evaluations") refreshEvaluations();
}

function comparisonPrediction(outcome, applicability, reason) {
  const cell = node("td");
  const outcomeLabel = { ...labels, invalid: "输出无效", missing: "无预测结果" };
  cell.append(node("span", "badge " + outcome, outcomeLabel[outcome] || outcome));
  if (applicability) cell.append(node("span", "case-rule", applications[applicability]));
  if (reason) {
    const details = node("details", "comparison-detail");
    details.append(node("summary", "", "查看理由"), node("p", "", reason));
    cell.append(details);
  }
  return cell;
}

function openComparisonEvidence(row) {
  const audit = data.audits.find(item => item.task.audit_unit_id === row.audit_unit_id);
  if (!audit) return;
  showView("audit");
  reset();
  selectAudit(audit, row.candidate_job_id || "");
  document.querySelector('[aria-label="材料证据"]').scrollIntoView({ block: "start" });
}

function renderComparisonRows() {
  const change = $("compare-filter").value;
  const rows = comparison.rows.filter(row => !change || row.change === change);
  $("comparison-filter-empty").hidden = rows.length > 0;
  $("compare-rows").replaceChildren(...rows.map(row => {
    const result = node("tr");
    const sample = node("td", "", row.case_name);
    sample.append(node("span", "case-rule", row.rule_id + " · v" + row.rule_version));
    const delta = node("td");
    delta.append(node("span", "badge " + comparisonBadges[row.change], comparisonLabels[row.change]));
    const evidence = node("td");
    if (row.candidate_available) {
      const open = node("button", "table-link", "查看候选结果");
      open.addEventListener("click", () => openComparisonEvidence(row));
      evidence.append(open);
    } else {
      evidence.textContent = "候选未生成证据";
    }
    result.append(sample, comparisonPrediction(row.baseline, row.baseline_applicability, row.baseline_reason),
      comparisonPrediction(row.candidate, row.candidate_applicability, row.candidate_reason), delta, evidence);
    return result;
  }));
}

async function loadComparison() {
  const request = ++comparisonRequest;
  const mode = $("compare-mode").value;
  $("comparison-report").hidden = true;
  $("export-comparison").disabled = true;
  $("comparison-scope").textContent = mode === "b001"
    ? "以公开参考结论和适用性评估 B001 修复前后两次归档。"
    : "每个样例取最近一次已结束的重新审核，与该样例的原归档对比。";
  $("comparison-status").textContent = "正在计算对比结果…";
  try {
    const response = await fetch("/api/audit-comparison?mode=" + mode);
    const report = await response.json();
    if (request !== comparisonRequest) return;
    if (!response.ok) throw new Error(report.errors?.[0]?.code || report.error);
    comparison = report;
    const counts = comparison.summary;
    if (!counts.units) {
      $("comparison-status").textContent = "暂无已结束的重新审核任务。完成一次重新审核后，在这里刷新。";
      return;
    }
    $("comparison-status").textContent = "";
    $("compare-count").textContent = counts.units;
    $("compare-repaired").textContent = counts.repaired;
    $("compare-regression").textContent = counts.new_errors;
    $("compare-unchanged").textContent = counts.unchanged;
    const percent = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 2 });
    $("compare-accuracy").textContent = "联合正确率 · 基线 " + percent.format(counts.baseline_accuracy) +
      " → 候选 " + percent.format(counts.candidate_accuracy);
    renderComparisonRows();
    $("comparison-report").hidden = false;
    $("export-comparison").disabled = false;
  } catch (error) {
    if (request !== comparisonRequest) return;
    $("comparison-status").textContent = error.message === "plugin_disabled"
      ? "版本对比插件已停用。可在「评估插件」中启用后刷新。"
      : "对比失败，刷新后可重试。" + (error.message ? " " + error.message : "");
  }
}

function exportComparison() {
  const blob = new Blob(["\uFEFF", comparison.csv], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = node("a");
  link.href = url;
  link.download = "audit-comparison-" + comparison.mode + ".csv";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function init() {
  try {
    const response = await fetch("/api/workspace");
    if (!response.ok) throw new Error("HTTP " + response.status);
    data = await response.json();
    const rules = [...new Set(data.rules.map(rule => rule.rule_id))].sort();
    $("rule-filter").append(...rules.map(rule => option(rule, rule)));
    setVersions();
    $("total-count").textContent = data.audits.length;
    $("source-note").textContent = data.source;
    $("status").hidden = true;
    // Open on the first complete B001 audit for a useful first view.
    active = data.audits.find(audit => audit.task.rule_id === "B001" &&
      audit.task.rule_version === "3.0" && audit.prediction.label === "pass" &&
      audit.prediction.evidence.some(claim => claim.bbox));
    applyFilters();
  } catch (error) {
    $("status").textContent = "加载失败，请确认归档文件存在后刷新页面。" + error.message;
  }
}

$("rule-filter").addEventListener("change", () => { setVersions(); applyFilters(); });
$("version-filter").addEventListener("change", applyFilters);
$("label-filter").addEventListener("change", applyFilters);
$("search").addEventListener("input", applyFilters);
$("reset").addEventListener("click", reset);
$("empty-reset").addEventListener("click", reset);
$("nav-audit").addEventListener("click", () => showView("audit"));
$("nav-compare").addEventListener("click", () => showView("compare"));
$("nav-rules").addEventListener("click", () => showView("rules"));
$("nav-versions").addEventListener("click", () => showView("versions"));
$("nav-evaluations").addEventListener("click", () => showView("evaluations"));
$("mobile-view").addEventListener("change", event => showView(event.target.value));
$("compare-mode").addEventListener("change", () => {
  $("compare-filter").value = "";
  loadComparison();
});
$("refresh-comparison").addEventListener("click", loadComparison);
$("compare-filter").addEventListener("change", renderComparisonRows);
$("export-comparison").addEventListener("click", exportComparison);
$("rerun").addEventListener("click", rerun);
$("audit-run").addEventListener("change", () => {
  selectedRun = $("audit-run").value;
  followRun = "";
  renderResult();
});
$("material-select").addEventListener("change", () => {
  selectedMaterial = Number($("material-select").value);
  selectedEvidence = -1;
  renderEvidence();
  renderImage();
});
$("source-image").addEventListener("error", () => {
  $("source-image").hidden = true;
  $("bbox").hidden = true;
  $("image-error").hidden = false;
});
document.querySelectorAll("[data-tab]").forEach(button =>
  button.addEventListener("click", () => { tab = button.dataset.tab; renderTab(); }));
init();
