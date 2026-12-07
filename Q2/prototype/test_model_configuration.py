"""Verify provider configuration with no external calls."""

import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class ModelConfigurationTests(unittest.TestCase):
    def test_visual_request_uses_user_environment(self):
        root = Path(__file__).parent
        materials = [app.rows(root / "samples/holdout-check/inputs/tasks.jsonl")[0]["materials"][0]]
        with patch.dict(os.environ, {
            "OPENAI_BASE_URL": "https://models.example.test/v1/",
            "OPENAI_MODEL": "vision-demo",
            "OPENAI_API_KEY": "mock-auth",
        }, clear=True), patch.object(app, "request_model_json", return_value={
            "choices": [{"message": {"content": "OK"}}],
        }) as send:
            result = app.model_call("Read the image.", {"materials": materials},
                                    root / "samples/holdout-check/inputs", None)
        self.assertEqual(result, "OK")
        request, _ = send.call_args.args
        self.assertEqual(request.full_url, "https://models.example.test/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer mock-auth")
        body = json.loads(request.data)
        self.assertEqual(body["model"], "vision-demo")
        image_url = body["messages"][0]["content"][-1]["image_url"]["url"]
        self.assertTrue(image_url.startswith("data:image/png;base64,"))

    def test_explicit_provider_in_artifact_takes_precedence(self):
        with patch.dict(os.environ, {
            "OPENAI_BASE_URL": "https://different.example.test/v1",
            "OPENAI_MODEL": "different-model",
            "OPENAI_API_KEY": "mock-auth",
        }, clear=True), patch.object(app, "request_model_json", return_value={
            "choices": [{"message": {"content": "OK"}}],
        }) as send:
            app.model_call("Hello", {"materials": []}, Path.cwd(),
                           "configured-model", "https://configured.example.test/v1")
        request, _ = send.call_args.args
        self.assertEqual(request.full_url, "https://configured.example.test/v1/chat/completions")
        self.assertEqual(json.loads(request.data)["model"], "configured-model")

    def test_missing_model_explains_which_setting_is_needed(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "model_not_configured"):
                app.model_call("Hello", {"materials": []}, Path.cwd(), None)
