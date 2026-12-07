"""Review organizer feedback and write an isolated candidate artifact."""

import json
import re
import shutil
import tempfile
import unicodedata
from pathlib import Path

from artifact_hash import digest_obj, path_digest
from contracts import input_errors, read_rows, strict_loads


MATRIX_REVIEW_HINT = (
    "在输出前沿图中每一行从左到右复核单元格，逐一对照对应列标题。"
    "只有确认无标记的完整格才写 0；若某一格斜纹或遮挡，只给那一格写 ?，保持邻格原状。"
)
DATE_UPDATE = "independent_date_bounds"
# Reviewed migration between two specific engine releases.
DATE_ENGINE_RELEASES = ("9e7a691781e2fb3df3d327d2f51e3cc2b350e9f4031364b43126b760507689b5",
                        "2dec68582753865fce0b36ef0551129f9bf616b51ca4011ea92a4b046a08664f")


def validate_feedback(packet, baseline_hash):
    keys = {"schema_version", "feedback_id", "base_artifact_sha256", "items"}
    if not isinstance(packet, dict) or set(packet) != keys or packet["schema_version"] != "1.3.1":
        raise ValueError("invalid_feedback_packet")
    if packet["base_artifact_sha256"] != baseline_hash:
        raise ValueError("feedback_baseline_hash_mismatch")
    if not isinstance(packet["feedback_id"], str) or not packet["feedback_id"].strip():
        raise ValueError("invalid_feedback_id")
    if not isinstance(packet["items"], list):
        raise ValueError("invalid_feedback_items")
    fields = {"packet_id", "audit_unit_id", "teacher_proposal", "teacher_source"}
    packet_ids = set()
    for item in packet["items"]:
        if not isinstance(item, dict) or set(item) != fields or any(
                not isinstance(item[key], str) or not item[key].strip() for key in fields):
            raise ValueError("invalid_feedback_item")
        if item["packet_id"] in packet_ids:
            raise ValueError("duplicate_feedback_packet_id")
        packet_ids.add(item["packet_id"])


def determine_action(task, proposal, rule_text, general, supplement):
    rule = task["rule_id"]
    version = task["rule_version"]
    text = unicodedata.normalize("NFKC", proposal).lower()
    negated = any(phrase in text for phrase in (
        "不能", "不应", "不要", "不得", "不允许", "不等价", "不当作", "不视为",
    ))
    fixed_size = re.search(r"[0-9]+(?:\.[0-9]+)?\s*(?:mm|毫米|cm|厘米)", text)
    if rule == "R060" and fixed_size and not negated and re.search(r"阈值|较小|小于|不超过|以下|界限|分界", text):
        return "reject", "R060 未定义“较小”，反馈中的数值没有规则依据。", rule_text, None
    if rule == "R059" and not negated and re.search(r"优先|覆盖|例外优先", text):
        return "reject", "R059 没有指定同级条款的优先顺序。", rule_text, None
    if rule == "B001" and version in ("3.0", "3.1"):
        date_quote = next((line for line in rule_text.splitlines() if line.startswith("4.")), "")
        if date_quote and re.search(r"(?:到期|截止日?)当天.{0,8}(?:也|即|应|算|判|视为).{0,5}(?:过期|拒绝|不通过)", text) and not negated:
            return "reject", "有效期间包含截止日，到期当天仍可能满足要求。", date_quote, None
        independent = re.search(r"独立|分别|逐端|单独", text)
        partial = re.search(r"遮挡|不可读|读不清", text)
        clear = re.search(r"可读|清晰|读清", text)
        date_failure = re.search(r"已过期|截止日已过|早于起始日|非法日期|日期非法", text)
        conflicting_change = re.search(r"阈值|毫米|编号|型号|作废|一律|均视为|忽略|放宽|跳过", text)
        if date_quote and independent and partial and clear and date_failure and not (negated or conflicting_change):
            return "accept", "独立核验可读的日期端点，另一端遮挡时仍能识别已证实的违规。", date_quote, DATE_UPDATE
        sizes = re.findall(r"(?:阈值|门槛|分界)(?:为|为:|设为|改为|[: ]+)?\s*([0-9]+)\s*(?:mm|毫米)", text)
        threshold = "100" if version == "3.0" else "80"
        if len(sizes) == 1 and sizes[0] != threshold and not negated:
            quote = next((line for line in rule_text.splitlines() if line.startswith("2.")), rule_text)
            return "reject", f"B001 {version} 的附签分界为 {threshold} 毫米。", quote, None
        if not negated and re.search(r"\bo\b|字母o", text) and "0" in text and re.search(r"等价|当作|替代", text):
            quote = next((line for line in general.splitlines() if "O/0" in line), general)
            return "reject", "型号规则明确区分字母 O 和数字 0。", quote, None
    if rule == "R050" and re.search(r"斜纹|遮挡", text):
        if not negated and re.search(r"(?:当作|视为|算作|标作).{0,12}(?:空白|无记录)", text):
            quote = next((line for line in supplement.splitlines() if "斜纹纸贴表示遮挡物" in line), rule_text)
            return "reject", "遮挡格表示不可读，不能当成可见的无记录。", quote, None
    if rule == "R050" and re.search(r"矩阵|组件表", text) and re.search(r"逐格|逐行|行列", text) and re.search(
            r"复核|核对|定位|提取", text):
        return "accept", "采纳逐格复核的识别方法，组件与型号的判断标准沿用原文。", rule_text, MATRIX_REVIEW_HINT
    return "defer", "目前无法将建议落实为可核对且符合原文的修改。", rule_text, None


