import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import night_driver as driver
import night_team
import night_web


class RecallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "20261231-120000-team-abcdef"
        self.root.mkdir()
        env = patch.multiple(driver, BASE=str(base), RUNS_DIR=str(base),
                             GLOBAL_STOP=str(base / "stop"), find_claude=lambda: "claude")
        env.start()
        self.addCleanup(env.stop)
        self.state = dict(status="completed", phase="done", sessions={"pm": "old", "qa": "tester"},
                          model=None, checks=["true"], tree="version1", base="original",
                          round=3, qa={"pass": True}, checks_ok=True, total_cost_usd=1)
        driver.save_state(self.root, self.state)
        (self.root / "task.md").write_text("Pocket Waves")
        (self.root / "accepted.patch").write_text("first")

    def test_recall(self):
        with patch.object(night_team.Team, "run", autospec=True) as run, \
                patch("night_team.signal.signal"), patch("night_team.shutil.which", return_value="bwrap"), \
                patch("night_team.os.umask"):
            driver.main(["--resume-team", self.root.name, "--follow-up", "Add lyrics"])
            team = run.call_args.args[0]
        self.assertEqual(team.s["sessions"], self.state["sessions"])
        self.assertEqual(team.s["tree"], "version1")
        self.assertEqual(team.s["phase"], "plan")
        self.assertNotIn("qa", team.s)
        self.assertIn("Add lyrics", team.task)
        self.assertEqual((self.root / "deliveries/1/accepted.patch").read_text(), "first")
        self.assertFalse((self.root / "accepted.patch").exists())
        team.batch = "test"
        def reply(cmd, cwd, prefix, prompt, task):
            self.assertEqual(cmd[cmd.index("--resume")+1], "old")
            prefix.with_suffix(".out").write_text(json.dumps(
                dict(type="result", session_id="old", result="ok")))
            return 0
        with patch.object(team, "execute", side_effect=reply):
            team.ask("pm", self.root, night_team.PLAN, {})

    def test_history_and_guard(self):
        data = night_web.snapshot("", None)
        self.assertEqual(data["teams"][self.root.name]["title"], "Pocket Waves")
        self.assertEqual(data["members"], ["pm", "qa"])
        with patch("night_web.subprocess.run") as launch:
            self.assertTrue(night_web.resume_team(self.root, ""))
            with patch.object(driver, "is_running", return_value=True):
                self.assertTrue(night_web.resume_team(self.root, "task"))
            launch.assert_not_called()
