"""Public validation and activation for the archived R050 iteration."""

import hashlib
import json
import os
import shutil
import threading
import uuid
from argparse import Namespace

import app
from artifact_hash import path_digest
from contracts import read_rows
from quality import gate
from rule_build import atomic_write
from workbench_jobs import now


RULE_KEY = "R050@3.0"


class VersionControl:
    rule_key = RULE_KEY
    needs_model = True

    def __init__(self, directory, demo, public, audits, media, ledger_artifacts):
        self.directory = directory
        self.demo = demo
        self.public = public
        self.media = media
        self.ledger_artifacts = ledger_artifacts
        self.lock = threading.Lock()
        self.file = directory / "state.json"
        self.state = {"active": None, "validation": None, "history": []}
        selected = [audit for audit in audits if self.applies(audit["task"])]
        self.audits = {audit["task"]["audit_unit_id"]: audit for audit in selected}
        if self.file.is_file():
            self.state = json.loads(self.file.read_text(encoding="utf-8"))

    def mark_interrupted(self):
        previous = self.state["validation"]
        if previous and previous["status"] == "running":
            self.save({**self.state, "validation": {**previous, "status": "interrupted", "finished_at": now()}})

    def save(self, state):
        atomic_write(self.file, json.dumps(state, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8"))
        self.state = state

    def applies(self, task):
        return task["rule_id"] + "@" + task["rule_version"] == self.rule_key

    def describe(self, role):
        root = self.demo / role
        manifest = json.loads((root / "artifact_manifest.json").read_text(encoding="utf-8"))
        entry = next((entry for entry in manifest["entries"]
                      if entry["rule_id"] + "@" + entry["rule_version"] == self.rule_key), None)
        engine_hash = path_digest(root / "engine")
        _, _, _, version = app.RuleArtifacts(root).load(self.rule_key)
        if not entry or entry["path"] != "engine" or entry["sha256"] != engine_hash or entry["artifact_version"] != version:
            raise ValueError("version_manifest_mismatch")
        return {"source": role, "artifact_version": version, "artifact_sha256": path_digest(root),
                "engine_sha256": engine_hash}

    def versions(self):
        baseline = self.frozen_baseline()
        candidate = self.describe("candidate")
        report = json.loads((self.demo / "candidate/iteration_report.json").read_text(encoding="utf-8"))
        if (report["base_artifact_sha256"] != baseline["artifact_sha256"]
                or report["candidate_rule_versions"].get(self.rule_key) != candidate["artifact_version"]):
            raise ValueError("candidate_lineage_mismatch")
        return baseline, candidate

    def frozen_baseline(self):
        baseline = self.describe("baseline")
        archived_hashes = {audit["run"]["artifact_sha256"] for audit in self.audits.values()}
        if archived_hashes != {baseline["artifact_sha256"]}:
            raise ValueError("frozen_baseline_hash_mismatch")
        return baseline

    def selection(self, task):
        if self.applies(task):
            with self.lock:
                return self.state["active"]
        return None

    def artifact_path(self, selection):
        role = selection["source"]
        if role not in {"candidate", "baseline"} or self.describe(role) != selection:
            raise ValueError("selected_artifact_hash_mismatch")
        return self.demo / role

    def eligible(self, validation, baseline, candidate):
        return bool(validation and validation["status"] == "completed" and validation["promotion_eligible"]
                    and validation["baseline"] == baseline and validation["candidate"] == candidate)

    def snapshot(self):
        with self.lock:
            state = self.state
        baseline, candidate, issue = None, None, None
        try:
            baseline = self.frozen_baseline()
            _, candidate = self.versions()
        except (OSError, ValueError, KeyError) as error:
            issue = str(error)[:300]
        try:
            catalog = app.RuleArtifacts(self.ledger_artifacts)
            entry = catalog.entries.get(self.rule_key)
            ledger = {"artifact_version": entry["artifact_version"], "engine_sha256": entry["sha256"]} if entry else None
        except (OSError, ValueError):
            ledger = None
        return {**state, "rule": self.rule_key, "baseline": baseline, "candidate": candidate, "ledger": ledger,
                "issue": issue, "can_activate": bool(candidate and self.eligible(state["validation"], baseline, candidate))}

    def switch(self, action):
        with self.lock:
            validation = self.state["validation"]
            target = None
            if action == "activate":
                baseline, target = self.versions()
                if not self.eligible(validation, baseline, target):
                    raise ValueError("candidate_validation_required")
            elif action == "rollback":
                target = self.frozen_baseline()
            current = self.state["active"]
            if target == current:
                return
            event = {"id": uuid.uuid4().hex, "action": action, "previous": current, "selected": target,
                     "time": now(), "validation_id": validation["id"] if action == "activate" else None}
            self.save({**self.state, "active": target, "history": [event, *self.state["history"]]})

    def validation_size(self):
        return len(self.audits)

    def start_validation(self):
        with self.lock:
            if self.state["validation"] and self.state["validation"]["status"] == "running":
                return self.state["validation"]
            if self.needs_model and not os.environ.get("OPENAI_API_KEY", "").strip():
                raise ValueError("missing_api_key")
            baseline, candidate = self.versions()
            validation = {"id": uuid.uuid4().hex, "status": "running", "submitted_at": now(),
                          "baseline": baseline, "candidate": candidate, "done": 0, "total": self.validation_size()}
            self.save({**self.state, "validation": validation})
            threading.Thread(target=self.validate, args=(validation,), name="candidate-validation", daemon=True).start()
            return validation

    def validate(self, validation):
        try:
            results = self.run_public_gate(validation)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            results = {"status": "failed", "error": str(error)[:300], "promotion_eligible": False}
        with self.lock:
            record = {**self.state["validation"], **results, "finished_at": now()}
            self.save({**self.state, "validation": record})

    def run_public_gate(self, validation):
        baseline, candidate = validation["baseline"], validation["candidate"]
        artifact = self.artifact_path(candidate)
        directory = self.directory / "validations" / validation["id"]
        repair_uids = {row["audit_unit_id"] for row in read_rows(self.demo / "repair/tasks.jsonl", False)}
        outputs = {"baseline_repair": [], "baseline_protected": [], "candidate_repair": [], "candidate_protected": []}
        tasks = {"repair": [], "protected": []}
        for index, (uid, audit) in enumerate(self.audits.items(), start=1):
            run = audit["run"]
            if run["artifact_sha256"] != baseline["artifact_sha256"] or not run["predictions_hash_verified"]:
                raise ValueError("baseline_predictions_not_bound_to_frozen_artifact")
            group = "repair" if uid in repair_uids else "protected"
            task = {**audit["task"], "materials": [
                {k: v for k, v in material.items() if k != "url"} for material in audit["task"]["materials"]
            ]}
            case_dir = directory / uid
            for material_index, material in enumerate(task["materials"]):
                destination = case_dir / material["relative_path"]
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.media[f"{uid}/{material_index}"], destination)
            input_file, output_file = case_dir / "input.jsonl", case_dir / "prediction.jsonl"
            app.jl(input_file, [task])
            app.infer(Namespace(input=input_file, artifacts=artifact, out=output_file))
            tasks[group].append(task)
            outputs["baseline_" + group].append(audit["prediction"])
            outputs["candidate_" + group].extend(read_rows(output_file, False))
            with self.lock:
                current = {**self.state["validation"], "done": index}
                self.save({**self.state, "validation": current})

        if (baseline, candidate) != self.versions():
            raise ValueError("version_changed_during_validation")
        # Public references enter the scoring stage after inference completes.
        references = read_rows(self.public / "references/audit_gold.jsonl", False)
        by_id = {row["audit_unit_id"]: row for row in references}
        refs = {group: [by_id[task["audit_unit_id"]] for task in group_tasks] for group, group_tasks in tasks.items()}
        verdict = gate(refs["repair"], tasks["repair"], refs["protected"], tasks["protected"], outputs,
                       {"baseline": {self.rule_key: baseline["artifact_version"]},
                        "candidate": {self.rule_key: candidate["artifact_version"]}})
        atomic_write(directory / "gate.json", json.dumps({"validation": validation, "verdict": verdict},
                                                          ensure_ascii=False, indent=2).encode("utf-8"))
        details = {}
        for group, states in verdict["sets"].items():
            details[group] = {"units": states["baseline"]["all"], "baseline_correct": states["baseline"]["correct"],
                              "candidate_correct": states["candidate"]["correct"], "new_errors": states["new_error_ids"]}
        candidate_outputs = outputs["candidate_repair"] + outputs["candidate_protected"]
        errors = [{"audit_unit_id": row["audit_unit_id"], "error_code": row.get("error_code")}
                  for row in candidate_outputs if row.get("execution_status") == "error"]
        return {"status": "completed", "promotion_eligible": verdict["promotion_eligible"],
                "comparison_inputs_valid": verdict["comparison_inputs_valid"], "sets": details,
                "new_execution_failures": verdict["new_execution_failure_ids"], "errors": errors}


class DateVersionControl(VersionControl):
    rule_key = "B001@3.1"
    needs_model = False

    def frozen_baseline(self):
        baseline = self.describe("baseline")
        proof = json.loads((self.demo / "regression.json").read_text(encoding="utf-8"))
        if baseline["artifact_sha256"] != proof["baseline"]:
            raise ValueError("date_baseline_hash_mismatch")
        return baseline

    def snapshot(self):
        state = super().snapshot()
        root = self.ledger_artifacts
        _, _, _, version = app.RuleArtifacts(root).load(self.rule_key)
        state["ledger"] = {"artifact_version":version, "engine_sha256":path_digest(root/"engine")}
        if state["candidate"]:
            report = json.loads((self.demo/"candidate/iteration_report.json").read_text(encoding="utf-8"))
            state["decisions"] = report["decisions"]
        return state

    def validation_size(self):
        from date_review import DATE_CHECKS
        return len(DATE_CHECKS)

    def run_public_gate(self, validation):
        from date_review import compare
        baseline, candidate = self.versions()
        if (baseline, candidate) != (validation["baseline"], validation["candidate"]):
            raise ValueError("date_artifact_changed")
        verdict, cases = compare(self.artifact_path(baseline), self.artifact_path(candidate))
        if (baseline, candidate) != self.versions():
            raise ValueError("date_artifact_changed")
        sets = {name: {"units": part["baseline"]["all"], "baseline_correct": part["baseline"]["correct"],
                       "candidate_correct": part["candidate"]["correct"], "new_errors": part["new_error_ids"]}
                for name, part in verdict["sets"].items()}
        return {"status":"completed", "done":len(cases), "promotion_eligible":verdict["promotion_eligible"],
                "sets":sets, "cases":cases, "comparison_inputs_valid":verdict["comparison_inputs_valid"],
                "new_execution_failures":verdict["new_execution_failure_ids"]}
