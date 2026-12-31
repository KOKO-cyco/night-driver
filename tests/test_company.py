import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import night_company as company
import night_decisions as decisions
import night_driver as driver
import night_queue as queue
import night_sandbox as sandbox
import night_versions as versions
import night_work as work


class CompanyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cwd = self.root / "work"
        self.cwd.mkdir()
        self.state = dict(
            queue=[dict(id="a", task="interface", state="running", role="dev1", depends_on=[])],
            round=1,
            activity={},
            tree="initial",
            total_cost_usd=0,
            model="mock",
            status="running",
        )
        driver.save_state(self.root, self.state)

    def mcp(self, role, name, **args):
        msg = dict(id=1, method="tools/call", params=dict(name="team_" + name, arguments=args))
        proc = subprocess.run(
            [sys.executable, sandbox.__file__, str(self.cwd), str(self.root / "log"), role, "ro"],
            input=json.dumps(msg),
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        event = json.loads(proc.stdout)
        if "error" in event:
            raise ValueError(event["error"])
        return json.loads(event["result"]["content"][0]["text"])

    def test_communication(self):
        self.assertIn("dev2", self.mcp("dev1", "list"))
        self.assertEqual(self.mcp("dev2", "tasks")[0]["owner"], "dev1")
        self.assertEqual(self.mcp("qa", "status")["jobs"][0]["id"], "a")
        msg = self.mcp("dev1", "send", to="dev2", text="Use ID or name?")
        with self.assertRaises(ValueError):
            self.mcp("dev2", "reply", id=msg["id"], text="ACK")
        with self.assertRaises(ValueError):
            self.mcp("dev3", "reply", id=msg["id"], text="I should not be here")
        self.mcp("dev2", "reply", id=msg["id"], text="Use species_id")
        self.assertEqual(self.mcp("dev1", "status")["messages"][-1]["text"], "Use species_id")
        self.assertFalse(company.pending(company.history(self.root), "dev2"))
        self.mcp("dev1", "help", to="qa", text="review")
        self.assertTrue(company.pending(company.history(self.root), "qa"))
        self.mcp("qa", "issue", to="dev1", text="wrong type", steps="start")
        self.mcp("dev1", "handover", to="dev2", job="a", text="transfer")
        self.mcp("dev3", "report", text="ready for testing")
        self.mcp("pm", "broadcast", to="all", text="check interfaces")
        team = SimpleNamespace(root=self.root, s=self.state, save=Mock())
        company.sync(team)
        company.sync(team)
        self.assertEqual(len(team.s["bugs"]), 1)
        self.assertEqual(team.s["bugs"][0]["owner"], "dev1")
        self.assertEqual(team.s["bugs"][0]["steps"], "start")
        self.assertTrue(team.s["manager_event"])

    def test_share_authorization(self):
        (self.cwd / "file").write_text("abc")
        msg = self.mcp("dev1", "share", to="dev2", text="contract", path="file")
        self.assertEqual(self.mcp("dev2", "read", id=msg["id"]), "abc")
        with self.assertRaises(ValueError):
            self.mcp("dev3", "read", id=msg["id"])
        (self.cwd / "link").symlink_to(self.root / "state.json")
        for path in ["../state.json", "link", "/etc/passwd"]:
            with self.assertRaises(ValueError):
                self.mcp("dev1", "share", to="dev2", text="bad", path=path)

    def test_idle_chat_recovery_and_pause(self):
        cli = self.root / "cli"
        cli.write_text("""#!/usr/bin/python3
import json,sys,os
from pathlib import Path
p=Path(os.environ["TEST_ROOT"])/"started"
q=sys.stdin.read()
if not p.exists():
    p.touch()
    print(json.dumps(dict(result="ACK")))
else:
    print(json.dumps(dict(result="继续上次接口检查" if "上一条" in q and "正在核对数据接口" in q else "正在核对数据接口")))
""")
        cli.chmod(0o700)
        self.state["paused_roles"] = {"dev3": True}
        team = SimpleNamespace(
            s=self.state,
            root=self.root,
            stop=threading.Event(),
            slots=threading.BoundedSemaphore(1),
            options=dict(reply_timeout=0.15, message_interval=0.03),
            mutex=threading.RLock(),
            task="project",
            claude=str(cli),
            env=dict(os.environ, TEST_ROOT=str(self.root)),
            save=Mock(),
            log=Mock(),
        )
        thread = threading.Thread(target=company.chat_loop, args=(team,))
        first = company.post(self.root, self.state, "董事长", "dev3", "进度如何？", "chair")
        thread.start()
        try:
            time.sleep(0.12)
            self.assertFalse((self.root / "started").exists())
            self.state["paused_roles"].clear()
            for i in range(2):
                end = time.monotonic() + 5
                while time.monotonic() < end and company.pending(company.history(self.root), "dev3"):
                    time.sleep(0.05)
                events = company.history(self.root)
                if i == 0:
                    self.assertEqual(events[-1]["parent"], first["id"])
                    company.post(self.root, self.state, "董事长", "dev3", "继续上一条", "chair")
                else:
                    self.assertEqual(events[-1]["text"], "继续上次接口检查")
            self.assertEqual(work.records(self.root / "receipts.jsonl")[-1]["status"], "已回复")
        finally:
            team.stop.set()
            thread.join(3)

    def test_ordinary_errors_never_escalate(self):
        for kind in ["反复返工", "技术路线调整", "编译失败", "接口冲突", "工具调用失败"]:
            decisions.request(self.state, dict(category=kind, question="fix"))
            self.assertNotIn("waiting_ceo", self.state)
        with self.assertRaises(ValueError):
            decisions.request(
                self.state, dict(category="核心技术难题", question="fix", attempts=["one", "one"])
            )
        self.state.update(
            ceo_session="00000000-0000-0000-0000-000000000000",
            requests={"a": dict(category="架构重构", question="approve")},
        )
        with patch("night_decisions.subprocess.run") as send:
            send.return_value.returncode = 0
            send.return_value.stderr = b""
            decisions.notify(self.root, self.state, "a")
            self.assertIn("冷却", decisions.notify(self.root, self.state, "a"))
            send.assert_called_once()
        self.assertIn("证据文件路径", (self.root / "decision-a.md").read_text())

    def test_preview_last_good(self):
        team = SimpleNamespace(
            root=self.root,
            options={"preview_command": ""},
            batch="test",
            s={"checks": ["build"]},
            output=Mock(return_value="checked"),
            check=Mock(side_effect=[0, 1]),
        )

        def materialize(root, tree, dest):
            dest.mkdir()
            (dest / "image.png").write_text(tree)

        with patch.object(work, "materialize", side_effect=materialize):
            self.assertTrue(versions.integrate(team, "first", {})["ok"])
            self.assertFalse(versions.integrate(team, "bad", {})["ok"])
        self.assertEqual((self.root / "preview/image.png").read_text(), "first")

    def test_task_priority(self):
        jobs = queue.validate(
            [dict(id=k, files=[k], task=k, priority=p) for k, p in [("a", 5), ("b", 3), ("c", 1)]]
        )
        self.assertEqual(queue.ready_job(jobs, "dev1")["id"], "c")
        jobs[2]["state"] = "running"
        self.assertEqual(queue.ready_job(jobs, "dev2")["id"], "b")

    def test_ceo_only_explicit_private_request(self):
        self.state["ceo_session"] = "00000000-0000-0000-0000-000000000000"
        with self.assertRaises(ValueError):
            company.post(self.root, self.state, "dev1", "ceo", "ordinary review")
        msg = company.post(self.root, self.state, "董事长", "all", "工作进度", "chair")
        self.assertNotIn("ceo", msg["recipients"])
        with patch("night_decisions.subprocess.run") as send:
            send.return_value.returncode = 0
            self.assertEqual(decisions.chair_message(self.root, self.state, msg), "拒绝")
            send.assert_not_called()
            private = company.post(self.root, self.state, "董事长", "ceo", "请评估架构", "chair")
            self.assertEqual(decisions.chair_message(self.root, self.state, private), "已入队")
            send.assert_called_once()
            company.reply(self.root, self.state, "ceo", private["id"], "建议保持现有架构")
            self.assertFalse(company.pending(company.history(self.root), "ceo"))
