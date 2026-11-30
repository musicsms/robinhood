"""Unit tests for modules.listen.enricher_audit."""

import json
import tempfile
import unittest
from pathlib import Path

from modules.listen.enricher_audit import EnricherAudit


class TestEnricherAudit(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_record_appends_jsonl_without_prompt_or_response_text(self):
        audit_path = self.tmp / "enricher_audit.jsonl"
        audit = EnricherAudit(audit_path)
        audit.record(
            model="grok-4.6",
            elapsed_ms=120,
            prompt_len=500,
            response_len=80,
            success=True,
            error=None,
            watchlist_id="w1",
            signature="abcdef1234567890",
        )
        lines = audit_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        data = json.loads(lines[0])
        self.assertEqual(data["model"], "grok-4.6")
        self.assertEqual(data["prompt_len"], 500)
        self.assertEqual(data["response_len"], 80)
        self.assertEqual(data["signature"], "abcdef123456")
        self.assertNotIn("prompt", data)
        self.assertNotIn("response", data)

    def test_audit_rotates_at_size_cap(self):
        audit_path = self.tmp / "enricher_audit.jsonl"
        audit = EnricherAudit(audit_path, max_bytes=120)
        for i in range(3):
            audit.record(
                model="grok-4.6",
                elapsed_ms=10 + i,
                prompt_len=100,
                response_len=20,
                success=True,
                error=None,
                watchlist_id="w1",
                signature=f"sig{i}",
            )
        rotated = list(self.tmp.glob("enricher_audit.*.jsonl.*"))
        self.assertTrue(len(rotated) >= 1)
        self.assertTrue(audit_path.exists())


if __name__ == "__main__":
    unittest.main()
