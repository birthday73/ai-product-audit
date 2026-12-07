"""Run registered plugins in separate processes with serialized inputs."""
import importlib
import json
import os
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

from contracts import nonempty, strict_loads


SCHEMA = "1.3.1"
MANIFEST = Path(__file__).with_name("plugin_manifest.json")
METADATA = ("plugin_id", "plugin_version", "input_schema_version")
STARTUP_ENV = {"systemroot", "windir", "systemdrive", "path", "temp", "tmp", "tmpdir", "lang", "lc_all"}


def read_registry(path=MANIFEST):
    manifest = strict_loads(Path(path).read_text(encoding="utf-8"))
    registry = {}
    for item in manifest["entries"]:
        key = item["plugin_id"]
        if (not nonempty(key) or key in registry or not nonempty(item["plugin_version"])
                or item["input_schema_version"] != SCHEMA or type(item["enabled"]) is not bool
                or not nonempty(item["entrypoint"]) or ":" not in item["entrypoint"]):
            raise ValueError("invalid_plugin_manifest")
        registry[key] = item
    return registry


def failed(metadata, code, detail=None, calls=0):
    error = {"code": code}
    if detail:
        error["detail"] = detail[:800]
    return {**metadata, "metrics": {}, "diagnostics": [], "errors": [error], "invocation_count": calls}


def run_plugin(entry, inputs, outputs, references, context, timeout=None, *, registry=None):
    metadata = {"plugin_id": entry, "plugin_version": "unregistered", "input_schema_version": SCHEMA}
    calls = 0
    try:
        registry = read_registry() if registry is None else registry
        item = registry.get(entry) or next(
            (item for item in registry.values() if item["entrypoint"] == entry), None
        )
        if item is not None:
            metadata = {key: item[key] for key in METADATA}
            if not item["enabled"]:
                return failed(metadata, "plugin_disabled")
            entry = item["entrypoint"]
        elif ":" not in entry:
            return failed(metadata, "plugin_not_registered")
        payload = {"entry": entry, "inputs": inputs, "outputs": outputs,
                   "references": references, "context": context}
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        environment = {key: value for key, value in os.environ.items() if key.lower() in STARTUP_ENV}
        calls = 1
        child = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(Path(__file__).resolve()), "--worker"],
            input=encoded, text=True, encoding="utf-8", capture_output=True, timeout=timeout,
            env=environment,
        )
        if child.returncode:
            return failed(metadata, "plugin_failed", child.stderr[-800:], calls)
        response = strict_loads(child.stdout)
        if not isinstance(response, dict):
            raise ValueError("invalid_plugin_response")
        if response.get("ok") is False:
            code = response.get("code")
            if code not in ("plugin_failed", "plugin_input_mutation", "plugin_invalid_output"):
                raise ValueError("invalid_plugin_error_code")
            return failed(metadata, code, response.get("detail"), calls)
        result = response.get("report")
        if (response.get("ok") is not True or not isinstance(result, dict)
                or not isinstance(result.get("metrics"), dict)
                or any(not isinstance(result.get(key), list) for key in ("diagnostics", "errors"))
                or any(not nonempty(result.get(key)) for key in METADATA)
                or result["input_schema_version"] != SCHEMA
                or (item is not None and any(result[key] != metadata[key] for key in METADATA))):
            raise ValueError("invalid_plugin_report")
        return {**result, "invocation_count": calls}
    except subprocess.TimeoutExpired:
        return failed(metadata, "plugin_timeout", calls=calls)
    except OSError as error:
        return failed(metadata, "plugin_launch_failed", str(error), calls)
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        return failed(metadata, "plugin_invalid_output", str(error), calls)


def run_plugins(entries, inputs, outputs, references, context, *, registry=None, timeout=None):
    return [run_plugin(entry, inputs, outputs, references, context, timeout, registry=registry)
            for entry in entries]


def worker():
    payload = strict_loads(sys.stdin.read())
    args = [payload[key] for key in ("inputs", "outputs", "references", "context")]
    before = json.dumps(args, sort_keys=True, allow_nan=False)
    failure = None
    try:
        module, name = payload["entry"].rsplit(":", 1)
        with redirect_stdout(sys.stderr):
            function = getattr(importlib.import_module(module), name)
            result = function(*args)
    except Exception as error:
        failure = str(error)[:800]
    try:
        unchanged = json.dumps(args, sort_keys=True, allow_nan=False) == before
    except (TypeError, ValueError, RecursionError):
        unchanged = False
    if not unchanged:
        print(json.dumps({"ok": False, "code": "plugin_input_mutation"}))
        return
    if failure is not None:
        print(json.dumps({"ok": False, "code": "plugin_failed", "detail": failure}))
        return
    try:
        print(json.dumps({"ok": True, "report": result}, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        print(json.dumps({"ok": False, "code": "plugin_invalid_output"}))


if __name__ == "__main__":
    worker()
