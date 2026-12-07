"""Rule ledger and build processes used by the local workbench."""

import json
import sqlite3
import subprocess
import sys
import threading
import uuid
from contextlib import closing

from rule_build import DEFAULT_RULES, ROOT, RULE_IDS, atomic_write
from workbench_jobs import now


class RuleOperations:
    def __init__(self, workspace):
        self.workspace = workspace.resolve()
        self.directory = self.workspace / ".workbench"
        self.lock = threading.Lock()
        self.active = None
        self.last = None
        self.directory.mkdir(parents=True, exist_ok=True)
        self.owner = sqlite3.connect(self.directory / "worker.sqlite3", timeout=0, isolation_level=None)
        try:
            self.owner.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            self.owner.close()
            raise RuntimeError("规则建设目录已由另一工作台打开。") from error
        log = self.directory / "latest.json"
        if log.is_file():
            self.last = json.loads(log.read_text(encoding="utf-8"))
            if self.last["status"] in {"queued", "running"}:
                self.last = {**self.last, "status": "interrupted", "finished_at": now()}
                self.save(self.last)

    def save(self, job):
        encoded = json.dumps(job, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
        atomic_write(self.directory / job["id"] / "operation.json", encoded)
        atomic_write(self.directory / "latest.json", encoded)

    def submit(self, action, rule_id=None, upload=None):
        with self.lock:
            if self.active is not None:
                raise RuntimeError("rule_operation_busy")
            job = {"id": uuid.uuid4().hex, "action": action, "rule_id": rule_id,
                   "status": "queued", "submitted_at": now()}
            command = [sys.executable, "-X", "utf8", "-B", str(ROOT / "rule_build.py"),
                       "--workspace", str(self.workspace)]
            if action == "import":
                source = DEFAULT_RULES
                if upload is not None:
                    source = self.directory / job["id"] / "rules.jsonl"
                    atomic_write(source, upload)
                job["source"] = "upload" if upload is not None else "organizer"
                command += ["import", "--rules", str(source)]
            else:
                command.append("build")
                if rule_id:
                    command += ["--only", rule_id]
            self.save(job)
            self.active = job
            threading.Thread(target=self.run, args=(job, command), name="rule-operation", daemon=True).start()
            return job

    def run(self, job, command):
        try:
            flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, encoding="utf-8", cwd=ROOT, creationflags=flags) as process:
                with self.lock:
                    job = {**job, "status": "running", "process_id": process.pid, "started_at": now()}
                    self.active = job
                    self.save(job)
                stdout, stderr = process.communicate()
            if process.returncode:
                raise RuntimeError(stderr.strip()[-500:] or f"process_exit_{process.returncode}")
            report, _ = json.JSONDecoder().raw_decode(stdout.lstrip())
            job = {**job, "status": "completed", "report": report}
        except (OSError, ValueError, RuntimeError) as error:
            job = {**job, "status": "failed", "error": str(error)[:500]}
        finally:
            with self.lock:
                self.last = {**job, "finished_at": now()}
                self.active = None
                try:
                    self.save(self.last)
                except OSError as error:
                    self.last = {**self.last, "status": "failed", "error": f"任务记录保存失败：{error}"}

    def snapshot(self):
        with self.lock:
            job = self.active or self.last
        counts = dict.fromkeys(("awaiting_import", "pending", "built", "error"), 0)
        ledger, report = self.read_ledger()
        for row in ledger:
            counts[row["build_status"]] += 1
        return {"rules": ledger, "counts": counts, "operation": job, "last_import": report,
                "imported": len(ledger) - counts["awaiting_import"]}

    def read_ledger(self):
        filename = self.workspace / "ledger.sqlite3"
        if not filename.is_file():
            return [{"rule_id": rule_id, "build_status": "awaiting_import"} for rule_id in RULE_IDS], None
        with closing(sqlite3.connect(filename.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            try:
                with db:
                    db.execute("BEGIN")
                    rows = [json.loads(row[0]) for row in db.execute("SELECT state FROM rules ORDER BY id")]
                    stored = db.execute("SELECT value FROM meta WHERE key = 'import_report'").fetchone()
            except sqlite3.OperationalError as error:
                if "no such table" in str(error):
                    return [{"rule_id": rule_id, "build_status": "awaiting_import"} for rule_id in RULE_IDS], None
                raise
        for row in rows:
            source = row.pop("source", {})
            row["title"] = source.get("title")
            row["rule_text"] = source.get("rule_text")
        return rows, json.loads(stored[0]) if stored else None
