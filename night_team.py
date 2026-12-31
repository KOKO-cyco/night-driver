"""Claude 团队调度。每批研发从同一棵 Git 树开始，只有完整批次进入验收。"""
import concurrent.futures
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid

import night_driver as driver
import night_decisions as decisions


PLAN = """你是项目经理。阅读代码、任务、看板、老板指示与验收证据。挑出未完成项，明确各方向责任与验收条件。
每批最多三个独立任务，files 必须列出互斥的具体相对文件名（含新文件）。有依赖的任务分批安排。
可继续的工作优先安排。全部阻塞才返回空 jobs。
需要先验收现状时设置 verify 为 true 并返回空 jobs。只返回 JSON：
{"board":"逐项记录已完成、待办、阻塞及证据","jobs":[{"task":"具体任务","files":["src/a.c"]}],"decision":null,"verify":false}"""
DEV = """你是研发。只编辑分配的 files，遵守项目规范，不得削弱测试或改动验收标准。
无法运行命令，由独立测试阶段执行。汇报实际改动、风险和未完成项。"""
QA = """你是独立测试工程师。审查当前代码、累计差异和实际测试日志。逐项核对原始验收条件，
排查回归、遗漏、弱化断言和虚假通过。证据不足判失败。只返回 JSON：
{"pass":false,"evidence":"逐项证据、缺陷位置和复现方法"}"""
REVIEW = """你是项目经理。独立检查当前代码、累计差异、测试和 QA 证据。只有覆盖全部需求才允许完成。
缺项更新看板并准备返工。只返回 JSON：
{"done":false,"board":"逐项验收结果、证据和待办","decision":null}"""


QUALITY = """
牛马模式。对现有功能严格挑刺，逐项核对用户路径、异常恢复、边界、交互细节、资源释放与回归。
遵守最新授权范围和已撤回项。优先解决可复现、影响用户的问题，不扩大需求，不虚构缺陷或为改而改。
落实最近一次退回意见，给出验证证据，无法在授权内解决时按原决策流程上报。"""
AUDIT = """你是项目经理。常规验收已通过。换角度主动找反例，直接检查代码、测试断言与实际输出，
找出 QA 可能漏掉的问题。逐项写明检查路径、文件或测试依据、限制。发现缺陷或有明确收益的优化就退回，
给出触发条件、影响、改进方向和可验证标准。无可行动问题才上报 CEO。只返回 JSON：
{"pass":true,"report":"复查证据、遗留风险和建议，或退回要求"}""" + QUALITY
PLAN += decisions.POLICY
REVIEW += decisions.POLICY


def show(folder, state, running):
    if state["status"] == "running" and not running:
        state["status"] = "interrupted"
    for key in ("run_id", "ceo_session", "cwd", "status", "stop_reason", "until", "round", "phase",
                "total_cost_usd", "jobs", "board", "qa"):
        print(key, state.get(key, ""))
    print("目录", folder)
    for key, item in decisions.pending(Path(folder), state).items():
        print(item["owner"], key, item["category"], item["question"])


def git(cwd, *args, data=None):
    p = subprocess.run(["git", *args], cwd=cwd, input=data, capture_output=True)
    if p.returncode:
        raise RuntimeError(p.stderr.decode(errors="replace")[-1500:])
    return p.stdout


def relative(name):
    if not isinstance(name, str) or name in ("", ".") or Path(name).is_absolute() or             any(part in ("", ".", "..", ".git") for part in name.split("/")):
        raise ValueError(f"无效相对路径 {name!r}")
    return name


def parse(text):
    obj = json.loads(text.strip().removeprefix("```json").removeprefix("```").removesuffix("```"))
    if not isinstance(obj, dict):
        raise ValueError("需要 JSON 对象")
    return obj