def save_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def iterate_feedback(base, feedback, inputs, output):
    base, output = Path(base), Path(output)
    baseline_hash = path_digest(base)
    if output.exists() or output.is_symlink():
        raise ValueError("candidate_directory_already_exists")
    if output.resolve().is_relative_to(base.resolve()):
        raise ValueError("candidate_directory_inside_baseline")
    packet = strict_loads(Path(feedback).read_text(encoding="utf-8"))
    validate_feedback(packet, baseline_hash)
    tasks = {}
    for task in read_rows(inputs, False):
        issues = input_errors(task)
        if issues or task["audit_unit_id"] in tasks:
            raise ValueError(f"invalid_repair_inputs: {issues or 'duplicate_audit_unit_id'}")
        tasks[task["audit_unit_id"]] = task
    policy_path = base / "engine/policy.json"
    policy = strict_loads(policy_path.read_text(encoding="utf-8"))
    decisions = []
    changes = {}
    hints = dict(policy.get("rule_prompt_hints", {}))
    for item in packet["items"]:
        task = tasks.get(item["audit_unit_id"])
        if task is None:
            decisions.append(dict(item, decision="defer", reason="反馈单元不在提供的反馈集里。",
                                  rule_citations=[], material_refs=[]))
            continue
        key = task["rule_id"] + "@" + task["rule_version"]
        rule_text = policy["rules"].get(key)
        action, reason, quote, hint = determine_action(
            task, item["teacher_proposal"], rule_text, policy.get("general", ""), policy.get("supplement", "")
        ) if rule_text else ("defer", "基线未构建任务指定的规则版本。", "", None)
        if hint == DATE_UPDATE:
            installed = path_digest(base / "engine/b001_engine.py")
            if installed == DATE_ENGINE_RELEASES[1]:
                action, reason, hint = "defer", "当前引擎已包含独立日期核验，无需重复升级。", None
            elif installed != DATE_ENGINE_RELEASES[0] or path_digest(Path(__file__).with_name("b001_engine.py")) != DATE_ENGINE_RELEASES[1]:
                action, reason, hint = "defer", "该引擎版本没有经过验证的日期升级路径。", None
            else:
                changes.update({name: DATE_UPDATE for name in policy["rules"] if name.startswith("B001@")})
            hint = None
        elif hint is not None and key not in policy.get("advanced", {}):
            action, reason, hint = "defer", "基线未启用对应的组件表提取能力。", None
        if hint is not None and hints.get(key) == hint:
            action, reason, hint = "defer", "候选已包含该复核提示，本条没有可独立应用的修改。", None
        if hint is not None:
            hints[key] = changes[key] = hint
        citations = [{"rule_version_key": key, "quote": quote,
                      "source": "单条规则" if quote in rule_text else "总则或补充说明"}] if quote else []
        decisions.append(dict(item, decision=action, reason=reason, rule_version_key=key,
                              rule_citations=citations,
                              material_refs=[{k: m[k] for k in ("material_id", "page_index")}
                                             for m in task["materials"]]))

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".candidate-") as workspace:
        staged = Path(workspace) / "artifact"
        shutil.copytree(base, staged, copy_function=shutil.copyfile)
        if path_digest(staged) != baseline_hash:
            raise ValueError("baseline_changed_during_copy")
        candidate_versions = {}
        if changes:
            if DATE_UPDATE in changes.values():
                shutil.copyfile(Path(__file__).with_name("b001_engine.py"), staged / "engine/b001_engine.py")
            candidate_id = "candidate-" + digest_obj({"parent": baseline_hash, "changes": changes})[:16]
            candidate_versions = dict.fromkeys(changes, candidate_id)
            policy["rule_prompt_hints"] = hints
            policy["rule_artifact_versions"] = {**policy.get("rule_artifact_versions", {}), **candidate_versions}
            save_json(staged / "engine/policy.json", policy)
            manifest_path = staged / "artifact_manifest.json"
            manifest = strict_loads(manifest_path.read_text(encoding="utf-8"))
            engine_hash = path_digest(staged / "engine")
            for entry in manifest["entries"]:
                key = entry["rule_id"] + "@" + entry["rule_version"]
                if key in candidate_versions:
                    entry["artifact_version"] = candidate_versions[key]
                if entry["path"] == "engine":
                    entry["sha256"] = engine_hash
            save_json(manifest_path, manifest)
        save_json(staged / "iteration_report.json", {
            "schema_version": "1.3.1",
            "feedback_id": packet["feedback_id"],
            "action": "changed" if changes else "no_change",
            "base_artifact_sha256": baseline_hash,
            "candidate_rule_versions": candidate_versions,
            "decisions": decisions,
        })
        staged.rename(output)
