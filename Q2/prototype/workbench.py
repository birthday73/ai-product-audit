"""Local workbench for viewing and rerunning public audit samples."""

import argparse
import hashlib
import json
import mimetypes
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from contracts import MAX_FILE_BYTES, read_rows
from rule_build import DEFAULT_WORKSPACE, RULE_IDS
from workbench_comparison import compare_audits
from workbench_jobs import AuditJobs
from workbench_evaluations import WorkbenchEvaluations
from workbench_rules import RuleOperations
from workbench_versions import DateVersionControl, VersionControl


ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT.parents[1] / "O2_AI商品审核官_资料包" / "03_公开开发集"
STATIC = ROOT / "workbench"


def load_workspace():
    tasks = read_rows(PUBLIC / "inputs" / "audit_inputs.jsonl", missing_ok=False)
    predictions = read_rows(ROOT / "results/public-combined/predictions.jsonl", missing_ok=False)
    by_id = {row["audit_unit_id"]: row for row in predictions}
    provenance = json.loads((ROOT / "results/public-combined/provenance.json").read_text(encoding="utf-8"))
    runs = {}
    for item in provenance["batches"]:
        batch = item["batch"]
        path = ROOT / "results" / batch / "predictions.jsonl"
        actual_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest = json.loads((path.parent / "artifacts/artifact_manifest.json").read_text(encoding="utf-8"))
        entries = {(entry["rule_id"], entry["rule_version"]): entry for entry in manifest["entries"]}
        for prediction in read_rows(path, missing_ok=False):
            uid = prediction["audit_unit_id"]
            if uid in runs:
                raise ValueError("Duplicate audit unit in archived batches")
            if by_id.get(uid) != prediction:
                raise ValueError("Combined prediction differs from archived batch")
            entry = entries.get((prediction["rule_id"], prediction["rule_version"]))
            runs[uid] = {**item, "predictions_hash_verified": actual_hash == item["predictions_sha256"],
                         "engine": entry}
    media = {}
    audits = []
    for task in tasks:
        uid = task["audit_unit_id"]
        if uid not in by_id or uid not in runs:
            raise ValueError("Archived prediction or provenance missing")
        materials = []
        for index, material in enumerate(task["materials"]):
            source = (PUBLIC / "inputs" / material["relative_path"]).resolve()
            if not source.is_relative_to((PUBLIC / "inputs/assets").resolve()) or not source.is_file():
                raise ValueError("Invalid or missing source material")
            if source.suffix.lower() not in (".png", ".jpg", ".jpeg"):
                raise ValueError("Unsupported source image format")
            key = f"{uid}/{index}"
            media[key] = source
            materials.append({**material, "url": "/media/" + quote(key, safe="/")})
        audits.append({"task": {**task, "materials": materials},
                       "prediction": by_id[uid], "run": runs[uid]})
    rules = read_rows(ROOT / "rules.jsonl", missing_ok=False)
    audits.sort(key=lambda audit: (audit["task"]["rule_id"], audit["task"]["rule_version"],
                                  audit["task"]["sample_id"]))
    return {"audits": audits, "rules": rules, "source": "归档公开实测 · 5 批运行"}, media


