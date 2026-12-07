"""Evaluation adapters for the organizer's 1.3.1 protocol."""

import json
import re
import unicodedata
from collections import Counter

from contracts import bbox_ok, integer, iou, nonempty
from quality import index_inputs, metric


SCHEMA = "1.3.1"
VERSION = "1.0.0"


def report(plugin_id, metrics, diagnostics):
    return {"plugin_id": plugin_id, "plugin_version": VERSION,
            "input_schema_version": SCHEMA, "metrics": metrics,
            "diagnostics": diagnostics, "errors": []}


def conclusion(inputs, outputs, references, context):
    quality = metric(references, outputs, inputs, context.get("artifact_versions"))
    keys = ("all", "correct", "invalid", "missing", "error", "extraneous",
            "unidentified_invalid_records", "pass", "reject", "ambiguous",
            "accuracy", "machine_review_rate", "machine_accuracy", "applicability_accuracy",
            "label_only_accuracy", "correct_decisive_coverage", "quality")
    correct = set(quality["correct_ids"])
    diagnostics = [
        {"audit_unit_id": uid, "outcome": outcome, "correct": uid in correct,
         "issues": quality["issues"].get(uid, [])}
        for uid, outcome in quality["outcomes"].items()
    ]
    if not quality["all"]:
        diagnostics.append({"code": "empty_evaluation_set"})
    elif quality["machine_accuracy"] is None:
        diagnostics.append({"code": "no_legal_decisive_outputs"})
    return report("conclusion_quality", {key: quality[key] for key in keys}, diagnostics)


def normalize_fact(value):
    value = unicodedata.normalize("NFKC", value).strip()
    value = value.removesuffix("(坐标不可用,引用整页)").rstrip()
    return re.sub(r"\s*:\s*", ":", value)


def known_by_page(references):
    known = {}
    for ref in references:
        uid = ref.get("audit_unit_id")
        for entry in ref.get("evidence", []):
            key = uid, entry["material_id"], entry["page_index"]
            facts = known.setdefault(key, [])
            facts.extend(
                (normalize_fact(item["text"]), item.get("bbox"))
                for item in entry.get("visible_facts", [])
                if item.get("readable", True) is True and nonempty(item.get("text"))
                and "{MASK}" not in item["text"]
            )
            cells = (entry.get("shape") or {}).get("matrix_cells", {})
            for cell in cells.values():
                state = cell.get("value") if cell.get("status") == "value" else "单元格遮挡"
                if state in ("有记录", "无记录", "单元格遮挡"):
                    text = f'组件表：{cell["component_id"]} → {cell["model"]}（{state}）'
                    facts.append((normalize_fact(text), cell.get("bbox")))
    return known


def content_status(claim, facts):
    if not facts:
        return None, "reference_has_no_visible_fact", None
    target = normalize_fact(claim["fact"])
    matching_boxes = [box for text, box in facts if text == target]
    if matching_boxes:
        alignment = None
        if "bbox" in claim and all(bbox_ok(box) for box in matching_boxes):
            alignment = max(iou(claim["bbox"], box) for box in matching_boxes)
            if alignment == 0:
                return False, "bbox_disjoint_from_reference_fact", alignment
        return True, "visible_fact_matches", alignment
    field, separator, value = target.partition(":")
    candidates = [text.partition(":")[2] for text, _ in facts if text.startswith(field + ":")]
    if field == "组件表":
        pair = value.partition("(")[0]
        candidates = [text for text in candidates if text.partition("(")[0] == pair]
    if separator and candidates:
        return False, "field_value_conflicts_with_reference", None
    return None, "claim_not_covered_by_reference_facts", None


