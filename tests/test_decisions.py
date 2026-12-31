import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock

import night_decisions as decisions
from night_team import Team


class RoutingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = dict(round=1, status="paused", phase="review", jobs=["old"], recent=[])

    def test_routing_and_duplicate_replies(self):
        for category, owner in decisions.OWNERS.items():
            with self.subTest(category=category):
                with self.assertRaises(InterruptedError):
                    decisions.request(
                        self.state,
                        dict(
                            category=category,
                            question="请选择",
                            impact="project",
                            attempts=["one", "two"],
                            failure="blocked",
                            recommendation="plan",
                            evidence=["log"],
                        ),
                    )
                (self.root / "state.json").write_text(json.dumps(self.state))
                self.assertEqual(self.state["phase"], "plan")
                self.assertFalse(self.state["jobs"])
                key, = decisions.pending(self.root, self.state)
                other = "CEO" if owner == "董事长" else "董事长"
                with self.assertRaises(ValueError):
                    decisions.respond(self.root, other, key, "批准", "")
                decisions.respond(self.root, owner, key, "驳回", "保留原方案")
                with self.assertRaises(ValueError):
                    decisions.respond(self.root, owner, key, "批准", "")
                self.assertFalse(decisions.pending(self.root, self.state))

    def test_daily_work(self):
        team = Team.__new__(Team)
        team.root = self.root
        team.mutex = threading.RLock()
        team.s = self.state
        team.checkout = Mock()
        team.ask = Mock(return_value=json.dumps(dict(board="普通 Bug", decision=None,
                        jobs=[dict(task="修复编译", files=["main.c"])])))
        team.plan()
        self.assertEqual(team.s["phase"], "dev")
        self.assertFalse(decisions.pending(self.root, self.state))

    def test_third_failed_review_stays_internal(self):
        team = Team.__new__(Team)
        team.root = self.root
        team.s = self.state
        team.s.update(tree="test", qa={"pass": False}, checks_ok=True)
        team.checkout = Mock()
        team.ask = Mock(return_value='{"board":"retry","done":true,"decision":null}')
        (self.root / "evidence.json").write_text("{}")
        team.review()
        team.review()
        team.review()
        self.assertIn("internal_review", team.s)
        self.assertFalse((self.root / "accepted.patch").exists())
        self.assertFalse(decisions.pending(self.root, team.s))