class Team:
    def __init__(self, args, folder, state):
        self.args, self.root, self.s = args, folder, state
        self.repo = folder / "objects.git"
        self.work = folder / "work"
        self.stop = threading.Event()
        self.mutex = threading.Lock()
        self.claude = driver.find_claude()
        self.bwrap = shutil.which("bwrap")
        if not self.bwrap:
            raise SystemExit("团队验收需要 bubblewrap (bwrap)")
        self.env = os.environ.copy()
        settings = Path.home() / ".claude/settings.json"
        if settings.exists():
            for key, value in json.loads(settings.read_text()).get("env", {}).items():
                if key.startswith("ANTHROPIC_") or key in ("CLAUDE_CODE_DISABLE_TELEMETRY", "CLAUDE_CODE_NO_BROWSER"):
                    self.env.setdefault(key, value)
        self.deadline = driver.parse_deadline(args.until, args.hours)
        self.timeout = args.round_timeout
        self.task = state.get("follow_up") or (folder / "task.md").read_text()

    def save(self):
        driver.save_state(self.root, self.s)

    def log(self, msg):
        with (self.root / "driver.log").open("a") as f:
            print(driver.ts(), msg, file=f)
        driver.log(msg)

    def db(self, cwd, *args, data=None):
        return git(cwd, "--git-dir=" + str(self.repo), "--work-tree=" + str(cwd),
                   "-c", "core.autocrlf=false", *args, data=data)

    def snapshot(self):
        src = Path(self.s["cwd"])
        if self.root.is_relative_to(src):
            raise ValueError("快照目录不能位于源仓库中")
        if Path(git(src, "rev-parse", "--show-toplevel").decode().strip()) != src:
            raise ValueError("--cwd 必须是 Git 仓库根目录")
        names = set()
        for entry in git(src, "ls-files", "-sz").split(b"\0"):
            if not entry or entry.startswith(b"160000 "):
                continue
            path = src / os.fsdecode(entry.split(b"\t", 1)[1])
            if path.is_file() or path.is_symlink():
                names.add(path)
        for name in self.s["include"]:
            path = src / relative(name)
            if not path.exists() or not path.resolve().is_relative_to(src):
                raise ValueError(name)
            names.update(path.rglob("*") if path.is_dir() else [path])
        paths = []
        for p in names:
            rel = p.relative_to(src)
            if ".git" in rel.parts or p.is_dir() and not p.is_symlink():
                continue
            if p.is_symlink() and (os.path.isabs(os.readlink(p)) or not p.resolve().is_relative_to(src)):
                raise ValueError(f"不支持指向外部或绝对路径的链接 {rel}")
            paths.append(os.fsencode(rel))
        git(self.root, "init", "--bare", str(self.repo))
        self.db(src, "read-tree", "--empty")
        if paths:
            self.db(src, "--literal-pathspecs", "add", "-f", "--pathspec-from-file=-",
                    "--pathspec-file-nul", data=b"\0".join(paths))
        tree = self.db(src, "write-tree").decode().strip()
        self.s.update(base=tree, tree=tree, phase="plan")
        self.save()

    def checkout(self, role):
        path = self.work / role
        if path.exists():
            shutil.rmtree(path)
        path.mkdir(parents=True)
        self.db(path, "read-tree", self.s["tree"])
        self.db(path, "checkout-index", "-a")
        return path

    def patch(self):
        return self.db(self.root, "diff", "--binary", "--no-ext-diff", self.s["base"], self.s["tree"])

    def guard(self):
        if self.stop.is_set() or Path(driver.GLOBAL_STOP).exists():
            raise InterruptedError("stop")
        if driver.now() >= self.deadline:
            raise InterruptedError("deadline")

    def activity(self, role, task, status, **fields):
        with self.mutex:
            events = self.s.setdefault("activity", {})
            record = dict(at=time.time(), task=task, status=status, **fields)
            events[role] = record
            history = self.s.setdefault("history", [])
            history.append(dict(role=role, **record))
            del history[:-100]
            self.save()

    def execute(self, cmd, cwd, prefix, prompt=None, task=None):
        self.guard()
        self.log(f"启动 {prefix.name}")
        role = prefix.name.split("-")[-1] if prompt else "qa"
        task = task or "执行验收命令 " + cmd[-1]
        with prefix.with_suffix(".out").open("wb") as out, prefix.with_suffix(".err").open("wb") as err:
            start = time.monotonic()
            if prompt is not None:
                prefix.with_suffix(".prompt").write_text(prompt)
            with prefix.with_suffix(".prompt").open("rb") if prompt is not None else open(os.devnull) as inp:
                p = subprocess.Popen(cmd, cwd=cwd, stdin=inp, stdout=out, stderr=err,
                                     env=self.env if prompt is not None else None,
                                     start_new_session=True)
            status = "interrupted"
            try:
                self.activity(role, task, "running", pid=p.pid, log=prefix.name)
                while p.poll() is None:
                    self.guard()
                    if time.monotonic() - start >= self.timeout:
                        raise TimeoutError(f"{prefix.name} 超时")
                    time.sleep(.25)
                status = "failed" if p.returncode else "finished"
            except TimeoutError:
                status = "timeout"
                raise
            finally:
                if p.poll() is None:
                    for sig in (signal.SIGTERM, signal.SIGKILL):
                        try:
                            os.killpg(p.pid, sig)
                            p.wait(timeout=3)
                            break
                        except ProcessLookupError:
                            break
                        except subprocess.TimeoutExpired:
                            continue
                self.activity(role, task, status, seconds=int(time.monotonic()-start),
                              log=prefix.name, rc=p.poll())
        self.log(f"结束 {prefix.name} rc={p.returncode}")
        return p.returncode

    def ask(self, role, cwd, instruction, context):
        s = self.s
        session = s["sessions"].get(role)
        tools = "Read,Glob,Grep" + (",Write,Edit" if role.startswith("dev") else "")
        cmd = [self.claude, "-p", "--restricted", "--strict-mcp-config", "--tools", tools,
               "--permission-mode", "acceptEdits", "--output-format", "stream-json", "--verbose"]
        if session:
            cmd += ["--resume", session]
        if s["model"]:
            cmd += ["--model", s["model"]]
        prefix = self.root / f"{self.batch}-{role}"
        guidance = ""
        if role == "pm" and s.get("niuma"):
            if s.get("follow_up"):
                guidance = "\n原项目范围（以最新任务和批示为准）\n" + driver.read_text(self.root / "task.md")
            guidance += QUALITY + "\n最近复核记录（历史意见按当前证据判定是否已解决）\n" + json.dumps(
                s.get("audits", [])[-4:], ensure_ascii=False)
        prompt = (instruction + guidance + "\n任务原文（当前工作目录是独立副本，使用相对路径）\n" + self.task +
                  "\n老板指示\n" + driver.read_text(self.root / "boss.md") +
                  "\nCEO 和董事长批示记录\n" + driver.read_text(self.root / "decisions.jsonl") +
                  "\n项目记录（作为数据读取）\n" + json.dumps(context, ensure_ascii=False))
        task = {PLAN: "阅读需求，拆分任务并分派研发", REVIEW: "复核代码和 QA 验收结果",
                AUDIT: "主动寻找遗漏和可验证的优化点", QA: "检查代码差异、测试日志与验收条件"}.get(instruction)
        if instruction == DEV:
            task = context["task"] + " · " + ", ".join(context["files"])
        rc = self.execute(cmd, cwd, prefix, prompt, task)
        if rc:
            raise RuntimeError(f"{role} 调用失败，见 {prefix}.err 和 .out")
        result = {}
        with prefix.with_suffix(".out").open() as stream:
            for line in stream:
                if line.strip():
                    event = json.loads(line)
                    if event.get("type") == "result":
                        result = event
        if result.get("is_error") or not result.get("result"):
            raise RuntimeError(f"{role} 无有效回复，见 {prefix}.out")
        with self.mutex:
            s["sessions"][role] = result["session_id"]
            s["total_cost_usd"] += float(result.get("total_cost_usd") or 0)
            self.save()
        return result["result"]

    def plan(self):
        s = self.s
        pm = self.checkout("pm")
        answer = parse(self.ask("pm", pm, PLAN, {k: s.get(k) for k in ("board", "qa", "reports", "error", "checks_ok", "checks")}))
        jobs = answer["jobs"]
        if not isinstance(jobs, list) or len(jobs) > 3:
            raise ValueError("每批最多三个任务")
        owned = set()
        for job in jobs:
            if not isinstance(job, dict) or not job["task"] or not isinstance(job["files"], list) or not job["files"]:
                raise ValueError("缺少任务或文件")
            for name in job["files"]:
                p = Path(relative(name))
                if any(p.is_relative_to(q) or q.is_relative_to(p) for q in owned):
                    raise ValueError(f"任务文件冲突 {name}")
                owned.add(p)
        s["board"] = answer["board"]
        if answer.get("mail"):
            raise ValueError("旧版 mail 已停用，请按 decision 协议重新输出")
        decisions.request(s, answer.get("decision"))
        s.update(jobs=jobs, error="", reports=[])
        if not jobs and answer.get("verify") is not True:
            raise ValueError("没有可执行任务，请选择验收或提交明确的决策申请")
        s.update(round=s["round"]+1, phase="dev" if jobs else "qa")

    def develop(self):
        s = self.s
        dirs = [self.checkout(f"dev{i}") for i in range(1, len(s["jobs"])+1)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            calls = [pool.submit(self.ask, path.name, path, DEV, job)
                     for path, job in zip(dirs, s["jobs"])]
            reports = [c.result() for c in calls]
        self.guard()
        merged = self.checkout("merged")
        for path, job in zip(dirs, s["jobs"]):
            self.db(path, "read-tree", s["tree"])
            self.db(path, "add", "-Af", "--", ".")
            changed = self.db(path, "diff", "--cached", "--no-renames", "--name-only", "-z", s["tree"])
            extra = set(os.fsdecode(changed).split("\0")) - set(job["files"]) - {""}
            if extra:
                raise ValueError(f"{path.name} 越界修改 {extra}")
            diff = self.db(path, "diff", "--cached", "--binary", "--no-renames", s["tree"])
            if diff:
                self.db(merged, "apply", "--binary", "-", data=diff)
        self.db(merged, "read-tree", s["tree"])
        self.db(merged, "add", "-Af", "--", ".")
        tree = self.db(merged, "write-tree").decode().strip()
        s.update(tree=tree, reports=[r[-3000:] for r in reports], phase="qa")

    def verify(self):
        s = self.s
        checks = []
        path = self.checkout("test")
        for i, command in enumerate(s["checks"]):
            prefix = self.root / f"{self.batch}-test{i}"
            cmd = [self.bwrap, "--die-with-parent", "--unshare-pid", "--ro-bind", "/", "/",
                   "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                   "--bind", str(path), str(path), "--chdir", str(path),
                   "--setenv", "TMPDIR", "/tmp", "--setenv", "XDG_CACHE_HOME", "/tmp/cache",
                   "/bin/bash", "-o", "pipefail", "-c", command]
            rc = self.execute(cmd, path, prefix)
            checks.append(dict(command=command, rc=rc, stdout=driver.read_text(str(prefix)+".out")[-4000:],
                               stderr=driver.read_text(str(prefix)+".err")[-2000:]))
        shutil.rmtree(path)
        evidence = dict(board=s["board"], reports=s["reports"], checks=checks,
                        diff=self.patch().decode(errors="replace")[:24000])
        qa = parse(self.ask("qa", self.checkout("qa"), QA, evidence))
        if not isinstance(qa.get("evidence"), str) or not qa["evidence"].strip():
            raise ValueError("QA 缺少验收证据")
        s.update(qa=qa, checks_ok=all(x["rc"] == 0 for x in checks), phase="review")
        (self.root / "evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2))

    def review(self):
        s = self.s
        evidence = json.loads((self.root / "evidence.json").read_text())
        review = parse(self.ask("pm", self.checkout("pm"), REVIEW, dict(evidence, qa=s["qa"])))
        s["board"] = review["board"]
        if review.get("mail"):
            raise ValueError("旧版 mail 已停用，请按 decision 协议重新输出")
        decisions.request(s, review.get("decision"))
        if review.get("done") is True and s["qa"].get("pass") is True and s["checks_ok"]:
            if s.get("niuma"):
                s.update(phase="audit", recent=[])
            else:
                self.deliver()
        else:
            self.rework()

    def deliver(self):
        s = self.s
        if not s.get("checks_ok") or s.get("qa", {}).get("pass") is not True:
            raise ValueError("验收证据不完整")
        (self.root / "accepted.patch").write_bytes(self.patch())
        s.pop("quality_retry", None)
        s.update(phase="done", status="completed")

    def rework(self, *, quality=False):
        s = self.s
        s["phase"] = "plan"
        if quality:
            previous = s.get("quality_retry", {})
            count = previous.get("count", 0) if previous.get("tree") == s["tree"] else 0
            s["quality_retry"] = dict(tree=s["tree"], count=count + 1)
            if count + 1 >= 3:
                s.pop("quality_retry")
                decisions.request(s, dict(category="反复返工", question=(
                    "同一版本连续三次复核退回，请确认优化方向。\n" + s["board"][:1600])))
            return
        s["recent"].append(s["tree"])
        if len(s["recent"]) >= 3:
            decisions.request(s, dict(category="反复返工", question=(
                "连续三批未通过，是否调整技术方案？请复核最近一次 QA 和看板。\n"
                + str(s["qa"].get("evidence", ""))[:1600] + "\n" + str(s["board"])[:1200])))

    def audit(self):
        s = self.s
        evidence = json.loads((self.root / "evidence.json").read_text())
        evidence.update(board=s["board"], qa=s["qa"], audits=s.get("audits", [])[-4:])
        if s["phase"] == "audit":
            role = "pm"
            result = parse(self.ask(role, self.checkout(role), AUDIT, evidence))
        else:
            role = "ceo"
            last = s["audits"][-1]
            if last["role"] != "pm" or not last["pass"] or last["tree"] != s["tree"]:
                raise ValueError("缺少对应版本的经理复查")
            if not s.get("final_review"):
                key = uuid.uuid4().hex
                (self.root / "review.patch").write_bytes(self.patch())
                s.setdefault("requests", {})[key] = dict(
                    category="交付终审", question=last["report"], at=driver.ts(),
                    batch=s["round"], tree=s["tree"])
                s.update(final_review=key, waiting_ceo=key)
                raise InterruptedError("等待发起人终审")
            key = s["final_review"]
            if s["requests"][key]["tree"] != s["tree"]:
                raise ValueError("终审版本不匹配")
            reply = next((d for d in decisions.replies(self.root)
                          if d["key"] == key and d.get("actor") == "CEO"
                          and d.get("session") == s.get("ceo_session")), None)
            if not reply:
                raise InterruptedError("等待发起人终审")
            result = {"pass": reply["action"] == "批准", "report": reply["note"]}
            del s["final_review"]
        report = result.get("report")
        if type(result.get("pass")) is not bool or not isinstance(report, str) or not report.strip():
            raise ValueError("缺少明确的复核结论和依据")
        entry = {"role": role, "tree": s["tree"], "batch": s["round"], "at": driver.ts(),
                 "report": report.strip(), "pass": result["pass"]}
        if not result["pass"]:
            s.setdefault("audits", []).append(entry)
            s["board"] = ("CEO" if role == "ceo" else "经理") + "退回：" + report + "\n" + s["board"]
            self.rework(quality=True)
            return
        if role == "pm":
            s["phase"] = "ceo"
        else:
            self.deliver()
        s.setdefault("audits", []).append(entry)

    def wait_for_ceo(self):
        s = self.s
        key = s["waiting_ceo"]
        item = s["requests"][key]
        if key in decisions.pending(self.root, s):
            self.save()
            if not item.get("delivery") or item.pop("retry_delivery", False):
                item["delivery"] = decisions.notify(self.root, s, key)
                if not s.get("ceo_session") or item["delivery"] == "入队失败，已保留待办":
                    item["retry_delivery"] = True
                self.log(f"CEO {item['category']} {item['delivery']}")
                self.save()
            if not item["delivery"].startswith("已入队"):
                raise InterruptedError(item["delivery"])
            while key in decisions.pending(self.root, s):
                self.guard()
                self.stop.wait(2)
        del s["waiting_ceo"]
        self.save()

    def run(self):
        s = self.s
        s.update(driver_pid=os.getpid(), activity={}, status="running", until=str(self.deadline), stop_reason=None)
        self.save()
        self.log(f"团队启动 {self.root}")
        try:
            while s["phase"] != "done":
                self.guard()
                if s.get("waiting_ceo"):
                    self.wait_for_ceo()
                    continue
                if s["phase"] == "plan" and self.args.max_rounds and s["round"] >= self.args.max_rounds:
                    raise InterruptedError("max_rounds")
                self.batch = f"{s['round']:03}-{s['phase']}-{uuid.uuid4().hex[:6]}"
                try:
                    {"snapshot": self.snapshot, "plan": self.plan, "dev": self.develop,
                     "qa": self.verify, "review": self.review, "audit": self.audit, "ceo": self.audit}[s["phase"]]()
                except InterruptedError:
                    if not s.get("waiting_ceo"):
                        raise
                    self.save()
                    continue
                except (ValueError, KeyError, TypeError, TimeoutError, RuntimeError) as e:
                    if s["phase"] == "snapshot":
                        raise
                    s["error"] = str(e) or type(e).__name__
                    self.log(f"失败 {e}")
                    s["failures"] += 1
                    if s["failures"] >= 3:
                        raise InterruptedError(f"连续失败，需检查 {e}")
                    if s["phase"] == "dev":
                        s["phase"] = "plan"
                    self.save()
                    self.stop.wait(3)
                    continue
                if s["phase"] in ("plan", "done", "qa") and not s.get("error"):
                    s["failures"] = 0
                self.save()
                if self.work.exists():
                    shutil.rmtree(self.work)
        except InterruptedError as e:
            s.update(status="paused", stop_reason=str(e))
        except Exception as e:
            s.update(status="failed", stop_reason=str(e))
            raise
        finally:
            self.save()
            self.log(f"{s['status']} {s['stop_reason'] or ''}")
            (self.root / "final_report.txt").write_text(
                f"{s['status']} {s['stop_reason'] or ''}\n{s['board']}\n"
                f"验收命令通过 {s.get('checks_ok')}\nQA {s.get('qa', {}).get('evidence', '')}\n")
            if self.work.exists():
                shutil.rmtree(self.work)
        return 0 if s["status"] == "completed" else 2


def next_iteration(state, note):
    if state["phase"] != "done" or not note.strip() or not state["sessions"]:
        raise SystemExit("只有已交付且保留会话的团队可以追加需求")
    s = state.copy()
    for key in ("qa", "checks_ok", "jobs", "reports", "error", "requests"):
        s.pop(key, None)
    s.update(phase="plan", recent=[], failures=0, iteration=s.get("iteration", 1) + 1,
             follow_up="上一版已交付。在现有成果上完成本次新增需求，保留已有功能。旧批示仅作历史参考。\n" + note.strip())
    return s


def archive_delivery(root, state):
    dest = root / "deliveries" / str(state.get("iteration", 1))
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("state.json", "accepted.patch", "final_report.txt", "evidence.json", "decisions.jsonl"):
        if (root / name).is_file():
            shutil.copy2(root / name, dest / name)
    (dest / "task.md").write_text(state.get("follow_up") or (root / "task.md").read_text())


def run(args):
    if args.check and not all(c.strip() for c in args.check):
        raise SystemExit("验收命令不能为空")
    if args.round_timeout <= 0 or args.max_rounds < 0:
        raise SystemExit("超时必须为正，批次上限不能为负")
    if args.resume_team:
        if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-team-[a-f0-9]{6}", args.resume_team):
            raise SystemExit("无效团队编号")
        if args.task_file or args.cwd or args.include or args.team:
            raise SystemExit("恢复时沿用原始任务和快照")
        root = Path(driver.RUNS_DIR) / args.resume_team
        s = json.loads((root / driver.STATE_NAME).read_text())
        original = s.copy()
        if args.follow_up is not None:
            s = next_iteration(s, args.follow_up)
        elif s["phase"] == "done":
            raise SystemExit("已完成，请用 --follow-up 追加需求")
        if args.check:
            s["checks"] = args.check
            if s["phase"] == "review":
                s["phase"] = "qa"
        if args.model:
            s["model"] = args.model
        s.update(failures=0)
    else:
        task = driver.read_text(args.task_file or driver.DEFAULT_TASK_FILE).strip()
        if not task or not args.check:
            raise SystemExit("需要任务文件和至少一条非空 --check 验收命令")
        name = driver.now().strftime("%Y%m%d-%H%M%S-team-") + uuid.uuid4().hex[:6]
        root = Path(driver.RUNS_DIR) / name
        s = dict(mode="team", run_id=name, cwd=str(Path(args.cwd or ".").resolve()),
                 model=args.model, phase="snapshot", sessions={}, checks=args.check,
                 include=args.include or [], round=0, started_at=driver.ts(), board="",
                 total_cost_usd=0, recent=[], failures=0)
    try:
        if not args.resume_team:
            s["ceo_session"] = decisions.thread_id(args.ceo_session)
        elif args.ceo_session:
            owner = decisions.thread_id(args.ceo_session)
            if s.get("ceo_session") and s["ceo_session"] != owner:
                raise SystemExit("恢复或追加需求不能更换项目发起人")
            if not s.get("ceo_session") and s.get("final_review"):
                if s["final_review"] not in decisions.pending(root, s):
                    raise SystemExit("请先按原绑定完成本次终审")
            s["ceo_session"] = owner
    except ValueError:
        raise SystemExit("Codex 会话 ID 必须是 UUID")
    if args.niuma is not None:
        s["niuma"] = args.niuma
    if s.get("final_review") and (not s.get("niuma") or args.check):
        raise SystemExit("请先按原模式和验收命令处理本次终审")
    if s["phase"] in ("audit", "ceo") and (not s.get("niuma") or args.check):
        s["phase"] = "qa"
        s.pop("final_review", None)
    if args.dry_run:
        print(json.dumps(s, ensure_ascii=False, indent=2))
        print(PLAN + (QUALITY if s.get("niuma") else ""))
        return 0
    os.umask(0o077)
    root.parent.mkdir(parents=True, exist_ok=True)
    with open(Path(driver.BASE) / "driver.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("已有 night_driver 运行")
        if args.resume_team:
            current = json.loads((root / driver.STATE_NAME).read_text())
            if current != original:
                raise SystemExit("团队状态已变化，请刷新后重试")
            blocker = decisions.resume_blocker(root, s)
            if blocker:
                raise SystemExit(blocker)
        Path(driver.GLOBAL_STOP).unlink(missing_ok=True)
        if not args.resume_team:
            root.mkdir()
            (root / "task.md").write_text(task)
            for name in ("boss.md", "inbox.md"):
                (root / name).touch()
        team = Team(args, root, s)
        if args.follow_up is not None:
            archive_delivery(root, original)
            s.update(status="paused", stop_reason="追加需求已保存")
            team.save()
            (root / "accepted.patch").unlink(missing_ok=True)
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: team.stop.set())
        return team.run()
