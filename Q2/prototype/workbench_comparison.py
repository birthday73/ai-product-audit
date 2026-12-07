"""Compare public audit runs and export the same evaluated snapshot."""

import csv
import io

from contracts import read_rows
from plugin_runner import run_plugin


def archived_b001_predictions(root):
    return tuple(read_rows(root / "results" / batch / "predictions.jsonl", missing_ok=False)
                 for batch in ("b001-full-before-carrier-fix", "b001-full-baseline"))


def compare_audits(mode, tasks, archived, references, root, jobs, *, registry=None):
    if mode == "b001":
        before, after = archived_b001_predictions(root)
        ids = {row["audit_unit_id"] for row in before} | {row["audit_unit_id"] for row in after}
        latest = {}
    else:
        latest = jobs.latest_terminal()
        ids = latest.keys() & archived.keys()
        before = [archived[uid] for uid in ids]
        after = [latest[uid]["prediction"] for uid in ids if latest[uid].get("prediction")]

    scope = [row for row in references if row["audit_unit_id"] in ids]
    if len(scope) != len(ids):
        raise ValueError("comparison_reference_missing")
    scope_tasks = [tasks[row["audit_unit_id"]] for row in scope]
    report = run_plugin(
        "version_comparison", scope_tasks,
        [{"run": "baseline", "predictions": before}, {"run": "candidate", "predictions": after}],
        scope, {"schema_version": "1.3.1", "purpose": "public_development"}, timeout=10, registry=registry,
    )
    if report["errors"]:
        return {"errors": report["errors"]}
    baseline = {row["audit_unit_id"]: row for row in before}
    candidate = {row["audit_unit_id"]: row for row in after}
    rows = []
    for entry, ref in zip(report["diagnostics"], scope, strict=True):
        uid = entry["audit_unit_id"]
        old = baseline.get(uid, {})
        new = candidate.get(uid, {})
        job = latest.get(uid, {})
        rows.append({
            **entry, "case_name": ref.get("case_name", uid),
            "baseline_applicability": old.get("applicability"),
            "candidate_applicability": new.get("applicability"),
            "baseline_artifact_version": old.get("artifact_version"),
            "candidate_artifact_version": new.get("artifact_version"),
            "baseline_trace_id": old.get("trace_id"),
            "candidate_trace_id": new.get("trace_id"),
            "baseline_reason": old.get("reason"),
            "candidate_reason": new.get("reason") or job.get("error"),
            "candidate_job_id": job.get("id"),
            "candidate_available": bool(new),
        })
    counts = report["metrics"]
    summary = {"units": len(scope), **counts}
    return {"mode": mode, "summary": summary, "rows": rows, "csv": export_comparison(rows, summary, mode)}


def export_comparison(rows, summary, mode):
    stream = io.StringIO(newline="")
    fields = ("audit_unit_id", "case_name", "rule_id", "rule_version", "change", "baseline", "candidate",
              "baseline_applicability", "candidate_applicability", "baseline_artifact_version",
              "candidate_artifact_version", "baseline_trace_id", "candidate_trace_id", "candidate_job_id",
              "baseline_reason", "candidate_reason")
    writer = csv.writer(stream)
    writer.writerow(("comparison", *fields, *summary))
    for row in rows:
        writer.writerow((mode, *(csv_cell(row[field]) for field in fields), *summary.values()))
    return stream.getvalue()


def csv_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value
