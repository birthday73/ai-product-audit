"use strict";

const versionNames = { baseline: "冻结基线", candidate: "候选产物", ledger: "台账产物" };
let versionState;
let versionPoll;
let versionRequest = 0;
let versionBusy = false;

function renderVersion(id, descriptor, fallback) {
  const element = $(id);
  element.replaceChildren();
  if (!descriptor) {
    element.append(node("p", "", fallback));
    return;
  }
  addPair(element, "版本", descriptor.artifact_version);
  if (descriptor.artifact_sha256) addPair(element, "产物目录 SHA256", descriptor.artifact_sha256, "hash");
  addPair(element, "引擎 SHA256", descriptor.engine_sha256, "hash");
}

function renderValidation(validation) {
  const element = $("validation-result");
  element.replaceChildren();
  if (!validation) return element.append(node("p", "", "运行验证后可查看是否满足激活条件。"));
  const status = { running: "验证中", completed: validation.promotion_eligible ? "通过，可激活" : "未通过",
    interrupted: "验证中断，请重新运行", failed: "验证失败" }[validation.status];
  element.append(node("p", "", status + " · 已完成 " + validation.done + " / " + validation.total +
    " 条 · 验证 ID " + validation.id));
  if (validation.sets) {
    for (const [group, summary] of Object.entries(validation.sets)) {
      const name = group === "repair" ? "反馈样例" : "保护样例";
      element.append(node("p", "", name + "联合正确 " + summary.baseline_correct + "/" + summary.units +
        " → " + summary.candidate_correct + "/" + summary.units + " · 新增错误 " + summary.new_errors.length));
    }
  }
  if (validation.error) element.append(node("p", "", validation.error));
  for (const item of validation.cases || []) {
    const detail = node("details", "");
    detail.append(node("summary", "", item.name + " · " + item.baseline + " → " + item.candidate));
    detail.append(node("p", "", "旧版依据：" + item.baseline_reason), node("p", "", "候选依据：" + item.candidate_reason));
    element.append(detail);
  }
  for (const error of validation.errors || []) {
    element.append(node("p", "", error.audit_unit_id + " · " + error.error_code));
  }
}

function renderVersionState() {
  const { active, baseline, candidate, ledger, validation, history, can_activate: canActivate } = versionState;
  $("version-content").hidden = false;
  const dates = versionState.rule === "B001@3.1";
  $("version-rule").disabled = versionBusy;
  $("version-scope").textContent = versionState.rule + " · 当前使用" +
    (dates && !active ? "默认提交产物" : versionNames[active?.source || "ledger"]);
  $("validation-scope").textContent = dates ? "离线核验已提取的日期事实 · 2 条反馈与 7 条保护样例" :
    "在线识图 · 1 条公开反馈样例与 7 条公开保护样例";
  $("use-ledger").textContent = dates ? "恢复默认提交产物" : "切回台账产物";
  $("version-feedback").replaceChildren(...(versionState.decisions || []).map(item => {
    const details = node("details", "");
    details.append(node("summary", "", ({accept:"已采纳", reject:"已拒绝", defer:"待澄清"})[item.decision] + " · " + item.teacher_proposal),
      node("p", "", item.reason), ...item.rule_citations.map(citation => node("p", "", citation.quote)));
    return details;
  }));
  renderVersion("version-active", active || ledger, "台账产物尚未构建");
  renderVersion("version-baseline", baseline, "冻结基线不可用");
  renderVersion("version-candidate", candidate, "候选产物不可用");
  $("validate-version").disabled = versionBusy || !candidate || validation?.status === "running";
  $("activate-version").disabled = versionBusy || !canActivate || active?.source === "candidate";
  $("rollback-version").disabled = versionBusy || !baseline || active?.source !== "candidate";
  $("use-ledger").disabled = versionBusy || !active || !ledger;
  renderValidation(validation);
  const actions = { activate: "激活候选", rollback: "回滚到基线", default: "切回台账产物" };
  $("version-history").replaceChildren(...history.map(event => {
    const item = node("p", "version-history-item", actions[event.action] + " · " +
      new Date(event.time).toLocaleString("zh-CN") + " · " + event.id);
    if (event.selected) item.append(node("span", "case-rule", event.selected.artifact_version +
      " · " + event.selected.artifact_sha256));
    return item;
  }));
  if (!history.length) $("version-history").append(node("p", "", "暂无切换记录。"));
}

async function refreshVersions() {
  clearTimeout(versionPoll);
  const request = ++versionRequest;
  try {
    const response = await fetch("/api/artifact-versions?rule=" + encodeURIComponent($("version-rule").value));
    if (!response.ok) throw new Error();
    const state = await response.json();
    if (request !== versionRequest) return;
    versionState = state;
    renderVersionState();
    $("version-status").textContent = state.issue || "";
    if (state.validation?.status === "running" && !$("versions-view").hidden) {
      versionPoll = setTimeout(refreshVersions, 1200);
    }
  } catch {
    if (request === versionRequest) $("version-status").textContent = "暂时无法读取版本状态，请重新打开本页。";
  }
}

async function versionAction(action) {
  if (versionBusy) return;
  versionBusy = true;
  versionRequest++;
  clearTimeout(versionPoll);
  renderVersionState();
  try {
    const response = await fetch("/api/artifact-versions", { method: "POST",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action, rule: versionState.rule }) });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    await refreshVersions();
  } catch (error) {
    const messages = { missing_api_key: "请在启动工作台的 PowerShell 中配置同济 API Key 后重启。",
      candidate_validation_required: "候选需通过当前版本的公开验证后才能激活。" };
    $("version-status").textContent = messages[error.message] || "操作失败，请重新打开本页确认状态。";
  } finally {
    versionBusy = false;
    renderVersionState();
  }
}

$("validate-version").addEventListener("click", () => versionAction("validate"));
$("version-rule").addEventListener("change", () => {
  $("version-content").hidden = true;
  refreshVersions();
});
$("activate-version").addEventListener("click", () => versionAction("activate"));
$("rollback-version").addEventListener("click", () => versionAction("rollback"));
$("use-ledger").addEventListener("click", () => versionAction("default"));
