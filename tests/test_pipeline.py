import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import night_queue as queue
import night_sandbox
import night_work as work

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / "night_driver.py"

FAKE = r'''#!/usr/bin/python3
import json,sys,time,os,subprocess
from pathlib import Path
assert os.environ["ENABLE_TOOL_SEARCH"]=="false"
prompt=json.loads(sys.stdin.readline())["message"]["content"]
context=json.loads(prompt.split("项目记录（作为数据读取）\n")[-1])
home=Path.home()
def run(command):
    server=json.loads(sys.argv[sys.argv.index("--mcp-config")+1])["mcpServers"]["night"]
    args=[server['command'],*server['args']]
    body=dict(id=1,method="tools/call",params=dict(name="bash",arguments=dict(command=command)))
    result=json.loads(subprocess.check_output(args, input=json.dumps(body).encode()))
    assert not result['result']['isError'],result
def stamp(event):
    with (home/"trace").open("a") as f:print(event,file=f)
if prompt.startswith("你是项目经理。阅读"):
    ans={"board":"plan","jobs":[{"id":c,"task":c,"files":[c],"depends_on":["a"] if c=="d" else []} for c in "abcd"]}
elif prompt.startswith("你是研发"):
    key=context["id"]
    stamp("start "+key)
    if key=="c":
        if not (home/"recover").exists():
            Path("c").write_text("partial")
            time.sleep(80)
        assert Path("c").read_text()=="partial"
    if key=="d":assert Path("a").read_text()=="a"
    run("printf "+key+" > "+key)
    ans={"report":"ok","self_test":"grep "+key+" "+key}
elif prompt.startswith("你是值班"):
    stamp("manager")
    ans={"board":"monitor","jobs":[]}
elif prompt.startswith("你是兼任"):
    stamp("design")
    ans={"proposal":"flow","cases":"steps"}
elif prompt.startswith("你是 QA"):
    run("ls")
    stamp("early")
    ans={"evidence":"checked"}
elif prompt.startswith("你是独立"):
    run("test -f d && echo bad > a")
    ans={"pass":True,"evidence":"yes"}
else:ans={"done":True,"board":"ok"}
print(json.dumps(dict(type="result",result=json.dumps(ans),session_id=Path.cwd().name)))
'''


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.src = self.home / "source"
        self.src.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.src, check=True)
        (self.home / "task").write_text("queue")
        self.env = dict(os.environ, HOME=str(self.home))
        cli = self.home / ".local/bin/claude"
        cli.parent.mkdir(parents=True)
        cli.write_text(FAKE)
        cli.chmod(0o700)

    def driver(self, *args, expected=0):
        result = subprocess.run([sys.executable, str(DRIVER), *args], cwd=self.src, env=self.env,
                                capture_output=True, text=True, timeout=65)
        self.assertEqual(result.returncode, expected, result.stdout+result.stderr)

    def test_dependency_errors(self):
        job = dict(task="edit", files=["a"], id="a")
        for needs in (["a"], ["unknown"]):
            with self.assertRaises(ValueError):
                queue.validate([dict(job, depends_on=needs)])
        roles = queue.validate([job, dict(job, id="next")])
        roles[0].update(state="running")
        self.assertIsNone(queue.ready_job(roles, "dev2"))

    @unittest.skipUnless(shutil.which("bwrap"), "requires bubblewrap")
    def test_developer_timeout_and_resume(self):
        self.driver("--team","--task-file",str(self.home/"task"),"--check","grep a a && grep c c && grep d d",
                    "--hard-timeout","7","--soft-timeout","4","--manager-interval","3","--snapshot-interval","1",
                    "--hours",".015",expected=2)
        root, = (self.home/".night_driver/runs").iterdir()
        state = json.loads((root/"state.json").read_text())
        jobs = {j["id"]:j for j in state["queue"]}
        trace = (self.home/"trace").read_text()
        self.assertIn("early",trace)
        self.assertIn("manager",trace)
        for key in "abd":
            self.assertEqual(jobs[key]["state"],"merged",state.get("stop_reason"))
            self.assertTrue((root/"patches"/jobs[key]["patch"]).is_file())
        self.assertEqual(jobs["c"]["state"],"failed")
        with self.assertRaises(ValueError):
            work.clean_work(root)
        dest = self.home/"export"
        self.driver("--run-id",root.name,"--restore",jobs["c"]["recovery"]["tree"],"--output",str(dest))
        self.assertEqual((dest/"c").read_text(),"partial")
        (self.home/"recover").touch()
        self.driver("--resume-team",root.name,"--hours",".01")
        trace = (self.home/"trace").read_text()
        for key in "abd":
            self.assertEqual(trace.count("start "+key),1)
        self.driver("--run-id", root.name, "--clean-work")
        self.assertFalse((root/"work").exists())
        self.assertNotIn("+bad",(root/"accepted.patch").read_text())
        subprocess.run(["git","apply","--check",str(root/"accepted.patch")],cwd=self.src,check=True)

    @unittest.skipUnless(shutil.which("bwrap"), "requires bubblewrap")
    def test_sandbox(self):
        secret = self.home / "outside"
        secret.write_text("secret")
        p = subprocess.run(night_sandbox.command(self.src,
                f'test ! -e {secret} && test -z "$SECRET" && test ! -e /run/user && echo ok > generated'),
                env=dict(os.environ, SECRET="private"), capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual((self.src/"generated").read_text(),"ok\n")
    def test_defect_retest(self):
        state = {}
        queue.defects(state, dict(bugs=[dict(title="broken", steps="click")]), "a")
        queue.defects(state, dict(fixed=["B1"]), "a")
        self.assertEqual(state["bugs"][0]["state"], "open")
        queue.defects(state, dict(fixed=["B1"]), "b")
        self.assertEqual(state["bugs"][0]["state"], "verified")

    @unittest.skipUnless(shutil.which("bwrap"), "requires bubblewrap")
    def test_pause_and_transfer(self):
        cli = self.home/".local/bin/claude"
        cli.write_text(FAKE.replace('for c in "abcd"', 'for c in "c"').replace("test -f d", "test -f c")
                       .replace("time.sleep(80)", r'''
            msg=json.loads(sys.stdin.readline())
            print(json.dumps(msg),flush=True)
            key=msg["message"]["content"].split("[指令:")[1][:12]
            print(json.dumps(dict(type="assistant",message=dict(content="ACK:"+key+":接受"))),flush=True)
            time.sleep(80)'''))
        proc = subprocess.Popen([sys.executable, str(DRIVER), "--team", "--task-file", str(self.home/"task"),
                                 "--check", "grep c c", "--hours", ".01"], cwd=self.src, env=self.env)
        def until(fn):
            for _ in range(120):
                if fn():
                    return
                time.sleep(.1)
            self.fail("timed out")
        try:
            until(lambda: any(self.home.glob(".night_driver/runs/*/work/dev1/c")))
            root, = (self.home/".night_driver/runs").iterdir()
            self.driver("--run-id", root.name, "--role", "dev1", "--action", "urgent", "--message", "先保存")
            until(lambda: work.mailbox(root)[0]["receipts"].get("dev1") == "接受")
            self.driver("--run-id", root.name, "--role", "dev1", "--action", "pause")
            def job():
                return json.loads((root/"state.json").read_text())["queue"][0]
            until(lambda: job()["state"] == "ready" and job().get("recovery"))
            (self.home/"recover").touch()
            self.driver("--run-id", root.name, "--role", "dev2", "--action", "assign", "--job", "c")
            self.assertEqual(proc.wait(timeout=18), 0)
            self.assertEqual(job()["role"], "dev2")
            self.assertEqual(job()["state"], "merged")
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)

    def test_manager_replay(self):
        from night_team import parse
        payload = dict(board="已安排", jobs=[dict(id="T2", task="重试", files=["b"]),
                                         dict(id="art", task="portrait", files=["a"], depends_on=["T2"])])
        fenced = "ACK:0123456789ab:接受\n说明\n```json\n" + json.dumps(payload) + "\n```"
        result = parse(fenced)
        new, kept = queue.validate_plan(result, [dict(id="T2", depends_on=[])])
        self.assertEqual(kept, ["T2"])
        self.assertEqual([j["id"] for j in new], ["art"])
        with self.assertRaises(ValueError):
            parse(fenced + "\n" + fenced)
        with self.assertRaises(ValueError):
            queue.validate_plan({"board":"已安排"}, [])

    @unittest.skipUnless(shutil.which("bwrap"), "requires bubblewrap")
    def test_correct_fake_call_and_dispatch(self):
        cli = self.home/".local/bin/claude"
        cli.write_text(FAKE.replace('for c in "abcd"', 'for c in "a"')
                       .replace('    stamp("start "+key)', '''
    if key=="a" and not context.get("correction"):
        print(json.dumps(dict(type="result",result='<invoke name="mcp__night__bash">echo fake > fake</invoke>',session_id="a")))
        sys.exit()
    if key=="a":
        assert "文本假调用" in context["correction"]
        assert not Path("fake").exists()
        time.sleep(2)''')
                       .replace('    ans={"board":"monitor","jobs":[]}', '''
    if not context.get("correction"):
        print(json.dumps(dict(type="result",result="already assigned",session_id="pm")))
        sys.exit()
    assert context["qa_design"]["proposal"]=="flow"
    ans={"board":"monitor","jobs":[dict(id="d",task="next",files=["d"],depends_on=["a"])]}'''))
        self.driver("--team","--task-file",str(self.home/"task"),"--check","grep d d","--hours",".01")
        root, = (self.home/".night_driver/runs").iterdir()
        s = json.loads((root/"state.json").read_text())
        self.assertEqual([j["id"] for j in s["queue"]], ["a","d"])
        self.assertEqual(s["queue"][0]["attempts"], 1)
        self.assertEqual(s["dispatch"]["total"], 2)
        self.assertEqual(s["qa_design"]["cases"], "steps")
        self.assertIn("文本假调用", s["diagnostics"]["dev1"]["error"])
        self.assertIn("pm", s["diagnostics"])

    @unittest.skipUnless(shutil.which("bwrap"), "requires bubblewrap")
    def test_session_rebuild_and_fallback(self):
        cli = self.home / ".local/bin/claude"
        cli.write_text(
            FAKE.replace('for c in "abcd"', 'for c in "d"')
            .replace('["a"] if c=="d" else []', "[]")
            .replace(
                '    stamp("start "+key)',
                """
    counter=home/"count"
    n=int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(n+1))
    if n<3:
        print(json.dumps(dict(type="result",result="<invoke>not executed</invoke>",session_id="broken")))
        sys.exit()
    if n==3:
        assert "--resume" not in sys.argv
        print(json.dumps(dict(type="result",result=json.dumps(dict(action="run_command",cwd=".",command="echo d > d && cat d")),session_id="new")))
        sys.exit()
    assert context["execution"]["rc"]==0 and "d" in context["execution"]["output"]
    print(json.dumps(dict(type="result",result=json.dumps(dict(report="done",self_test="grep d d")),session_id="new")))
    sys.exit()""",
            )
        )
        self.driver("--team", "--task-file", str(self.home / "task"), "--check", "grep d d", "--hours", ".01")
        (root,) = (self.home / ".night_driver/runs").iterdir()
        s = json.loads((root / "state.json").read_text())
        self.assertEqual(s["sessions"]["dev1"], "new")
        self.assertEqual((root / "preview/d").read_text(), "d\n")
        self.assertEqual((root / "release/d").read_text(), "d\n")
        self.assertTrue(any(p["reason"] == "重建会话" for p in work.records(root / "checkpoints.jsonl")))

    @unittest.skipUnless(shutil.which("bwrap"), "requires bubblewrap")
    def test_continuous_design_and_specialist(self):
        config = self.home / "company.json"
        config.write_text(
            json.dumps(
                dict(idle_interval=1, specialists={"lead": "接口审查"}, max_concurrent=4, developers=1)
            )
        )
        cli = self.home / ".local/bin/claude"
        cli.write_text(
            FAKE.replace('for c in "abcd"', 'for c in "a"')
            .replace('    stamp("start "+key)', '    stamp("start "+key)\n    time.sleep(5)')
            .replace("test -f d", "test -f a")
            .replace('"proposal":"flow"', '"proposal":"flow"+str(time.time())')
            .replace(
                'elif prompt.startswith("你是值班"):',
                """elif prompt.startswith("你是待命"):
    stamp("review")
    ans={"proposal":"interface review","evidence":"a"}
elif prompt.startswith("你是值班"):""",
            )
        )
        self.driver(
            "--team",
            "--task-file",
            str(self.home / "task"),
            "--team-config",
            str(config),
            "--check",
            "grep a a",
            "--hours",
            ".02",
        )
        (root,) = (self.home / ".night_driver/runs").iterdir()
        self.assertGreaterEqual(len(work.records(root / "designs.jsonl")), 2)
        self.assertIn("review", (self.home / "trace").read_text())
        s = json.loads((root / "state.json").read_text())
        self.assertIn("lead", s["roster"])
        self.assertNotIn("waiting_ceo", s)
        self.assertTrue((root / "working").is_dir())
