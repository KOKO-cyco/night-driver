import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from night_team import Team, AUDIT
import night_decisions as decisions


class QualityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        team = self.team = Team.__new__(Team)
        team.mutex = threading.RLock()
        team.root = Path(temp.name)
        team.task = "player"
        team.batch = "001-ceo-aabbcc"
        team.s = dict(niuma=True, phase="review", round=1, tree="abc", recent=[],
                      checks_ok=True, qa={"pass": True})
        team.checkout = Mock(return_value=team.root)
        team.patch = Mock(return_value=b"patch")
        team.ask = Mock(return_value='{"board":"verified","done":true}')
        (team.root / "evidence.json").write_text("{}")
        self.output = team.root / "accepted.patch"
        team.s.update(status="running", ceo_session=decisions.thread_id())

    def reach_ceo(self):
        team = self.team
        team.review()
        self.assertFalse(self.output.exists())
        self.assertEqual(team.s["phase"], "audit")
        team.ask.return_value = '{"pass":true,"report":"checked edges"}'
        team.audit()
        self.assertIs(team.ask.call_args.args[2], AUDIT)
        self.assertEqual(team.s["phase"], "ceo")
        self.assertFalse(self.output.exists())

    def verdict(self, approved):
        with self.assertRaises(InterruptedError):
            self.team.audit()
        self.team.save()
        key = self.team.s["waiting_ceo"]
        decisions.respond(self.team.root, "CEO", key, "批准" if approved else "驳回", "CEO feedback")
        self.team.wait_for_ceo()
        self.team.audit()

    def test_approval(self):
        self.reach_ceo()
        self.verdict(True)
        self.assertEqual(self.output.read_bytes(), b"patch")
        self.assertEqual(self.team.s["phase"], "done")

    def test_ceo_return(self):
        self.reach_ceo()
        self.verdict(False)
        self.assertEqual(self.team.s["phase"], "plan")
        self.assertIn("CEO feedback", self.team.s["board"])
        self.assertFalse(self.output.exists())

    def test_pm_return(self):
        self.team.review()
        self.team.ask.return_value = '{"pass":false,"report":"missing edge"}'
        self.team.audit()
        self.assertEqual(self.team.s["phase"], "plan")
        self.assertFalse(self.output.exists())

    def test_repeated_return(self):
        self.team.s["recent"] = ["previous"] * 4
        for attempt in range(3):
            self.team.ask.return_value = '{"board":"verified","done":true}'
            self.team.review()
            self.team.ask.return_value = '{"pass":false,"report":"missing edge"}'
            if attempt == 2:
                with self.assertRaisesRegex(InterruptedError, "CEO"):
                    self.team.audit()
            else:
                self.team.audit()
        self.assertFalse(self.output.exists())

    def test_bad_response(self):
        self.reach_ceo()
        with self.assertRaises(InterruptedError):
            self.team.audit()
        self.team.save()
        with self.assertRaises(ValueError):
            decisions.respond(self.team.root, "CEO", self.team.s["waiting_ceo"], "批准", "")
        self.assertFalse(self.output.exists())

    def test_unavailable(self):
        self.reach_ceo()
        self.team.s["ceo_session"] = None
        with self.assertRaises(InterruptedError):
            self.team.audit()
        with patch("night_decisions.subprocess.run") as launch:
            with self.assertRaisesRegex(InterruptedError, "未绑定"):
                self.team.wait_for_ceo()
            launch.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_normal(self):
        self.team.s.pop("niuma")
        self.team.review()
        self.assertEqual(self.output.read_bytes(), b"patch")
