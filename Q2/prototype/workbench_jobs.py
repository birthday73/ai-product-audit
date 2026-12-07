"""Run archived audit tasks again using the current local rule artifacts."""

import hashlib
import json
import os
import shutil
import sqlite3
import threading
import uuid
from argparse import Namespace
from datetime import datetime, timezone
from queue import Queue

import app
from artifact_hash import path_digest
from contracts import input_errors, prediction_errors, read_rows
from rule_build import atomic_write


PENDING = {"queued", "running"}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class AuditJobs:
    def __init__(self, tasks, materials, directory, base_artifacts, advanced_artifacts, versions=None):
        self.tasks = {task["audit_unit_id"]: task for task in tasks}
        self.materials = materials
        self.directory = directory
        self.base_artifacts = base_artifacts
        self.advanced_artifacts = advanced_artifacts
        self.versions = versions
        self.lock = threading.Lock()
        self.pending = Queue()
        self.records = {}
        directory.mkdir(parents=True, exist_ok=True)
        # One worker owns the job directory, even if a second server uses another port.
        self.owner = sqlite3.connect(directory / "worker.sqlite3", timeout=0, isolation_level=None)
        try:
            self.owner.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            self.owner.close()
            raise RuntimeError("审核任务目录已被占用，请先关闭另一工作台。") from error
        for path in sorted(directory.glob("*/job.json")):
            record = json.loads(path.read_text(encoding="utf-8"))
            self.records[record["id"]] = record
        for record in sorted(self.records.values(), key=lambda row: (row["submitted_at"], row["id"])):
            if record["status"] in PENDING:
                self.save({**record, "status": "queued", "recovered": record["status"] == "running" or record["recovered"]})
                self.pending.put(record["id"])
        threading.Thread(target=self.worker, name="audit-jobs", daemon=True).start()

    def save(self, record):
        path = self.directory / record["id"] / "job.json"
        atomic_write(path, json.dumps(record, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8"))
        self.records[record["id"]] = record

    def for_audit(self, uid):
        records = (row for row in self.records.values() if row["audit_unit_id"] == uid)
        return sorted(records, key=lambda row: (row["submitted_at"], row["id"]), reverse=True)

    def public(self, record):
        return {key: value for key, value in record.items() if key != "request_ids"}

    def history(self, uid):
        with self.lock:
            return [self.public(row) for row in self.for_audit(uid)]

    def latest_terminal(self):
        with self.lock:
            records = (row for row in self.records.values() if row["status"] not in PENDING)
            return {row["audit_unit_id"]: self.public(row)
                    for row in sorted(records, key=lambda row: (row["submitted_at"], row["id"]))}

    def requires_model(self, uid):
        return app.b001_applicability(self.tasks[uid]) is None

    def submit(self, uid, request_id):
        with self.lock:
            records = self.for_audit(uid)
            repeated = next((row for row in records if request_id in row["request_ids"]), None)
            if repeated:
                return self.public(repeated)
            existing = next((row for row in records if row["status"] in PENDING), None)
            if existing:
                updated = {**existing, "request_ids": [*existing["request_ids"], request_id]}
                self.save(updated)
                return self.public(updated)
            if self.requires_model(uid) and not os.environ.get("OPENAI_API_KEY", "").strip():
                raise ValueError("missing_api_key")
            record = {"id": uuid.uuid4().hex, "audit_unit_id": uid, "request_ids": [request_id],
                      "status": "queued", "submitted_at": now(), "recovered": False}
            if self.versions:
                task = self.tasks[uid]
                control = self.versions.get(task["rule_id"] + "@" + task["rule_version"])
                record["artifact_selection"] = control.selection(task) if control else None
            self.save(record)
            self.pending.put(record["id"])
            return self.public(record)

    def worker(self):
        while True:
            job_id = self.pending.get()
            try:
                self.run(job_id)
            finally:
                self.pending.task_done()

    def run(self, job_id):
        with self.lock:
            record = self.records[job_id]
            self.save({**record, "status": "running", "started_at": now()})
        try:
            result = self.infer(record)
        except Exception as error:
            if isinstance(error, (OSError, ValueError, RuntimeError)):
                detail = str(error)[:250]
            else:
                detail = type(error).__name__
            result = {"status": "failed", "error": detail or "audit_execution_failed"}
        with self.lock:
            self.save({**self.records[job_id], **result, "finished_at": now()})

    def infer(self, record):
        uid = record["audit_unit_id"]
        task = self.tasks[uid]
        if input_errors(task):
            raise ValueError("invalid_audit_input")
        if self.requires_model(uid) and not os.environ.get("OPENAI_API_KEY", "").strip():
            raise RuntimeError("missing_api_key")
        artifacts = self.base_artifacts if task["rule_id"] == "B001" else self.advanced_artifacts
        selection = record.get("artifact_selection")
        if selection:
            artifacts = self.versions[task["rule_id"] + "@" + task["rule_version"]].artifact_path(selection)
        key = task["rule_id"] + "@" + task["rule_version"]
        catalog = app.RuleArtifacts(artifacts)
        entry = catalog.entries.get(key)
        if catalog.single:
            engine = artifacts / "engine"
        elif entry is None:
            raise ValueError("rule_artifact_not_built")
        else:
            engine = artifacts / entry["path"]
        artifact_hash = path_digest(artifacts)
        if selection and artifact_hash != selection["artifact_sha256"]:
            raise ValueError("selected_artifact_hash_mismatch")
        engine_hash = path_digest(engine)
        _, _, _, version = catalog.load(key)

        directory = self.directory / record["id"]
        for index, material in enumerate(task["materials"]):
            target = directory / material["relative_path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.materials[f"{uid}/{index}"], target)
        input_file = directory / "input.jsonl"
        output_file = directory / "prediction.jsonl"
        app.jl(input_file, [task])
        app.infer(Namespace(input=input_file, artifacts=artifacts, out=output_file))
        predictions = read_rows(output_file, missing_ok=False)
        if len(predictions) != 1 or prediction_errors(predictions[0], task, version):
            raise ValueError("invalid_audit_prediction")
        if path_digest(artifacts) != artifact_hash:
            raise ValueError("artifact_changed_during_audit")
        prediction = predictions[0]
        provenance = {"batch": record["id"], "artifact_sha256": artifact_hash,
                      "artifact_source": selection["source"] if selection else "ledger",
                      "predictions_sha256": hashlib.sha256(output_file.read_bytes()).hexdigest(),
                      "predictions_hash_verified": True, "engine": {"sha256": engine_hash}}
        result = {"status": "completed", "prediction": prediction, "run": provenance}
        if prediction["execution_status"] == "error":
            result.update(status="failed", error=prediction["error_code"])
        return result
