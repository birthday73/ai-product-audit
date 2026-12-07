"""Persistent local plugin settings and evaluation reports."""

import json
import threading
import uuid

from contracts import read_rows
from plugin_runner import METADATA, read_registry, run_plugin
from rule_build import atomic_write
from workbench_comparison import archived_b001_predictions
from workbench_jobs import now


class WorkbenchEvaluations:
    def __init__(self, directory, root, public, tasks, archived):
        self.directory = directory
        self.root = root
        self.public = public
        self.tasks = tasks
        self.archived = archived
        self.lock = threading.Lock()
        self.settings = directory / "settings.json"
        self.overrides = json.loads(self.settings.read_text(encoding="utf-8")) if self.settings.is_file() else {}
        self.active = None
        self.runs = {}
        for path in (directory / "runs").glob("*.json"):
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["status"] == "running":
                record = {**record, "status": "interrupted", "finished_at": now()}
                self.save_run(record)
            else:
                self.runs[record["id"]] = record

    @staticmethod
    def write(path, value):
        atomic_write(path, json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8"))

    def save_run(self, record):
        self.write(self.directory / "runs" / (record["id"] + ".json"), record)
        self.runs[record["id"]] = record

    def registry(self):
        with self.lock:
            return self.configured_registry()

    def configured_registry(self):
        registry = read_registry()
        return {key: {**value, "enabled": self.overrides.get(key, value["enabled"])}
                for key, value in registry.items()}

    def configure(self, plugin_id, enabled):
        with self.lock:
            if plugin_id not in read_registry() or type(enabled) is not bool:
                raise ValueError("invalid_plugin_setting")
            overrides = {**self.overrides, plugin_id: enabled}
            self.write(self.settings, overrides)
            self.overrides = overrides

    def snapshot(self):
        with self.lock:
            config = self.configured_registry()
            runs = sorted(self.runs.values(), key=lambda row: row["submitted_at"], reverse=True)
            return {
                "plugins": [{key: entry[key] for key in (*METADATA, "enabled")} for entry in config.values()],
                "runs": [{key: row[key] for key in ("id", "status", "submitted_at")} for row in runs],
            }

    def report(self, run_id):
        with self.lock:
            return self.runs.get(run_id)

    def start(self):
        with self.lock:
            if self.active:
                return self.active
            registry = self.configured_registry()
            record = {"id": uuid.uuid4().hex, "status": "running", "submitted_at": now(),
                      "enabled": {key: item["enabled"] for key, item in registry.items()}, "reports": []}
            self.save_run(record)
            self.active = record
            threading.Thread(target=self.evaluate, args=(record, registry), name="workbench-evaluation", daemon=True).start()
            return record

    def evaluate(self, record, registry):
        reports = []
        try:
            refs = read_rows(self.public / "references/audit_gold.jsonl", missing_ok=False)
            ids = {ref["audit_unit_id"] for ref in refs}
            inputs = [self.tasks[uid] for uid in sorted(ids)]
            predictions = [self.archived[uid] for uid in sorted(ids)]
            for key in registry:
                if key == "version_comparison" and registry[key]["enabled"]:
                    try:
                        before, after = archived_b001_predictions(self.root)
                        comparison_refs = [ref for ref in refs if ref["rule_id"] == "B001"]
                        result = self.run(key, [self.tasks[ref["audit_unit_id"]] for ref in comparison_refs],
                                          [{"run": "baseline", "predictions": before},
                                           {"run": "candidate", "predictions": after}], comparison_refs, registry)
                    except (OSError, ValueError, KeyError) as error:
                        result = {**{field: registry[key][field] for field in METADATA}, "metrics": {},
                                  "diagnostics": [], "errors": [{"code": "comparison_inputs_unavailable",
                                                                 "detail": str(error)[:300]}],
                                  "invocation_count": 0}
                else:
                    result = self.run(key, inputs, predictions, refs, registry)
                reports.append(result)
            record = {**record, "status": "completed", "reports": reports}
        except (OSError, ValueError, KeyError) as error:
            record = {**record, "status": "failed", "reports": reports, "error": str(error)[:300]}
        with self.lock:
            try:
                self.save_run({**record, "finished_at": now()})
            except OSError:
                self.runs[record["id"]] = {**record, "status": "failed", "error": "evaluation_report_write_failed"}
            finally:
                self.active = None

    @staticmethod
    def run(plugin_id, inputs, outputs, references, registry):
        return run_plugin(plugin_id, inputs, outputs, references,
                          {"schema_version": "1.3.1", "purpose": "public_development"},
                          timeout=10, registry=registry)