def make_server(port=8765, *, job_directory=None, rules_workspace=DEFAULT_WORKSPACE):
    data, media = load_workspace()
    tasks = read_rows(PUBLIC / "inputs/audit_inputs.jsonl", missing_ok=False)
    tasks_by_id = {task["audit_unit_id"]: task for task in tasks}
    archived = {audit["task"]["audit_unit_id"]: audit["prediction"] for audit in data["audits"]}
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    static_files = {"/": STATIC / "index.html",
                    **{"/" + name: STATIC / name for name in ("app.js", "rules.js", "versions.js",
                                                             "evaluations.js", "style.css")}}

    class Handler(BaseHTTPRequestHandler):
        def handle(self):
            try:
                super().handle()
            except ConnectionError:
                # Switching materials can cancel an in-flight image request.
                pass

        def do_GET(self):
            url = urlsplit(self.path)
            route = unquote(url.path)
            if route == "/api/workspace":
                return self.respond(payload, "application/json; charset=utf-8")
            if route == "/api/evaluations":
                try:
                    run_id = parse_qs(url.query).get("id", [None])[0]
                    if run_id is None:
                        return self.json_response(evaluations.snapshot())
                    report = evaluations.report(run_id)
                    if report is None:
                        return self.json_response({"error": "evaluation_not_found"}, 404)
                    return self.json_response(report)
                except (OSError, ValueError, KeyError):
                    return self.json_response({"error": "evaluation_state_unavailable"}, 503)
            if route == "/api/artifact-versions":
                try:
                    scope = parse_qs(url.query).get("rule", ["R050@3.0"])[0]
                    return self.json_response(versions[scope].snapshot())
                except (OSError, ValueError, KeyError):
                    return self.json_response({"error": "version_state_unavailable"}, 503)
            if route == "/api/rule-operations":
                try:
                    return self.json_response(rule_operations.snapshot())
                except (OSError, ValueError, sqlite3.Error):
                    return self.json_response({"error": "rule_ledger_unavailable"}, 503)
            if route == "/api/audit-jobs":
                uid = parse_qs(url.query).get("audit_unit_id", [""])[0]
                if uid not in tasks_by_id:
                    return self.json_response({"error": "audit_not_found"}, 404)
                return self.json_response({"jobs": jobs.history(uid)})
            if route == "/api/audit-comparison":
                mode = parse_qs(url.query).get("mode", ["b001"])[0]
                if mode not in {"b001", "reruns"}:
                    return self.json_response({"error": "unknown_comparison"}, 400)
                try:
                    refs = read_rows(PUBLIC / "references/audit_gold.jsonl", missing_ok=False)
                    report = compare_audits(mode, tasks_by_id, archived, refs, ROOT, jobs,
                                            registry=evaluations.registry())
                    return self.json_response(report, 502 if "errors" in report else 200)
                except (OSError, ValueError):
                    return self.json_response({"error": "comparison_inputs_unavailable"}, 500)
            path = static_files.get(route)
            if route.startswith("/media/"):
                path = media.get(route.removeprefix("/media/"))
            if path is None:
                return self.respond(b"Not found", "text/plain", 404)
            try:
                content = path.read_bytes()
            except OSError:
                return self.respond(b"Source file unavailable", "text/plain", 404)
            content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            if path.suffix == ".js":
                content_type = "text/javascript"
            if path.suffix in (".html", ".css", ".js"):
                content_type += "; charset=utf-8"
            self.respond(content, content_type)

        def do_POST(self):
            route = urlsplit(self.path).path
            if route not in {"/api/audit-jobs", "/api/rule-operations", "/api/rule-import-file",
                             "/api/artifact-versions", "/api/evaluations"}:
                return self.json_response({"error": "not_found"}, 404)
            local_hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            if host not in local_hosts or (origin and origin != f"http://{host}"):
                return self.json_response({"error": "invalid_origin"}, 403)
            if route == "/api/evaluations":
                return self.submit_evaluation_action()
            if route == "/api/artifact-versions":
                return self.submit_version_action()
            if route != "/api/audit-jobs":
                return self.submit_rule_operation(route)
            if self.headers.get_content_type() != "application/json":
                return self.json_response({"error": "json_required"}, 415)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    raise ValueError("invalid_body_size")
                body = json.loads(self.rfile.read(size))
                uid = body["audit_unit_id"]
                request_id = body["request_id"]
                if not isinstance(uid, str) or not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9-]{36}", request_id):
                    raise ValueError("invalid_job_request")
            except (KeyError, TypeError, ValueError):
                return self.json_response({"error": "invalid_job_request"}, 400)
            if uid not in tasks_by_id:
                return self.json_response({"error": "audit_not_found"}, 404)
            try:
                return self.json_response(jobs.submit(uid, request_id), 202)
            except ValueError as error:
                return self.json_response({"error": str(error)}, 422)
            except OSError:
                return self.json_response({"error": "job_storage_unavailable"}, 503)

        def submit_evaluation_action(self):
            if self.headers.get_content_type() != "application/json":
                return self.json_response({"error": "json_required"}, 415)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    raise ValueError("invalid_request")
                body = json.loads(self.rfile.read(size))
                if body["action"] == "run":
                    return self.json_response(evaluations.start(), 202)
                if body["action"] != "configure":
                    raise ValueError("unknown_evaluation_action")
                evaluations.configure(body["plugin_id"], body["enabled"])
                return self.json_response(evaluations.snapshot())
            except (KeyError, TypeError, ValueError) as error:
                return self.json_response({"error": str(error) or "invalid_request"}, 422)
            except OSError:
                return self.json_response({"error": "evaluation_state_unavailable"}, 503)

        def submit_version_action(self):
            if self.headers.get_content_type() != "application/json":
                return self.json_response({"error": "json_required"}, 415)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4096:
                    raise ValueError("invalid_request")
                body = json.loads(self.rfile.read(size))
                control = versions[body.get("rule", "R050@3.0")]
                action = body["action"]
                if action == "validate":
                    return self.json_response(control.start_validation(), 202)
                if action not in ("activate", "rollback", "default"):
                    raise ValueError("unknown_version_action")
                control.switch(action)
                return self.json_response(control.snapshot())
            except (KeyError, TypeError, ValueError) as error:
                return self.json_response({"error": str(error) or "invalid_request"}, 422)
            except OSError:
                return self.json_response({"error": "version_state_unavailable"}, 503)

        def submit_rule_operation(self, route):
            upload = route == "/api/rule-import-file"
            content_type = "application/octet-stream" if upload else "application/json"
            if self.headers.get_content_type() != content_type:
                return self.json_response({"error": "invalid_rule_request_type"}, 415)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= (MAX_FILE_BYTES if upload else 4096):
                    return self.json_response({"error": "invalid_rule_request_size"}, 413)
                raw = self.rfile.read(size)
                if len(raw) != size:
                    raise ValueError
                if upload:
                    job = rule_operations.submit("import", upload=raw)
                else:
                    body = json.loads(raw)
                    action = body["action"]
                    rid = body.get("rule_id")
                    if action not in ("import", "build") or (rid is not None and
                           (action != "build" or rid not in RULE_IDS)):
                        raise ValueError
                    job = rule_operations.submit(action, rule_id=rid)
                return self.json_response(job, 202)
            except (KeyError, TypeError, ValueError):
                return self.json_response({"error": "invalid_rule_request"}, 400)
            except RuntimeError:
                return self.json_response({"error": "rule_operation_busy"}, 409)
            except OSError:
                return self.json_response({"error": "rule_storage_unavailable"}, 503)

        def json_response(self, data, status=200):
            self.respond(json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                         "application/json; charset=utf-8", status)

        def respond(self, body, content_type, status=200):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    try:
        # Version history follows the audit history when an isolated workspace is used.
        jobs_root = job_directory or ROOT / "results/workbench-jobs"
        frozen = json.loads((ROOT / "submission/verification.json").read_text(encoding="utf-8"))
        base_artifacts = ROOT / frozen["frozen_artifact_path"]
        versions = {
            "R050@3.0": VersionControl(jobs_root / "versions", ROOT / "results/iteration-demo",
                                      PUBLIC, data["audits"], media, rules_workspace / "artifacts"),
            "B001@3.1": DateVersionControl(jobs_root / "date-versions", ROOT / "results/date-iteration",
                                          PUBLIC, data["audits"], media, base_artifacts),
        }
        jobs = AuditJobs(tasks, media, jobs_root,
                         base_artifacts, rules_workspace / "artifacts", versions)
        rule_operations = RuleOperations(rules_workspace)
        for control in versions.values():
            control.mark_interrupted()
        evaluations = WorkbenchEvaluations(jobs_root / "evaluations", ROOT, PUBLIC, tasks_by_id, archived)
    except Exception:
        server.server_close()
        raise
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--jobs-dir", type=Path, help="Override the directory used for rerun history.")
    parser.add_argument("--rules-workspace", type=Path, default=DEFAULT_WORKSPACE,
                        help="Override the directory used for advanced rule builds.")
    args = parser.parse_args()
    server = make_server(args.port, job_directory=args.jobs_dir, rules_workspace=args.rules_workspace)
    print(f"AI 商品审核官工作台 http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
