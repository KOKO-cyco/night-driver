import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

import night_decisions as decisions
import night_driver as driver
import night_team
import night_web


class OwnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.owner = str(uuid.uuid4())
        self.other = str(uuid.uuid4())
        base = Path(tmp.name)
        self.root = base / "20261231-120000-team-abcd01"
        self.root.mkdir()
        self.state = dict(phase="plan", status="paused", round=1, ceo_session=self.owner,
                          sessions={"pm": "original"}, run_id=self.root.name)
        for p in (patch.dict(os.environ, CODEX_THREAD_ID=self.owner),
                  patch.multiple(driver, BASE=str(base), RUNS_DIR=str(base),
                                 GLOBAL_STOP=str(base / "STOP"))):
            p.start()
            self.addCleanup(p.stop)

    def preview(self, *args):
        with patch("builtins.print") as out:
            driver.main([*args, "--dry-run"])
            return json.loads(out.call_args_list[0].args[0])

    def test_capture_and_restore(self):
        task = self.root / "task.md"
        task.write_text("Task")
        new = self.preview("--team", "--task-file", str(task), "--check", "true")
        self.assertEqual(new["ceo_session"], self.owner)
        driver.save_state(self.root, self.state)
        os.environ["CODEX_THREAD_ID"] = self.other
        resumed = self.preview("--resume-team", self.root.name)
        self.assertEqual(resumed["ceo_session"], self.owner)
        with self.assertRaises(SystemExit):
            self.preview("--resume-team", self.root.name, "--ceo-session", self.other)
        self.state["phase"] = "done"
        updated = night_team.next_iteration(self.state, "follow up")
        self.assertEqual(updated["ceo_session"], self.owner)

    def test_route_to_original_session_and_wait(self):
        with self.assertRaises(InterruptedError):
            decisions.request(self.state, dict(category="技术路线调整", question="Do not forward raw data"))
        key = self.state["waiting_ceo"]
        team = night_team.Team.__new__(night_team.Team)
        team.mutex = threading.RLock()
        team.root, team.s = self.root, self.state
        team.guard = Mock()
        team.stop = Mock()
        def resolve(seconds):
            with patch.dict(os.environ, CODEX_THREAD_ID=self.other):
                with self.assertRaises(ValueError):
                    decisions.respond(self.root, "CEO", key, "批准", "wrong thread")
            decisions.respond(self.root, "CEO", key, "驳回", "keep scope")
        team.stop.wait.side_effect = resolve
        with patch("night_decisions.subprocess.run") as queue:
            queue.return_value.returncode = 0
            queue.return_value.stderr = b""
            team.wait_for_ceo()
            queue.assert_called_once()
            cmd = queue.call_args.args[0]
            self.assertEqual(cmd[:6], ["codex", "queue", "--thread", self.owner, "--resume", "--message"])
            self.assertIn(key, cmd[-1])
            self.assertNotIn("Do not forward raw data", cmd[-1])
        self.assertNotIn("waiting_ceo", team.s)
        self.assertEqual(decisions.replies(self.root)[0]["session"], self.owner)

    def test_dashboard_uses_project_owner(self):
        driver.save_state(self.root, self.state)
        with patch("night_web.session_file", return_value=None) as lookup:
            data = night_web.snapshot(self.root.name, Path("unrelated"))
            lookup.assert_called_once_with(self.owner)
            self.assertEqual(data["ceo_session"], self.owner)
            self.assertEqual(data["staff"]["ceo"]["status"], "offline")

    def test_chair_not_forwarded(self):
        with self.assertRaises(InterruptedError):
            decisions.request(self.state, dict(category="预算", question="Increase budget?"))
        self.assertNotIn("waiting_ceo", self.state)

    def test_resume_unsent_notification_without_bypassing_approval(self):
        with self.assertRaises(InterruptedError):
            decisions.request(self.state, dict(category="架构重构", question="Review"))
        key = self.state["waiting_ceo"]
        self.assertIsNone(decisions.resume_blocker(self.root, self.state))
        team = night_team.Team.__new__(night_team.Team)
        team.mutex = threading.RLock()
        team.root, team.s = self.root, self.state
        team.guard = Mock(side_effect=InterruptedError("deadline"))
        with patch("night_decisions.notify", return_value="已入队") as notify:
            with self.assertRaisesRegex(InterruptedError, "deadline"):
                team.wait_for_ceo()
            notify.assert_called_once()
        self.assertIn(key, decisions.resume_blocker(self.root, self.state))
        decisions.respond(self.root, "CEO", key, "批准", "OK")
        self.assertIsNone(decisions.resume_blocker(self.root, self.state))
        team.wait_for_ceo()
        self.assertNotIn("waiting_ceo", self.state)

    def test_retry_when_owner_bound_after_pause(self):
        self.state["ceo_session"] = None
        with self.assertRaises(InterruptedError):
            decisions.request(self.state, dict(category="技术路线调整", question="Review"))
        team = night_team.Team.__new__(night_team.Team)
        team.mutex = threading.RLock()
        team.root, team.s = self.root, self.state
        with self.assertRaisesRegex(InterruptedError, "未绑定"):
            team.wait_for_ceo()
        self.assertIsNotNone(decisions.resume_blocker(self.root, self.state))
        self.state["ceo_session"] = self.owner
        self.assertIsNone(decisions.resume_blocker(self.root, self.state))
