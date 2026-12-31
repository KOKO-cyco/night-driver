import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import night_team
import night_web


class DriverTests(unittest.TestCase):
    def test_team_preview_without_credentials(self):
        with tempfile.TemporaryDirectory() as home:
            task = Path(home) / "task.md"
            task.write_text("Add a counter")
            result = subprocess.run(
                [sys.executable, "night_driver.py", "--team", "--task-file", str(task),
                 "--check", "make test", "--dry-run"],
                env=dict(os.environ, HOME=home), capture_output=True, text=True, check=True)
            config, _ = json.JSONDecoder().raw_decode(result.stdout)
            self.assertEqual(config["checks"], ["make test"])
            self.assertFalse((Path(home) / ".night_driver").exists())

    def test_assignment_paths(self):
        self.assertEqual(night_team.relative("src/main.c"), "src/main.c")
        for path in ("", "../outside", "/etc", "src/../test", ".git/config"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                night_team.relative(path)

    def test_web_only_reports_public_progress(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "session.jsonl"
            events = [{"type": "response_item", "payload": {
                "role": "assistant", "phase": phase,
                "content": [{"type": "output_text", "text": message}]}}
                for phase, message in [("commentary", "Working"), ("final_answer", "Done")]]
            log.write_text("\n".join(map(json.dumps, events)))
            self.assertEqual(night_web.ceo(log)["task"], "Working")
