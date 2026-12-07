"""Reproduce the B001 date migration against frozen, synthetic observations."""

import json
from pathlib import Path
from time import monotonic

import app
from artifact_hash import path_digest
from quality import gate
from test_b001_engine import DATE_CHECKS, date_case


ROOT = Path(__file__).resolve().parent
DEMO = ROOT / "results/date-iteration"
KEY = "B001@3.1"


def checks():
    for index, (name, group, start, end, expected, extra) in enumerate(DATE_CHECKS):
        task, observations = date_case("3.1", start, end, extra)
        task.update(audit_unit_id=f"date-check-{index+1}", sample_id=f"date-material-{index+1}")
        for material in task["materials"]:
            material["relative_path"] = task["sample_id"] + "/" + material["relative_path"]
        yield name, group, task, observations, expected


def compare(baseline, candidate):
    catalogs = {name: app.RuleArtifacts(path) for name, path in (("baseline", baseline), ("candidate", candidate))}
    outputs, versions, cases = {}, {}, []
    tasks = {"repair": [], "protected": []}
    refs = {"repair": [], "protected": []}
    for name, group, task, observations, expected in checks():
        keys = {key: task[key] for key in ("audit_unit_id", "rule_id", "rule_version")}
        tasks[group].append(task)
        refs[group].append({**keys, "label": expected, "applicability": "applicable"})
        row = {"name": name, "group": group, "expected": expected}
        for role, catalog in catalogs.items():
            _, engine, _, version = catalog.load(KEY)
            started = monotonic()
            result = engine.decide(task, observations)
            prediction = dict(keys, **result, execution_status="completed", trace_id=task["audit_unit_id"]+"-"+role,
                              latency_ms=(monotonic()-started)*1000, cost_units=None, artifact_version=version)
            versions[role] = {KEY: version}
            outputs.setdefault(role+"_"+group, []).append(prediction)
            row[role] = result["label"]
            row[role+"_reason"] = result["reason"]
        cases.append(row)
    verdict = gate(refs["repair"], tasks["repair"], refs["protected"], tasks["protected"], outputs, versions)
    return verdict, cases


def prepare():
    from iteration import iterate_feedback
    from tempfile import TemporaryDirectory
    import shutil

    legacy = ROOT / "results/iteration-demo/baseline"
    legacy_policy = json.loads((legacy / "engine/policy.json").read_text(encoding="utf-8"))
    rule = next(r for r in app.rows(ROOT / "rules.jsonl") if r["rule_id"] == "B001" and r["version"] == "3.1")
    DEMO.parent.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=DEMO.parent) as tmp:
        work = Path(tmp) / "demo"
        base = work / "baseline"
        policy = app.build_policy([rule], legacy_policy, {}, artifact_version="date-baseline")
        app.write_build_artifact(base, [rule], policy)
        for name in ("b001_engine.py", "advanced_engine.py"):
            shutil.copyfile(legacy / "engine" / name, base / "engine" / name)
        manifest = json.loads((base / "artifact_manifest.json").read_text(encoding="utf-8"))
        manifest["entries"][0]["sha256"] = path_digest(base / "engine")
        app.write(base / "artifact_manifest.json", manifest)
        repair = [task for _, group, task, _, _ in checks() if group == "repair"]
        inputs = work / "repair/tasks.jsonl"
        app.jl(inputs, repair)
        # The demo ships the rendered repair materials with the frozen synthetic fixtures.
        for task in repair:
            for material in task["materials"]:
                relative = material["relative_path"]
                dest = inputs.parent / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / "samples/challenge-check/dates" / relative, dest)
        items = [{"packet_id": str(i+1), "audit_unit_id": repair[i]["audit_unit_id"],
                  "teacher_source": "合成案例自测", "teacher_proposal": proposal}
                 for i, proposal in enumerate(("独立核验可读日期，另一端遮挡时仍应识别已过期或非法日期。",
                                              "建议到期当天也判为过期。"))]
        feedback = work / "feedback.json"
        app.write(feedback, {"schema_version":"1.3.1", "feedback_id":"b001-date-review",
                             "base_artifact_sha256":path_digest(base), "items":items})
        iterate_feedback(base, feedback, inputs, work / "candidate")
        report = json.loads((work/"candidate/iteration_report.json").read_text(encoding="utf-8"))
        verdict, cases = compare(base, work / "candidate")
        if ([item["decision"] for item in report["decisions"]] != ["accept","reject"]
                or not verdict["promotion_eligible"] or any(c["candidate"] != c["expected"] for c in cases)):
            raise ValueError("date_migration_regression")
        app.write(work/"regression.json", {"mode":"synthetic_observations", "baseline":path_digest(base),
                                           "candidate":path_digest(work/"candidate"), "cases":cases})
        if DEMO.exists():
            if path_digest(DEMO) != path_digest(work):
                raise ValueError("existing_date_demo_differs")
        else:
            work.rename(DEMO)


if __name__ == "__main__":
    prepare()
