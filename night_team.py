"""Claude 团队调度。独立任务队列、可恢复工作区和最终验收。"""
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path

import night_company as company
import night_decisions as decisions
import night_driver as driver
import night_queue as scheduler
import night_sandbox
import night_versions as versions
import night_work as work
from night_runtime import RolePaused, Slots, Stream, configure

PLAN = """你是项目经理。阅读代码、任务、看板、老板指示与验收证据。挑出未完成项，明确各方向责任与验收条件。
尽量提前拆出可执行任务队列，为每项指定明确自测和交付标准。
可继续的工作优先安排。全部阻塞才返回空 jobs。
需要先验收现状时设置 verify 为 true 并返回空 jobs。只返回 JSON：
{"board":"逐项记录已完成、待办、阻塞及证据","jobs":[{"task":"具体任务","files":["src/a.c"]}],"decision":null,"verify":false}"""
QA = """你是独立测试工程师。审查当前代码、累计差异和实际测试日志。逐项核对原始验收条件，
独立使用 mcp__night__bash 编写执行测试、运行模拟器、复现缺陷，用 Read 看截图。
测试脚本只留在 QA 副本。不得修改生产文件或降低验收标准。复测所有未关闭缺陷。
排查回归、遗漏、弱化断言和虚假通过。证据不足判失败。只返回 JSON：
{"pass":false,"evidence":"逐项证据、缺陷位置和复现方法","bugs":[{"title":"标题","steps":"复现"}],"fixed":["复测通过的缺陷编号"]}"""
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
PLAN += scheduler.FORMAT + decisions.POLICY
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
    # Accept a single fenced payload surrounded by conversation, never a nested fragment.
    blocks = re.findall(r"(?is)```(?:json)?\s*(\{.*?\})\s*```", text)
    if len(blocks) > 1:
        raise ValueError("多份 JSON 有歧义，请只返回最终一份")
    if blocks:
        text = blocks[0]
    else:
        text = re.sub(r"(?m)^ACK:[a-f0-9]{12}:(?:已读|接受|拒绝|完成)[^\n]*$", "", text)
    obj = json.loads(text.strip())
    if not isinstance(obj, dict):
        raise ValueError("需要 JSON 对象")
    return obj


