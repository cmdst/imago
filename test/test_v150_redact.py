"""验证凭据脱敏保留周围结构，静默 fallback 不记载原始异常。"""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from imago_fusion.core import dedup, references
from imago_fusion.core.security import redact, redact_debug, safe_label


class CredentialRedactionTests(unittest.TestCase):
    def test_nested_json_masks_entire_values_and_leaves_surrounding_fields(self):
        payload = {
            "before": 200,
            "headers": {
                "Authorization": 'Bearer SYNTHETIC-\"AUTH\\tail',
                "X-Goog-Api-Key": "SYNTHETIC-HEADER",
                "content-type": "application/json",
            },
            "nodes": [{"api_keys": ["SYNTHETIC-A", "SYNTHETIC-B"], "enabled": True}],
            "detail": {"secret_key": "SYNTHETIC-SECRET, with spaces", "access_token": 123456789, "reason": "timeout"},
            "after": [0, False, {"keyboard": "ok", "max_tokens": 42, "api_keys_configured": True}],
        }
        rendered = json.dumps(payload, indent=2, ensure_ascii=False)
        expected = {**payload, "headers": {**payload["headers"], "Authorization": "<redacted>", "X-Goog-Api-Key": "<redacted>"},
                    "nodes": [{"api_keys": "<redacted>", "enabled": True}],
                    "detail": {"secret_key": "<redacted>", "access_token": "<redacted>", "reason": "timeout"}}
        result = redact(rendered)
        self.assertNotIn("SYNTHETIC-", result)
        self.assertEqual(json.loads(result), expected)
        self.assertEqual(json.loads(redact(payload)), expected)
        self.assertEqual(json.loads(redact_debug(payload)), expected)
        self.assertEqual(redact(result), result)

    def test_mixed_log_embedded_json_preserves_prefix_and_suffix(self):
        text = 'HTTP 503 payload={"before":17,"credentials":{"token":"a\\\"b, c","password":"123"},"after":"retry"} done'
        expected = 'HTTP 503 payload={"before":17,"credentials":{"token":"<redacted>","password":"<redacted>"},"after":"retry"} done'
        self.assertEqual(redact(text), expected)

    def test_existing_fusion_labels_queries_data_urls_and_debug_shape(self):
        cases = {
            "api_key=abc123 state=ok": "api_key=<redacted> state=ok",
            "apikey: abc123": "apikey=<redacted>",
            "token=abc123": "token=<redacted>",
            "{'message': 'token=abc123'}": "{'message': 'token=<redacted>'}",
            "key = abc123; state=ok": "key=<redacted>; state=ok",
            "secret='has spaces' state=ok": "secret=<redacted> state=ok",
            "Authorization: Bearer abc.def_x state=ok": "Authorization=<redacted> state=ok",
            "request failed for Bearer abc.def_x) state=ok": "request failed for Bearer <redacted>) state=ok",
            "Proxy-Authorization: bEaReR abc.def_x, state=ok": "Proxy-Authorization=<redacted>, state=ok",
            "https://example.invalid/v1?key=first&alt=media&apiKey=second&access_token=third#keep":
                "https://example.invalid/v1?key=<redacted>&alt=media&apiKey=<redacted>&access_token=<redacted>#keep",
            "img=data:image/png;base64,aGVsbG8= ok=1 data=base64://aGVsbG8=": "img=<image-data> ok=1 data=<image-data>",
            "{'Authorization': 'Bearer fake', 'message': 'keep'}": "{'Authorization': '<redacted>', 'message': 'keep'}",
            "x-key=keyboard api_keys_configured=true max_tokens=12": "x-key=keyboard api_keys_configured=true max_tokens=12",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(redact(raw), expected)
                self.assertEqual(redact(expected), expected)
        self.assertEqual(redact_debug("token=abc123 https://example.invalid/a?id=42 /private/dir/test.png 123456789"),
                         "token=<redacted> <url> <path> <id>")
        self.assertEqual(safe_label("model-20250901"), "model-20250901")

    def test_truncated_credential_container_does_not_leak(self):
        self.assertEqual(redact('{"api_keys":["FAKE-FIRST","FAKE-NO-END'), '{"api_keys":"<redacted>"')


class FallbackLoggingTests(unittest.IsolatedAsyncioTestCase):
    def test_dedup_logs_without_timestamp_value(self):
        record = {"dedupe_key": "d", "created_at": "fake_timestamp_secret"}
        with self.assertLogs(dedup.logger, "DEBUG") as logs:
            self.assertFalse(dedup.is_duplicate_request([record], dedupe_key="d", now=100.0))
        self.assertIn("时间戳", logs.output[0])
        self.assertNotIn("fake_timestamp_secret", logs.output[0])

    async def test_reference_path_and_converter_fallback_only_log_types(self):
        async def failure():
            raise RuntimeError("fake_converter_secret")

        planner = references.ReferencePlanner(max_upload_bytes=lambda: 1024)
        with self.assertLogs(references.logger, "DEBUG") as logs:
            with patch.object(Path, "resolve", side_effect=OSError("fake_path_secret")):
                self.assertIsNone(planner._path_of(SimpleNamespace(path="test.png")))
                self.assertIsNone(planner._read_path(Path("test.png")))
            self.assertIsNone(await planner._convert_component_to_path(SimpleNamespace(convert_to_file_path=failure)))
        self.assertEqual(len(logs.output), 3)
        self.assertIn("OSError", logs.output[0])
        self.assertIn("RuntimeError", logs.output[2])
        self.assertNotIn("fake_", "\n".join(logs.output))
