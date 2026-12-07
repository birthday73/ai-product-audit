"use strict";

const buildStatus = { awaiting_import: "待导入", pending: "待构建", built: "已构建", error: "构建失败" };
const buildBadge = { awaiting_import: "", pending: "ambiguous", built: "pass", error: "error" };
const operationStatus = { queued: "排队中", running: "运行中", completed: "已结束", failed: "执行失败", interrupted: "运行中断" };
let rulesSnapshot;
let rulePoll;
let ruleRequest = 0;
let submittingRule = false;

function rulesBusy() {
  const status = rulesSnapshot?.operation?.status;
  return submittingRule || status === "queued" || status === "running";
}

function renderRuleControls() {
  for (const id of ["import-default", "import-file", "build-all"]) {
    $(id).disabled = !rulesSnapshot || rulesBusy() || (id === "build-all" && !rulesSnapshot.imported);
  }
}

function renderRuleRows() {
  if (!rulesSnapshot) return;
  const status = $("rule-filter-status").value;
  const query = $("rule-search").value.trim().toLowerCase();
  const rows = rulesSnapshot.rules.filter(row => (!status || row.build_status === status) &&
    (row.rule_id + " " + (row.title || "")).toLowerCase().includes(query));
  $("rule-empty").hidden = rows.length > 0;
  $("rule-rows").replaceChildren(...rows.map(rule => {
    const row = node("tr");
    row.dataset.ruleId = rule.rule_id;
    const name = node("td", "", rule.rule_id);
    if (rule.title) name.append(node("span", "case-rule", rule.title));
    const status = node("td");
    status.append(node("span", "badge " + (buildBadge[rule.build_status] || ""), buildStatus[rule.build_status]));
    const product = node("td", "artifact-id");
    if (rule.artifact_version) {
      const details = node("details", "rule-build-details");
      details.append(node("summary", "", rule.artifact_version));
      addPair(details, "产物位置", rule.artifact_path);
      addPair(details, "引擎 SHA256", rule.artifact_sha256, "hash");
      addPair(details, "构建事件 ID", rule.event_id);
      product.append(details);
    } else if (rule.error_code) {
      product.textContent = rule.error_code;
      product.append(node("span", "case-rule", rule.error));
    } else {
      product.textContent = "—";
    }
    const action = node("td");
    if (rule.build_status !== "awaiting_import") {
      const button = node("button", "table-link build-rule", rule.build_status === "error" ? "重试" : "构建");
      button.setAttribute("aria-label", "构建 " + rule.rule_id);
      button.disabled = rulesBusy();
      button.addEventListener("click", () => submitRules({ action: "build", rule_id: rule.rule_id }));
      action.append(button);
    }
    row.append(name, node("td", "", rule.rule_version || "—"), status, product, action);
    return row;
  }));
}

function renderImportReport(report) {
  const panel = $("rule-import-report");
  panel.hidden = !report;
  if (!report) return;
  $("rule-import-summary").textContent = "最近一次导入 · 新增或更新 " + report.changed +
    " · 已存在 " + report.unchanged + " · 异常 " + report.errors.length;
  $("rule-import-errors").replaceChildren(...report.errors.map(error => {
    const row = node("tr");
    row.append(...[error.line, error.rule_id || "—", error.error_code, error.event_id]
      .map(value => node("td", "", value)));
    return row;
  }));
  panel.querySelector("table").hidden = report.errors.length === 0;
}

function renderOperation(job) {
  $("rule-operation").hidden = !job;
  if (!job) return;
  const title = job.action === "import" ? "规则导入" : job.rule_id ? "构建 " + job.rule_id : "批量构建";
  $("operation-title").textContent = title + " · " + operationStatus[job.status];
  const details = ["任务 " + job.id];
  if (job.process_id) details.push("进程 " + job.process_id);
  if (job.report && job.action === "build") {
    const report = job.report;
    details.push("批次 " + report.batch_id, "新建 " + report.built, "恢复 " + report.recovered,
      "复用 " + report.reused, "失败 " + report.error, "待导入 " + report.awaiting_import);
  }
  if (job.error) details.push(job.error);
  $("operation-meta").textContent = details.join(" · ");
}

function renderRules() {
  $("rule-coverage").textContent = "已导入 " + rulesSnapshot.imported + " / " + rulesSnapshot.rules.length + " 条进阶规则";
  for (const [status, count] of Object.entries(rulesSnapshot.counts)) {
    $("rule-count-" + status).textContent = count;
  }
  $("rules-content").hidden = false;
  renderRuleControls();
  renderOperation(rulesSnapshot.operation);
  renderImportReport(rulesSnapshot.last_import);
  renderRuleRows();
}

async function refreshRules() {
  clearTimeout(rulePoll);
  const request = ++ruleRequest;
  try {
    const response = await fetch("/api/rule-operations");
    const result = await response.json();
    if (request !== ruleRequest) return;
    if (!response.ok) throw new Error(result.error);
    const wasImporting = rulesSnapshot?.operation?.action === "import" && rulesBusy();
    rulesSnapshot = result;
    renderRules();
    if (wasImporting && result.operation?.status === "completed" && result.last_import?.errors.length) {
      $("rule-import-report").open = true;
    }
    $("rule-status").textContent = "";
    if (rulesBusy() && !$("rules-view").hidden) rulePoll = setTimeout(refreshRules, 600);
  } catch {
    if (request !== ruleRequest) return;
    $("rule-status").textContent = "暂时无法读取规则台账，请刷新重试。";
  }
}

async function submitRules(payload, file = null) {
  if (!rulesSnapshot || rulesBusy()) return;
  const errors = { rule_operation_busy: "已有规则任务运行中，请刷新查看。",
    invalid_rule_request_size: "文件为空或超过 64 MB。", rule_storage_unavailable: "无法保存任务，请检查项目目录。" };
  submittingRule = true;
  clearTimeout(rulePoll);
  ruleRequest++;
  renderRuleControls();
  renderRuleRows();
  $("rule-status").textContent = "正在提交任务…";
  try {
    const response = await fetch(file ? "/api/rule-import-file" : "/api/rule-operations", {
      method: "POST", headers: { "Content-Type": file ? "application/octet-stream" : "application/json" },
      body: file || JSON.stringify(payload),
    });
    const result = await response.json();
    if (!response.ok) {
      $("rule-status").textContent = errors[result.error] || "提交失败，请刷新后重试。";
      return;
    }
    rulesSnapshot.operation = result;
    submittingRule = false;
    await refreshRules();
    if (result.action === "import" && rulesSnapshot.last_import?.errors.length) $("rule-import-report").open = true;
  } catch {
    $("rule-status").textContent = "无法确认提交结果。请刷新查看任务状态。";
  } finally {
    submittingRule = false;
    renderRuleControls();
    renderRuleRows();
  }
}

$("refresh-rules").addEventListener("click", refreshRules);
$("import-default").addEventListener("click", () => submitRules({ action: "import" }));
$("import-file").addEventListener("click", () => $("rule-upload").click());
$("rule-upload").addEventListener("change", event => {
  const file = event.target.files[0];
  if (file) submitRules(null, file);
  event.target.value = "";
});
$("build-all").addEventListener("click", () => submitRules({ action: "build" }));
$("rule-filter-status").addEventListener("change", renderRuleRows);
$("rule-search").addEventListener("input", renderRuleRows);
renderRuleControls();