class Team:
    def __init__(self, args, folder, state):
        self.args, self.root, self.s = args, folder, state
        self.repo = folder / "objects.git"
        self.work = folder / "work"
        self.stop = threading.Event()
        self.chat_waiting = threading.Event()
        self.mutex = threading.RLock()
        self.locations = {}
        self.interrupts = set()
        self.options = state["options"]
        self.slots = Slots(self)
        self.checked = set()
        self.session_keys = {}
        self.devs = tuple(r for r in state["roster"] if r.startswith("dev"))
        self.interval = args.snapshot_interval
        self.manage_interval = args.manager_interval
        self.min_free = args.min_free_mb * 1024 ** 2
        self.claude = driver.find_claude()
        self.bwrap = shutil.which("bwrap")
        if not self.bwrap:
            raise SystemExit("团队验收需要 bubblewrap (bwrap)")
        self.env = os.environ.copy()
        # The restricted tool set is small. Expose it directly without DeferredToolPlaceholder.
        self.env["ENABLE_TOOL_SEARCH"] = "false"
        settings = Path.home() / ".claude/settings.json"
        if settings.exists():
            for key, value in json.loads(settings.read_text()).get("env", {}).items():
                if key.startswith("ANTHROPIC_") or key in ("CLAUDE_CODE_DISABLE_TELEMETRY", "CLAUDE_CODE_NO_BROWSER"):
                    self.env.setdefault(key, value)
        self.deadline = driver.parse_deadline(args.until, args.hours)
        self.timeout = args.hard_timeout or (args.round_timeout * 2)
        self.soft = args.soft_timeout or min(args.round_timeout, self.timeout * .75)
        self.task = state.get("follow_up") or (folder / "task.md").read_text()

    def save(self):
        with self.mutex:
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

    def controls(self):
        with self.mutex:
            s = self.s
            path = self.root / "messages.jsonl"
            if not path.exists():
                return
            count = s.get("control_cursor", 0)
            for msg in work.records(path)[count:]:
                count += 1
                s["control_cursor"] = count
                action = msg["action"]
                if action in ("message", "urgent"):
                    continue
                roles = company.roster(s) if msg["role"] == "all" else [msg["role"]]
                for role in roles:
                    status = "已执行"
                    if action in ("pause", "resume"):
                        s.setdefault("paused_roles", {})[role] = action == "pause"
                    else:
                        j = next((j for j in s.get("queue", []) if j["id"] == msg["job"]), None)
                        if not j or j["state"] == "merged" or s["phase"] != "dev":
                            status = "拒绝"
                        elif j["state"] == "running":
                            if action == "assign" and role != j["role"]:
                                self.interrupts.add(j["role"])
                                j["assigned"] = role
                            else:
                                status = "拒绝"
                        elif msg["sender"] == "项目经理" and j.get("last_retry") == [
                            role,
                            j.get("base"),
                            j.get("error"),
                        ]:
                            status = "拒绝重复重试，请切换方案"
                        else:
                            j["last_retry"] = [role, j.get("base"), j.get("error")]
                            j.update(state="ready", assigned=role, attempts=0)
                    work.receipt(self.root, msg["id"], role, status)
                self.save()

    def capture(self, role, path, reason):
        info = self.locations.get(role)
        if not info or not path.exists():
            return
        record = work.checkpoint(self.root, path, info["base"], role, info["job"], reason)
        record["attempt"] = info["attempt"]
        with self.mutex:
            self.s.setdefault("snapshots", {})[role] = record
            self.save()
        return record

    def checkout(self, role, tree=None, job="", recovery=None):
        path = self.work / role
        base = tree or self.s["tree"]
        attempt = next((j["attempt"] for j in self.s.get("queue", [])
                        if j["id"] == job and j.get("role") == role), "")
        meta = self.work / ("." + role + ".json")
        if path.exists():
            if role.startswith("dev") or role == "qa":
                if meta.is_file():
                    self.locations[role] = json.loads(meta.read_text())
                else:
                    self.locations[role] = dict(base=base, job="", attempt="")
                old = self.capture(role, path, "切换前")
                if role == "qa" and self.s.get("qa_pending") == old["base"] == base:
                    recovery = old
                if job and old["job"] == job and old["attempt"] and old["attempt"] == (recovery or {}).get("attempt"):
                    recovery = old
            shutil.rmtree(path)
        if role == "qa":
            self.s["qa_pending"] = base
        start = base
        if recovery:
            if base == recovery["base"]:
                start = recovery["tree"]
            else:
                files = next(j["files"] for j in self.s["queue"] if j["id"] == job)
                start = work.merge(self.root, base, work.delta(self.root, recovery["base"], recovery["tree"], files))
        work.materialize(self.root, start, path)
        info = dict(base=base, job=job, attempt=attempt)
        self.locations[role] = info
        driver.write_text(str(meta), json.dumps(info))
        return path

    def patch(self):
        return self.db(self.root, "diff", "--binary", "--no-ext-diff", self.s["base"], self.s["tree"])

    def guard(self):
        if self.stop.is_set() or Path(driver.GLOBAL_STOP).exists():
            raise InterruptedError("stop")
        if driver.now() >= self.deadline:
            raise InterruptedError("deadline")
        if shutil.disk_usage(self.root).free < self.min_free:
            raise InterruptedError("磁盘空间不足，已暂停")

    def activity(self, role, task, status, **fields):
        with self.mutex:
            events = self.s.setdefault("activity", {})
            record = dict(at=time.time(), task=task, status=status, **fields)
            events[role] = record
            history = self.s.setdefault("history", [])
            history.append(dict(role=role, **record))
            del history[:-100]
            self.save()

    def execute(self, cmd, cwd, prefix, prompt=None, task=None, role=None):
        role = role or prefix.name.split("-")[-1]
        self.controls()
        while self.s.get("paused_roles", {}).get(role):
            self.guard()
            if role.startswith("dev"):
                raise RolePaused(role)
            self.stop.wait(.5)
            self.controls()
        if not prompt:
            return Stream(self, role, prefix, cwd, prompt).run(cmd, task)
        while True:
            self.guard()
            if self.chat_waiting.is_set():
                self.stop.wait(0.2)
            elif self.slots.acquire(timeout=0.5):
                break
        try:
            self.controls()
            if role in self.interrupts or self.s.get("paused_roles", {}).get(role):
                raise RolePaused(role)
            return Stream(self, role, prefix, cwd, prompt).run(cmd, task)
        finally:
            self.slots.release()

    def check(self, path, command, prefix, role):
        return self.execute(night_sandbox.command(path, command), path, prefix, role=role,
                            task="执行自测 " + command if role != "qa" else "执行验收 " + command)

    def output(self, prefix):
        return "\n".join(driver.read_text(str(prefix) + ext)[-2500:] for ext in (".out", ".err"))

    def answer(self, role, cwd, instruction, context):
        logs = []
        attempt = commands = 0
        while True:
            try:
                raw = self.ask(role, cwd, instruction, context, logs)
                answer = parse(raw)
                if answer.get("action") == "run_command":
                    if instruction not in (scheduler.DEV, QA, scheduler.EARLY, scheduler.DESIGN):
                        raise ValueError("此岗位不允许执行命令")
                    commands += 1
                    if commands > 12:
                        raise RuntimeError("本次命令兜底达到上限，需汇报进展")
                    command = answer.get("command")
                    sub = answer.get("cwd", ".")
                    if (
                        not isinstance(command, str)
                        or not command.strip()
                        or len(command) > 16384
                        or not isinstance(sub, str)
                        or Path(sub).is_absolute()
                        or ".." in Path(sub).parts
                    ):
                        raise ValueError("需要非空 command 和副本内相对 cwd")
                    prefix = self.root / f"{self.batch}-{uuid.uuid4().hex[:6]}-fallback-{role}"
                    rc = self.check(
                        cwd, "cd -- " + shlex.quote(sub) + " && ( " + command + "\n)", prefix, role
                    )
                    output = self.output(prefix)
                    log = prefix.with_suffix(".commands")
                    work.append(
                        log, dict(command=command, cwd=sub, rc=rc, tail=output[-2000:], at=time.time())
                    )
                    logs.append(log)
                    with self.mutex:
                        self.s.setdefault("test_logs", {})[role] = log.name
                        self.save()
                    context = dict(context, execution=dict(command=command, rc=rc, output=output))
                    continue
                if instruction == PLAN or instruction.startswith(scheduler.MANAGE):
                    scheduler.validate_plan(
                        answer,
                        context.get("queue", []),
                        instruction == PLAN,
                        self.devs if hasattr(self, "devs") else scheduler.DEV_ROLES,
                    )
                elif instruction == scheduler.DESIGN:
                    if not all(isinstance(answer.get(k), str) and answer[k].strip() for k in ("proposal", "cases")):
                        raise ValueError("策划需要 proposal 和 cases 两项文本")
                elif instruction == scheduler.DEV:
                    if not answer.get("report") or not isinstance(answer.get("self_test"), str) or answer["self_test"].strip() in ("", "true", ":", "exit 0"):
                        raise ValueError("缺少 report 或 self_test 自测命令")
                elif instruction in (QA, scheduler.EARLY):
                    if not answer.get("evidence") or (instruction == QA and type(answer.get("pass")) is not bool):
                        raise ValueError("缺少 QA 证据或验收结论")
                    scheduler.defects({}, answer, "")
                    if answer.get("pass") or answer.get("fixed"):
                        if not any(c["rc"] == 0 for log in logs for c in work.records(log)):
                            raise ValueError("QA 无成功执行记录，无法通过或关闭缺陷")
                elif instruction in (REVIEW, AUDIT):
                    flag, detail = ("done", "board") if instruction == REVIEW else ("pass", "report")
                    if type(answer.get(flag)) is not bool or not answer.get(detail):
                        raise ValueError(f"需要布尔值 {flag} 和说明 {detail}")
                return answer
            except (KeyError, TypeError, ValueError, RuntimeError) as exc:
                reason = str(exc)[:500]
                attempt += 1
                self.log(f"{role} 输出校验失败 {attempt}/5 {reason}")
                with self.mutex:
                    self.s.setdefault("diagnostics", {})[role] = dict(
                        at=time.time(), error=reason, attempt=attempt
                    )
                    if attempt == 3 or isinstance(exc, RuntimeError):
                        self.s["sessions"].pop(self.session_keys.get(role, role), None)
                    self.save()
                if attempt == 3 and role != "pm":
                    self.capture(role, cwd, "重建会话")
                if attempt >= 5:
                    with self.mutex:
                        self.s["sessions"].pop(self.session_keys.get(role, role), None)
                    raise
                correction = f"校验失败 {reason}。保留工作，纠正后只返回完整 JSON 对象。"
                if attempt >= 2 and role != "pm":
                    correction += ' 可单独返回 {"action":"run_command","command":"pwd","cwd":"."}，查看结果后执行真正的自测。'
                if attempt in (2, 4):
                    try:
                        correction += " 独立诊断结果 " + night_sandbox.probe(self.root, role)
                    except (RuntimeError, subprocess.TimeoutExpired) as problem:
                        correction += str(problem)
                    if attempt == 4:
                        work.append(
                            self.root / "diagnosis.jsonl",
                            dict(role=role, at=time.time(), reason=reason, probe=correction),
                        )
                context = dict(context, correction=correction)

    def ask(self, role, cwd, instruction, context, logs=None):
        if logs is None:
            logs = []
        s = self.s
        if role not in self.checked:
            try:
                capability = night_sandbox.probe(self.root, role)
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                if role == "pm":
                    raise RuntimeError("项目经理的只读通信自检失败") from exc
                fallback = self.root / ("probe-" + role + ".fallback")
                result = night_sandbox.run(cwd, fallback, "test -r . && test -w . && command -v bash", 10)
                if result["isError"]:
                    raise RuntimeError("此岗位的沙箱自检失败") from exc
                capability = "MCP 自检失败，已验证结构化命令通道"
            self.checked.add(role)
            with self.mutex:
                s.setdefault("capabilities", {})[role] = dict(at=time.time(), result=capability)
                self.save()
        key = role
        if instruction in (scheduler.DESIGN, scheduler.EXPLORE):
            key = role + "-planning"
        elif instruction == QA:
            key = "qa-final"
        self.session_keys[role] = key
        session = s["sessions"].get(key)
        editable = role in (*self.devs, "qa") and instruction != scheduler.EXPLORE
        tools = "Read,Glob,Grep" + (",Write,Edit" if editable else "")
        cmd = [self.claude, "-p", "--restricted", "--strict-mcp-config", "--tools", tools,
               "--permission-mode", "acceptEdits", "--output-format", "stream-json", "--verbose",
               "--input-format", "stream-json", "--replay-user-messages"]
        if session:
            cmd += ["--resume", session]
        if s["model"]:
            cmd += ["--model", s["model"]]
        prefix = self.root / f"{self.batch}-{uuid.uuid4().hex[:6]}-{role}"
        configure(cmd, cwd, prefix, role, editable)
        with self.mutex:
            guidance = (
                company.GUIDE
                + "你的岗位 "
                + role
                + "\n"
                + json.dumps(company.directory(s), ensure_ascii=False)
            )
        guidance += (
            "\n近期沟通 "
            + json.dumps(company.visible(company.history(self.root), role)[-6:], ensure_ascii=False)[:6000]
        )
        guidance += "\n团队知识 " + driver.read_text(self.root / "knowledge.md")[-4000:]
        if role == "pm" and s.get("niuma"):
            if s.get("follow_up"):
                guidance = "\n原项目范围（以最新任务和批示为准）\n" + driver.read_text(self.root / "task.md")
            guidance += QUALITY + "\n最近复核记录（历史意见按当前证据判定是否已解决）\n" + json.dumps(
                s.get("audits", [])[-4:], ensure_ascii=False)
        if editable:
            guidance += '\n无法直接调用 Bash 时单独输出 {"action":"run_command","command":"实际命令","cwd":"."} 等待驱动返回执行结果。'
        if editable and instruction != scheduler.DESIGN:
            guidance += "\n使用离线沙箱 mcp__night__bash，工作目录 /workspace，与当前目录共享项目文件。用相对路径。必须实际执行测试并检查结果。使用原生 tool_use，禁止把 <invoke> 或工具参数作为文本发出。"
        prompt = (instruction + guidance + "\n任务原文（当前工作目录是独立副本，使用相对路径）\n" + self.task +
                  "\n老板指示\n" + driver.read_text(self.root / "boss.md") +
                  "\nCEO 和董事长批示记录\n" + driver.read_text(self.root / "decisions.jsonl") +
                  "\n项目记录（作为数据读取）\n" + json.dumps(context, ensure_ascii=False))
        task = {PLAN: "阅读需求，拆分任务并分派研发", REVIEW: "复核代码和 QA 验收结果",
                AUDIT: "主动寻找遗漏和可验证的优化点", QA: "检查代码差异、测试日志与验收条件"}.get(instruction)
        if instruction.startswith(scheduler.MANAGE):
            task = "检查进度、接口和阻塞，协调分派"
        if instruction == scheduler.EXPLORE:
            task = "交叉检查并向经理申请任务"
        if instruction == scheduler.DESIGN:
            task = "兼任策划，设计内容与验收用例"
        if instruction == scheduler.EARLY:
            task = "独立测试已合入模块"
        if instruction == scheduler.DEV:
            task = context["task"] + " · " + ", ".join(context["files"])
        try:
            rc = self.execute(cmd, cwd, prefix, prompt, task)
        except (TimeoutError, RolePaused):
            with self.mutex:
                s["sessions"].pop(key, None)
            raise
        if rc:
            raise RuntimeError(f"{role} 调用失败，见 {prefix}.err 和 .out")
        result = {}
        connection = None
        used = placeholder = False
        with prefix.with_suffix(".out").open() as stream:
            for line in stream:
                if line.strip():
                    event = json.loads(line)
                    if event.get("subtype") == "init":
                        connection = next((m["status"] for m in event.get("mcp_servers", []) if m["name"] == "night"), "未加载")
                    if event.get("type") == "user":
                        placeholder |= any(isinstance(x, dict) and x.get("is_error") and "DeferredToolPlaceholder" in str(x.get("content"))
                                           for x in event.get("message", {}).get("content", []))
                    if event.get("type") == "assistant":
                        used |= any(isinstance(x, dict) and x.get("type") == "tool_use" and x.get("name") == "mcp__night__bash"
                                    for x in event.get("message", {}).get("content", []))
                    if event.get("type") == "result":
                        result = event
        if result.get("is_error") or not result.get("result"):
            raise RuntimeError(f"{role} 无有效回复，见 {prefix}.out")
        with self.mutex:
            s["sessions"][key] = result["session_id"]
            s["total_cost_usd"] += float(result.get("total_cost_usd") or 0)
            self.save()
        if editable:
            log = prefix.with_suffix(".commands")
            commands = work.records(log)
            if commands:
                logs.append(log)
                with self.mutex:
                    s.setdefault("test_logs", {})[role] = log.name
                    self.save()
            if instruction == scheduler.DESIGN:
                return result["result"]
            try:
                request = json.loads(result["result"].strip())
                if isinstance(request, dict) and request.get("action") == "run_command":
                    return result["result"]
            except ValueError:
                pass
            if result.get("permission_denials") and not commands:
                raise ValueError("工具权限被拒绝，请使用允许的 mcp__night__bash")
            if placeholder and not commands:
                raise ValueError("DeferredToolPlaceholder 不是可执行工具，请直接使用 mcp__night__bash")
            if not commands and re.search(r"<(?:invoke|tool_call|function_calls)\b", result["result"], re.I):
                raise ValueError("检测到文本假调用。请实际调用 mcp__night__bash，等待 tool_result 后再提交")
            if not logs or (used and not commands):
                if connection and connection != "connected":
                    raise ValueError(f"night MCP 连接状态 {connection}，未收到执行记录")
                reason = "调用无回执，请检查 command 参数和工具错误" if used else f"没有真实工具调用，MCP 状态 {connection or '未知'}"
                raise ValueError(reason + "，请使用 mcp__night__bash 实际自测")
            if role in self.devs and not any(c["rc"] == 0 for path in logs for c in work.records(path)):
                last = work.records(logs[-1])[-1]
                raise ValueError(f"沙箱命令全部失败，退出码 {last['rc']}，请检查日志并修复后重测")
        return result["result"]

    def plan(self):
        s = self.s
        pm = self.checkout("pm")
        answer = self.answer(
            "pm",
            pm,
            PLAN,
            {
                k: s.get(k)
                for k in (
                    "board",
                    "qa",
                    "reports",
                    "error",
                    "checks_ok",
                    "checks",
                    "bugs",
                    "module_qa",
                    "qa_design",
                    "internal_review",
                )
            },
        )
        jobs = answer["jobs"]
        queue = scheduler.validate(jobs)
        s["board"] = answer["board"]
        s.pop("dispatch", None)
        if answer.get("mail"):
            raise ValueError("旧版 mail 已停用，请按 decision 协议重新输出")
        decisions.request(s, answer.get("decision"))
        s.update(jobs=jobs, queue=queue, error="", reports=[])
        if not jobs and answer.get("verify") is not True:
            raise ValueError("没有可执行任务，请选择验收或提交明确的决策申请")
        s.update(round=s["round"]+1, phase="dev" if jobs else "qa")
        scheduler.confirm_dispatch(self, queue, [])

    def develop(self):
        scheduler.run(self)

    def verify(self):
        s = self.s
        checks = []
        path = self.checkout("test")
        for i, command in enumerate(s["checks"]):
            prefix = self.root / f"{self.batch}-test{i}"
            rc = self.check(path, command, prefix, "qa")
            checks.append(dict(command=command, rc=rc, output=self.output(prefix)))
        evidence = dict(board=s["board"], reports=s["reports"], checks=checks,
                        bugs=s.get("bugs", []), module_qa=s.get("module_qa"),
                        diff=self.patch().decode(errors="replace")[:24000])
        (self.root / "evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
        qa_dir = self.checkout("qa")
        try:
            qa = self.answer("qa", qa_dir, QA, evidence)
        finally:
            self.capture("qa", qa_dir, "最终测试")
        s.pop("qa_pending", None)
        scheduler.defects(s, qa, s["tree"])
        if any(b["state"] == "open" for b in s["bugs"]):
            qa["pass"] = False
        if not isinstance(qa.get("evidence"), str) or not qa["evidence"].strip():
            raise ValueError("QA 缺少验收证据")
        evidence["bugs"] = s["bugs"]
        s.update(qa=qa, checks_ok=all(x["rc"] == 0 for x in checks), phase="review")
        (self.root / "evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2))

    def review(self):
        s = self.s
        evidence = json.loads((self.root / "evidence.json").read_text())
        review = self.answer("pm", self.checkout("pm"), REVIEW, dict(evidence, qa=s["qa"]))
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
        if (self.root / "objects.git").is_dir():
            versions.publish(self.root, s["tree"], "release")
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
                s["internal_review"] = "连续三次复核退回，请组织交叉审查，更换方案并提供新证据。"
            return
        s["recent"].append(s["tree"])
        if len(s["recent"]) >= 3:
            s["internal_review"] = "连续三批未通过，请组织 Flash 内部讨论，切换到独立方案。"
            s["recent"].clear()

    def audit(self):
        s = self.s
        evidence = json.loads((self.root / "evidence.json").read_text())
        evidence.update(board=s["board"], qa=s["qa"], audits=s.get("audits", [])[-4:])
        if s["phase"] == "audit":
            role = "pm"
            result = self.answer(role, self.checkout(role), AUDIT, evidence)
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
        if item["category"] in ("反复返工", "技术路线调整"):
            s["internal_review"] = s["requests"].pop(key)["question"]
            del s["waiting_ceo"]
            self.save()
            return
        if key in decisions.pending(self.root, s):
            self.save()
            if not item.get("delivery") or item.pop("retry_delivery", False):
                item["delivery"] = decisions.notify(self.root, s, key)
                if (
                    not s.get("ceo_session")
                    or item["delivery"] == "入队失败，已保留待办"
                    or item["delivery"].startswith("冷却中")
                ):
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
        s.update(
            queue_version=2,
            driver_pid=os.getpid(),
            activity={},
            status="running",
            until=str(self.deadline),
            stop_reason=None,
        )
        self.work.mkdir(exist_ok=True)
        working = self.root / "working"
        if not working.exists() and not working.is_symlink():
            working.symlink_to("work", target_is_directory=True)
        self.save()
        self.log(f"团队启动 {self.root}")
        chat = threading.Thread(target=company.chat_loop, args=(self,), daemon=True)
        chat.start()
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
                except RolePaused as e:
                    self.interrupts.discard(str(e))
                    self.save()
                    continue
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
                        raise InterruptedError(f"队列已保留 {e}")
                    self.save()
                    self.stop.wait(3)
                    continue
                if s["phase"] in ("plan", "done", "qa") and not s.get("error"):
                    s["failures"] = 0
                self.save()
        except InterruptedError as e:
            s.update(status="paused", stop_reason=str(e))
        except Exception as e:
            s.update(status="failed", stop_reason=str(e))
            raise
        finally:
            self.stop.set()
            chat.join(timeout=3)
            self.save()
            self.log(f"{s['status']} {s['stop_reason'] or ''}")
            (self.root / "final_report.txt").write_text(
                f"{s['status']} {s['stop_reason'] or ''}\n{s['board']}\n"
                f"验收命令通过 {s.get('checks_ok')}\nQA {s.get('qa', {}).get('evidence', '')}\n")
        return 0 if s["status"] == "completed" else 2


def next_iteration(state, note):
    if state["phase"] != "done" or not note.strip() or not state["sessions"]:
        raise SystemExit("只有已交付且保留会话的团队可以追加需求")
    s = state.copy()
    for key in ("qa", "checks_ok", "jobs", "reports", "error", "requests", "queue", "paused_roles", "module_qa", "management_errors", "dispatch", "qa_design", "diagnostics"):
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
    hard = args.hard_timeout or args.round_timeout * 2
    if min(args.snapshot_interval, args.manager_interval, args.min_free_mb, hard) <= 0 or (
            args.soft_timeout is not None and not 0 < args.soft_timeout < hard):
        raise SystemExit("快照间隔、管理间隔和磁盘保留量须为正，软超时须小于硬超时")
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
    defaults = dict(
        max_concurrent=5,
        developers=3,
        auto_scale=False,
        message_interval=1,
        scheduler_interval=2,
        idle_interval=15,
        progress_interval=300,
        stall_interval=180,
        reply_timeout=90,
        cooldown_minutes=30,
        max_context_chars=8000,
        preview_command="",
        preview_html="",
        specialists={},
        name="",
    )
    config = json.loads(Path(args.team_config).read_text()) if args.team_config else {}
    if not isinstance(config, dict) or set(config) - defaults.keys():
        raise SystemExit("无效团队配置，见 night_team.md")
    options = {**defaults, **s.get("options", {}), **config}
    for key, value in defaults.items():
        if type(options[key]) is not type(value) or (type(value) is int and options[key] < 1):
            raise SystemExit("无效配置 " + key)
    if options["max_context_chars"] < 512:
        raise SystemExit("决策摘要至少 512 字符")
    if options["developers"] > 32 or options["max_concurrent"] > 32 or len(options["specialists"]) > 24:
        raise SystemExit("岗位或并发配置过大")
    members = dict(pm="项目经理", qa="测试与策划")
    for i in range(options["developers"]):
        members[f"dev{i + 1}"] = f"研发 {chr(65 + i)}"
    for role, desc in options["specialists"].items():
        if (
            not re.fullmatch(r"[a-z][a-z0-9_]{1,23}", role)
            or role in (*members, *company.ROOMS, "ceo", "test", "ci")
            or role.startswith("dev")
            or not isinstance(desc, str)
        ):
            raise SystemExit("无效专项岗位")
        members[role] = desc
    for job in s.get("queue", []):
        for field in ("role", "assigned"):
            role = job.get(field)
            if role and role not in members and re.fullmatch(r"dev[0-9]+", role) and job["state"] != "merged":
                members[role] = "恢复研发"
    s.update(
        options=options,
        roster=members,
        name=options["name"] or Path(s.get("cwd", "")).name,
        model=s.get("model") or driver.DEFAULT_SUPERVISOR_MODEL,
    )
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
