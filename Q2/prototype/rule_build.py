"""Durable import, build, and export workflow for the 60 advanced rules."""

import argparse
import csv
import io
import json
import os
import re
import sqlite3
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import app
from artifact_hash import digest_bytes, digest_obj, inventory, path_digest
from contracts import MAX_FILE_BYTES, MAX_LINE_BYTES, read_rows, regular_bytes, strict_loads
from quality import metric


ROOT = Path(__file__).resolve().parent
DEFAULT_RULES = ROOT.parents[1] / "O2_AI商品审核官_资料包" / "01_规则包" / "进阶规则60条.jsonl"
DEFAULT_WORKSPACE = ROOT / "results" / "advanced-build"
RULE_IDS = tuple(f"R{number:03}" for number in range(1, 61))
OPERATIONS = {
    "supplement_view": ("型号归一化", "材料编号比较", "跨图补证"),
    "primary_model": ("型号归一化", "申报值匹配"),
    "batch_number": ("公历日期校验", "结构格式校验"),
    "material_number": ("材料编号格式校验",),
    "same_label": ("标签边界比较",),
    "triangle_dot": ("图形结构核对",),
    "fixed_warning": ("精确短句核对", "跨行文字归并"),
    "exact_warning_by_language": ("精确短句核对", "语言模式选择"),
    "compare_mass": ("单位换算", "精确容差比较"),
    "height_range_contains": ("单位换算", "闭区间比较"),
    "withdrawal_date": ("公历日期校验", "时间边界判断"),
    "component_pairs": ("型号归一化", "列表和矩阵配对"),
    "model_specifications": ("型号归一化", "证明表行配对", "跨材料规格比较"),
    "proof_contact_conflict": ("同号证明分组", "有效文件联系方比较"),
    "number_on_package_or_tag": ("包装与附签位置辨认", "完整方案判断"),
    "undefined_size": ("包装和附签位置辨认", "规则语义缺口判定"),
}
CSV_COLUMNS = [
    "rule_id", "rule_version", "build_status", "artifact_version", "artifact_sha256", "trace_path",
    "shared_capabilities", "build_seconds", "manual_edit_count", "accuracy", "machine_review_rate",
    "implementation", "title", "rule_text", "source_text_sha256", "artifact_path",
    "attempt_count", "error_code", "error", "event_id",
    "validation_status", "local_test_count", "local_correct_count", "local_validation_report",
]


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".export-", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(data)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def open_ledger(workspace):
    workspace.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(workspace / "ledger.sqlite3", timeout=30)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS rules (id TEXT PRIMARY KEY, state TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY, event TEXT NOT NULL, detail TEXT NOT NULL
        );
    """)
    with db:
        db.executemany("INSERT OR IGNORE INTO rules VALUES (?, ?)", [
            (rid, json.dumps({"rule_id": rid, "rule_version": "3.0", "build_status": "awaiting_import",
                              "attempt_count": 0})) for rid in RULE_IDS
        ])
    return db


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    with db:
        yield


def state_for(db, rule_id):
    return json.loads(db.execute("SELECT state FROM rules WHERE id = ?", (rule_id,)).fetchone()[0])


def save_state(db, state):
    db.execute("UPDATE rules SET state = ? WHERE id = ?", (json.dumps(state), state["rule_id"]))


def event(db, kind, **detail):
    detail["time_utc"] = datetime.now(timezone.utc).isoformat()
    return db.execute("INSERT INTO events(event, detail) VALUES (?, ?)",
                      (kind, json.dumps(detail))).lastrowid


def validate_source(rule):
    if not isinstance(rule, dict) or not isinstance(rule.get("rule_id"), str):
        return "invalid_rule_record"
    if rule["rule_id"] not in RULE_IDS:
        return "rule_id_out_of_scope"
    if not isinstance(rule.get("version"), str) or not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,8}){1,3}", rule["version"]):
        return "invalid_rule_version"
    if any(not isinstance(rule.get(key), str) or not rule[key].strip() for key in ("title", "rule_text")):
        return "missing_rule_title_or_text"
    return None


def import_rules(db, path):
    data = regular_bytes(path, MAX_FILE_BYTES)
    result = {"source": str(Path(path).resolve()), "changed": 0, "unchanged": 0, "errors": []}
    seen = set()
    with transaction(db):
        for number, line in enumerate(data.split(b"\n"), start=1):
            if not line.strip():
                continue
            rule = None
            try:
                if len(line) > MAX_LINE_BYTES:
                    raise ValueError("rule_line_too_large")
                rule = strict_loads(line.decode("utf-8-sig" if number == 1 else "utf-8"))
                error = validate_source(rule)
                if error:
                    raise ValueError(error)
                if rule["rule_id"] in seen:
                    raise ValueError("duplicate_rule_in_import")
            except (ValueError, UnicodeError) as error:
                invalid = {"line": number, "rule_id": rule.get("rule_id") if isinstance(rule, dict) else None,
                           "error_code": str(error)}
                invalid["event_id"] = event(db, "import_error", source=result["source"], **invalid)
                result["errors"].append(invalid)
                continue
            rid = rule["rule_id"]
            seen.add(rid)
            source_digest = digest_obj(rule)
            state = state_for(db, rid)
            if state.get("source_digest") == source_digest:
                result["unchanged"] += 1
                continue
            new_state = {
                "rule_id": rid, "rule_version": rule["version"], "source": rule,
                "source_digest": source_digest, "source_line": number,
                "source_text_sha256": digest_bytes(rule["rule_text"].encode("utf-8")),
                "build_status": "pending", "attempt_count": state["attempt_count"],
            }
            new_state["event_id"] = event(db, "imported", rule_id=rid, rule_version=rule["version"],
                                          line=number, source_sha256=new_state["source_text_sha256"])
            save_state(db, new_state)
            result["changed"] += 1
        db.execute("INSERT OR REPLACE INTO meta VALUES ('import_report', ?)", (json.dumps(result),))
    return result


def checked_artifact(directory, rule, policy, files, source_hashes):
    if not directory.is_dir() or directory.is_symlink():
        return None
    try:
        manifest = strict_loads((directory / "artifact_manifest.json").read_text(encoding="utf-8"))
        engine = directory / "engine"
        if engine.is_symlink() or set(path.name for path in engine.iterdir()) != {"policy.json", *files}:
            return None
        if strict_loads((engine / "policy.json").read_text(encoding="utf-8")) != policy:
            return None
        if any(path_digest(engine / name) != source_hashes[name] for name in files):
            return None
        sha = path_digest(engine)
        expected = {"rule_id": rule["rule_id"], "rule_version": rule["version"],
                    "artifact_version": policy["artifact_version"], "path": "engine", "sha256": sha}
        return sha if manifest == {"entries": [expected]} else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def build_rule(db, workspace, rid, cfg, advanced, hashes, batch_id):
    with transaction(db):
        state = state_for(db, rid)
        if "source" not in state:
            return "awaiting_import"
        rule = state["source"]
        key = rid + "@" + rule["version"]
        spec = advanced.get(key)
        capabilities = ["证据结构与源页校验"]
        files, deps, fingerprint = (), {}, None
        implementation = "dedicated" if spec is not None else "generic_model"
        attempt_time = time.monotonic()
        attempted = False
        try:
            if spec is not None:
                if not isinstance(spec, dict) or spec.get("operation") not in OPERATIONS:
                    raise ValueError("invalid_rule_operation")
                if spec["operation"] not in ("component_pairs", "model_specifications") and not (
                        isinstance(spec.get("fields"), list) and spec["fields"]
                        and all(isinstance(field, str) and field.strip() for field in spec["fields"])):
                    raise ValueError("invalid_rule_observation_fields")
                files = ("b001_engine.py", "advanced_engine.py")
                capabilities += ["结构化图像事实提取", *OPERATIONS[spec["operation"]]]
            else:
                capabilities.append("通用视觉规则提示")
            deps = {name: hashes[name] for name in ("app.py", "contracts.py", *files)}
            if spec is not None and spec.get("verify_connection_gap"):
                deps["annotation_geometry.py"] = hashes["annotation_geometry.py"]
                capabilities.append("连接证据像素复核")
            policy = app.build_policy([rule], cfg, advanced)
            fingerprint = digest_obj({"source": state["source_digest"], "policy": policy, "dependencies": deps})
            artifact_root = workspace / "artifacts"
            rule_directory = artifact_root / "by-rule" / rid
            if (not artifact_root.resolve().is_relative_to(workspace.resolve())
                    or not rule_directory.resolve().is_relative_to(artifact_root.resolve())):
                raise ValueError("artifact_destination_outside_workspace")
            known_version = state.get("artifact_version")
            if state.get("build_fingerprint") == fingerprint and state["build_status"] == "built" and known_version:
                policy["artifact_version"] = known_version
                known_hash = checked_artifact(rule_directory / known_version, rule, policy, files, hashes)
                if known_hash and known_hash == state.get("artifact_sha256"):
                    event(db, "reused", rule_id=rid, batch_id=batch_id, artifact_version=known_version,
                          artifact_sha256=known_hash, model_calls=0)
                    return "reused"
            state["attempt_count"] += 1
            attempted = True
            base_version = rid + "-" + fingerprint[:20]
            version = base_version
            revision = 1
            recovered = False
            while True:
                destination = rule_directory / version
                if destination.is_symlink():
                    raise ValueError("symbolic_artifact_destination")
                policy["artifact_version"] = version
                if not destination.exists():
                    break
                sha = checked_artifact(destination, rule, policy, files, hashes)
                if sha:
                    recovered = True
                    break
                revision += 1
                version = f"{base_version}-r{revision}"
            if not recovered:
                destination.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=workspace, prefix=".rule-stage-") as temporary:
                    stage = Path(temporary) / "product"
                    app.write_build_artifact(stage, [rule], policy, files)
                    sha = checked_artifact(stage, rule, policy, files, hashes)
                    if sha is None:
                        raise ValueError("artifact_verification_failed")
                    stage.rename(destination)
            state.update(build_status="built", build_fingerprint=fingerprint, artifact_version=version,
                         artifact_sha256=sha, artifact_path=destination.relative_to(artifact_root).as_posix(),
                         shared_capabilities=capabilities, dependencies=deps,
                         implementation=implementation,
                         build_seconds=round(time.monotonic() - attempt_time, 6), error_code=None, error=None)
            result = "recovered" if recovered else "built"
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            if not attempted:
                state["attempt_count"] += 1
            state.update(build_status="error", build_fingerprint=fingerprint, artifact_version=None,
                         artifact_sha256=None, artifact_path=None, shared_capabilities=capabilities,
                         implementation=implementation, dependencies=deps,
                         build_seconds=round(time.monotonic() - attempt_time, 6),
                         error_code=type(error).__name__, error=str(error)[:300])
            result = "error"
        state["event_id"] = event(db, result, batch_id=batch_id, rule_id=rid,
                                  rule_version=rule["version"], artifact_version=state["artifact_version"],
                                  artifact_sha256=state["artifact_sha256"], error=state["error"],
                                  build_seconds=state["build_seconds"], model_calls=0)
        save_state(db, state)
        return result


def build_batch(db, workspace, config, only=None, limit=None):
    cfg = strict_loads(Path(config).read_text(encoding="utf-8"))
    advanced = strict_loads((ROOT / "advanced_rules.json").read_text(encoding="utf-8"))
    hashes = {name: path_digest(ROOT / name)
              for name in ("app.py", "contracts.py", "b001_engine.py", "advanced_engine.py", "annotation_geometry.py")}
    batch_id = uuid.uuid4().hex
    summary = {"batch_id": batch_id, "built": 0, "recovered": 0, "reused": 0, "error": 0, "awaiting_import": 0}
    try:
        for rid in only or RULE_IDS:
            outcome = build_rule(db, workspace, rid, cfg, advanced, hashes, batch_id)
            summary[outcome] += 1
            if limit is not None and summary["built"] + summary["recovered"] + summary["error"] >= limit:
                break
    finally:
        with transaction(db):
            event(db, "batch_checkpoint", **summary)
        export_ledger(db, workspace)
    return summary


def record_validation(db, workspace, run):
    run = Path(run).resolve()
    manifest_path = workspace / "artifacts/artifact_manifest.json"
    fixture = ROOT / "samples/generic-check"
    report_path = run / "validation.json"
    metadata = strict_loads((run / "run.json").read_text(encoding="utf-8"))
    if (metadata["suite"] != "self_authored_development_cases"
            or metadata["fixture_sha256"] != path_digest(fixture / "fixture_manifest.json")):
        raise ValueError("validation_fixture_mismatch")
    fixture_manifest = strict_loads((fixture / "fixture_manifest.json").read_text(encoding="utf-8"))
    inputs_path, refs_path = "inputs/tasks.jsonl", "references/expected.jsonl"
    for section in ("inputs", "references"):
        prefix = section + "/"
        files = {name.removeprefix(prefix): sha for name, sha in fixture_manifest["files"].items()
                 if name.startswith(prefix)}
        if inventory(fixture / section) != files:
            raise ValueError("validation_fixture_changed")
    tasks = read_rows(fixture / inputs_path, False)
    refs = read_rows(fixture / refs_path, False)
    predictions = read_rows(run / "predictions.jsonl", False)
    official_report = strict_loads(report_path.read_text(encoding="utf-8"))
    report_hash = path_digest(report_path)
    prediction_hash = path_digest(run / "predictions.jsonl")
    versions = {row["rule_version_key"]: row["version"] for row in metadata["active_rules"]}
    expected_keys = {row["rule_id"] + "@" + row["rule_version"] for row in tasks}
    if versions.keys() != expected_keys or len(versions) != len(metadata["active_rules"]):
        raise ValueError("validation_rule_set_mismatch")
    diagnostic = metric(refs, predictions, tasks, versions)
    original = official_report["quality_diagnostic"]
    if any(diagnostic[key] != original[key] for key in (
            "all", "correct", "correct_ids", "invalid", "missing", "error", "outcomes")):
        raise ValueError("validation_report_does_not_match_predictions")
    correct_ids = set(diagnostic["correct_ids"])
    stored = {"updated": [], "unchanged": []}
    with transaction(db):
        if metadata["artifact_manifest_sha256"] != path_digest(manifest_path):
            raise ValueError("validation_artifact_manifest_mismatch")
        for key, version in versions.items():
            rid, revision = key.split("@", 1)
            state = state_for(db, rid)
            if (state["build_status"] != "built" or state["rule_version"] != revision
                    or state["artifact_version"] != version):
                raise ValueError("validation_artifact_version_mismatch:" + key)
            engine = workspace / "artifacts" / state["artifact_path"] / "engine"
            if path_digest(engine) != state["artifact_sha256"]:
                raise ValueError("validation_artifact_hash_mismatch:" + key)
            units = [row["audit_unit_id"] for row in refs if row["rule_id"] == rid]
            passed = sum(uid in correct_ids for uid in units)
            result = {"status": "local_passed" if passed == len(units) else "local_needs_review",
                      "suite": metadata["suite"], "artifact_version": version,
                      "test_count": len(units), "correct_count": passed, "report": str(report_path),
                      "report_sha256": report_hash, "predictions_sha256": prediction_hash}
            if state.get("local_validation") == result:
                stored["unchanged"].append(rid)
                continue
            state["local_validation"] = result
            event(db, "local_validation", rule_id=rid, **result)
            save_state(db, state)
            stored["updated"].append(rid)
    return stored


def export_ledger(db, workspace):
    with transaction(db):
        states = [json.loads(row[0]) for row in db.execute("SELECT state FROM rules ORDER BY id")]
        ledger, manifest = [], []
        for state in states:
            source = state.get("source", {})
            row = {key: value for key, value in state.items() if key != "source"}
            row.update(title=source.get("title"), rule_text=source.get("rule_text"),
                       manual_edit_count=0, accuracy=None, machine_review_rate=None,
                       trace_path="build_events.jsonl" if row.get("event_id") else None)
            validation = state.get("local_validation", {})
            if state["build_status"] != "built" or validation.get("artifact_version") != state.get("artifact_version"):
                validation = {}
                row.pop("local_validation", None)
            row.update(validation_status=validation.get("status", "unverified"),
                       local_test_count=validation.get("test_count"),
                       local_correct_count=validation.get("correct_count"),
                       local_validation_report=validation.get("report"))
            ledger.append(row)
            if row["build_status"] == "built":
                manifest.append({"rule_id": row["rule_id"], "rule_version": row["rule_version"],
                                 "artifact_version": row["artifact_version"],
                                 "path": row["artifact_path"] + "/engine", "sha256": row["artifact_sha256"]})
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in ledger:
            writer.writerow({**row, "shared_capabilities": " | ".join(row.get("shared_capabilities", []))})
        atomic_write(workspace / "ledger.csv", buffer.getvalue().encode("utf-8-sig"))
        atomic_write(workspace / "ledger.json", json_text(ledger).encode("utf-8"))
        atomic_write(workspace / "artifacts/artifact_manifest.json", json_text({"entries": manifest}).encode("utf-8"))
        logs = [json.dumps({"event_id": i, "event": kind, **json.loads(detail)}, ensure_ascii=False)
                for i, kind, detail in db.execute("SELECT id, event, detail FROM events ORDER BY id")]
        atomic_write(workspace / "build_events.jsonl", ("\n".join(logs) + "\n").encode("utf-8"))
        stored = db.execute("SELECT value FROM meta WHERE key = 'import_report'").fetchone()
        if stored:
            atomic_write(workspace / "import_report.json", json_text(json.loads(stored[0])).encode("utf-8"))
    return dict((status, sum(row["build_status"] == status for row in ledger))
                for status in ("awaiting_import", "pending", "built", "error"))


def main(argv=None):
    parser = argparse.ArgumentParser(description="导入和构建 R001–R060 进阶规则。")
    parser.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    commands = parser.add_subparsers(dest="command", required=True)
    importer = commands.add_parser("import")
    importer.add_argument("--rules", type=Path, default=DEFAULT_RULES)
    builder = commands.add_parser("build")
    builder.add_argument("--config", type=Path, default=ROOT / "config.json")
    builder.add_argument("--only", nargs="+", choices=RULE_IDS, metavar="RULE")
    builder.add_argument("--limit", type=int)
    recorder = commands.add_parser("record-validation")
    recorder.add_argument("--run", type=Path, required=True)
    commands.add_parser("status")
    args = parser.parse_args(argv)
    if args.command == "build" and args.limit is not None and args.limit < 1:
        parser.error("--limit 必须大于 0")
    workspace = args.workspace.resolve()
    db = open_ledger(workspace)
    try:
        if args.command == "import":
            result = import_rules(db, args.rules)
            export_ledger(db, workspace)
        elif args.command == "build":
            result = build_batch(db, workspace, args.config,
                                 list(dict.fromkeys(args.only)) if args.only else None, args.limit)
        elif args.command == "record-validation":
            result = record_validation(db, workspace, args.run)
            export_ledger(db, workspace)
        else:
            result = export_ledger(db, workspace)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print(f"台账：{workspace / 'ledger.json'}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