def evidence(inputs, outputs, references, _context):
    by_id = index_inputs(inputs)
    known = known_by_page(references)
    diagnostics = []
    counts = Counter()
    for prediction in outputs:
        uid = prediction.get("audit_unit_id") if isinstance(prediction, dict) else None
        task = by_id.get(uid) if isinstance(uid, str) else None
        if task is None:
            diagnostics.append({"audit_unit_id": uid, "issues": ["unknown_audit_unit"]})
            counts["unknown_audit_unit"] += 1
            continue
        claims = prediction.get("evidence")
        if not isinstance(claims, list) or len(claims) > 1000:
            diagnostics.append({"audit_unit_id": uid, "issues": ["invalid_evidence_array"]})
            counts["invalid_reference_count"] += 1
            continue
        pages = {(item["material_id"], item["page_index"]): item["relative_path"]
                 for item in task["materials"]}
        seen = set()
        for number, claim in enumerate(claims):
            item = {"audit_unit_id": uid, "evidence_index": number, "grounded": None}
            issues = []
            if not isinstance(claim, dict):
                issues.append("invalid_evidence_fields")
            else:
                required = {"material_id", "page_index", "fact"}
                if not required <= set(claim) or set(claim) - required - {"bbox", "rule_quote"}:
                    issues.append("invalid_evidence_fields")
                mid, page = claim.get("material_id"), claim.get("page_index")
                item.update(material_id=mid, page_index=page, bbox=claim.get("bbox"), fact=claim.get("fact"))
                if not nonempty(mid, 128) or not integer(page):
                    issues.append("invalid_evidence_identifier_or_page")
                elif (mid, page) not in pages:
                    issues.append("evidence_material_page_not_in_input")
                else:
                    item["relative_path"] = pages[mid, page]
                if "bbox" in claim and not bbox_ok(claim["bbox"]):
                    issues.append("invalid_bbox")
                if not nonempty(claim.get("fact")):
                    issues.append("blank_evidence_fact")
                if "rule_quote" in claim and not nonempty(claim["rule_quote"]):
                    issues.append("blank_rule_quote")
                signature = json.dumps(claim, sort_keys=True, ensure_ascii=False)
                if signature in seen:
                    issues.append("duplicate_evidence")
                seen.add(signature)
            item["issues"] = issues
            item["valid_reference"] = not issues
            if issues:
                counts["invalid_reference_count"] += 1
            else:
                counts["valid_structure_count"] += 1
                grounded, reason, alignment = content_status(claim, known.get((uid, mid, page), ()))
                item.update(grounded=grounded, content_reason=reason, bbox_iou=alignment)
                counts[{True: "grounded_count", False: "unsupported_count", None: "unverified_count"}[grounded]] += 1
            diagnostics.append(item)
    keys = ("valid_structure_count", "invalid_reference_count", "grounded_count",
            "unsupported_count", "unverified_count", "unknown_audit_unit")
    return report("evidence_grounding", {key: counts[key] for key in keys}, diagnostics)


def compare(inputs, outputs, references, context):
    if any(not isinstance(row, dict) or set(row) != {"run", "predictions"}
           or not isinstance(row["predictions"], list) for row in outputs):
        raise ValueError("comparison_requires_baseline_and_candidate_records")
    runs = {row["run"]: row["predictions"] for row in outputs}
    if len(outputs) != 2 or set(runs) != {"baseline", "candidate"}:
        raise ValueError("comparison_requires_baseline_and_candidate_records")
    versions = context.get("artifact_versions", {})
    before = metric(references, runs["baseline"], inputs, versions.get("baseline"))
    after = metric(references, runs["candidate"], inputs, versions.get("candidate"))
    old, new = set(before["correct_ids"]), set(after["correct_ids"])
    repaired, regressions = new - old, old - new
    unchanged = set(before["outcomes"]) - repaired - regressions
    diagnostics = []
    for ref in references:
        unit = ref["audit_unit_id"]
        change = "repaired" if unit in repaired else "new_error" if unit in regressions else "unchanged"
        diagnostics.append({"audit_unit_id": unit, "rule_id": ref["rule_id"], "rule_version": ref["rule_version"],
                            "change": change, "baseline": before["outcomes"][unit],
                            "candidate": after["outcomes"][unit]})
    result = report("version_comparison", {
        "repaired": len(repaired), "new_errors": len(regressions), "unchanged": len(unchanged),
        "baseline_accuracy": before["accuracy"], "candidate_accuracy": after["accuracy"],
    }, diagnostics)
    result["groups"] = {name: sorted(values) for name, values in (
        ("repaired", repaired), ("new_errors", regressions), ("unchanged", unchanged)
    )}
    return result
