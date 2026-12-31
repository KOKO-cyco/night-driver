"""Claude stream transport, live instructions, activity signals and recovery points."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import night_company as company
import night_sandbox
import night_work as work


class Slots:
    """One shared bound for foreground, background and chat model calls."""

    def __init__(self, team):
        self.team = team
        self.limit = team.options["max_concurrent"]
        self.active = 0
        self.condition = threading.Condition()
        self.slow_until = 0
        self.next_check = 0
        self.capacity = self.limit

    def available(self):
        now = time.monotonic()
        if self.team.options["auto_scale"] and now >= self.next_check:
            self.next_check = now + 5
            cpu = os.cpu_count() or 1
            free = shutil.disk_usage(self.team.root).free
            memory = next(
                (
                    int(line.split()[1])
                    for line in Path("/proc/meminfo").read_text().splitlines()
                    if line.startswith("MemAvailable:")
                ),
                0,
            )
            pressured = (
                os.getloadavg()[0] > cpu * 1.5 or free < self.team.min_free * 2 or memory < 1024 * 1024
            )
            self.capacity = max(1, self.limit // 2) if pressured else self.limit
        return min(self.capacity, max(1, self.limit // 2)) if now < self.slow_until else self.capacity

    def acquire(self, blocking=True, timeout=None):
        with self.condition:
            if not self.condition.wait_for(
                lambda: self.active < self.available(), timeout if blocking else 0
            ):
                return False
            self.active += 1
            return True

    def release(self):
        with self.condition:
            self.active -= 1
            self.condition.notify_all()


class RolePaused(InterruptedError):
    pass


def configure(cmd, cwd, prefix, role, editable):
    config = {
        "mcpServers": {
            "night": {
                "command": sys.executable,
                "args": [
                    str(Path(night_sandbox.__file__).resolve()),
                    str(cwd),
                    str(prefix.with_suffix(".commands")),
                    role,
                    "rw" if editable else "ro",
                ],
            }
        }
    }
    names = ["mcp__night__" + t["name"] for t in company.TOOLS]
    if editable:
        names.append("mcp__night__bash")
    cmd[cmd.index("--tools") + 1] += "," + ",".join(names)
    cmd.extend(["--mcp-config", json.dumps(config), "--allowedTools", ",".join(names)])


def classify(kind, quiet, elapsed, soft, hard):
    if quiet >= min(600, hard * .85):
        return "疑似卡死"
    if quiet >= min(180, soft):
        return "无响应"
    if kind == "思考" and elapsed >= min(60, soft):
        return "长时间思考"
    return kind


class Stream:
    def __init__(self, team, role, prefix, cwd, prompt):
        self.team, self.role, self.prefix, self.cwd = team, role, prefix, cwd
        self.prompt = prompt
        self.start = self.last = self.saved = time.monotonic()
        self.kind = "正常工作" if prompt else "工具执行中"
        self.warned = False
        self.sent = set()
        self.next_poll = 0
        self.reminded = set()
        self.decisions = len(work.records(team.root / "decisions.jsonl"))
        self.boss = (team.root / "boss.md").read_text() if (team.root / "boss.md").exists() else ""
        self.result = False
        self.partial = b""
        self.pending = bytearray()

    def send(self, text):
        message = dict(type="user", message=dict(role="user", content=text))
        self.pending.extend((json.dumps(message, ensure_ascii=False) + "\n").encode())

    def flush(self, process):
        while self.pending and not process.stdin.closed:
            try:
                n = os.write(process.stdin.fileno(), self.pending)
                del self.pending[:n]
            except BlockingIOError:
                break
            except BrokenPipeError:
                process.stdin.close()

    def observe(self, event):
        kind = event.get("type")
        if kind == "result":
            self.result = True
            if event.get("is_error"):
                self.kind = "API 异常"
        elif kind == "system":
            if event.get("subtype") == "init" and event.get("session_id"):
                with self.team.mutex:
                    self.team.s["sessions"][self.team.session_keys.get(self.role, self.role)] = event[
                        "session_id"
                    ]
                    self.team.save()
            if event.get("subtype") == "thinking_tokens":
                self.kind = "思考"
            elif "error" in str(event.get("subtype")) or event.get("subtype") == "api_retry":
                self.kind = "API 异常"
                if "429" in str(event) or "rate_limit" in str(event):
                    self.team.slots.slow_until = time.monotonic() + 60
        elif kind in ("user", "assistant"):
            parts = event.get("message", {}).get("content", [])
            if isinstance(parts, str):
                parts = [{"type": "text", "text": parts}]
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use":
                    self.kind = "持续写代码" if part.get("name") in ("Write", "Edit") else "工具执行中"
                elif part.get("type") == "tool_result":
                    self.kind = "正常工作"
                elif part.get("type") == "text":
                    text = part.get("text", "")
                    if kind == "assistant":
                        self.kind = "正常工作"
                        for key, status in re.findall(r"ACK:([a-f0-9]{12}):(已读|接受|拒绝|完成)", text):
                            if key in self.sent:
                                work.receipt(self.team.root, key, self.role, status)
                    else:
                        for key in re.findall(r"\[会话:([a-f0-9]{12})\]", text):
                            if key in self.sent:
                                work.receipt(self.team.root, key, self.role, "已送达")
                                with self.team.mutex:
                                    seen = self.team.s.setdefault("seen", {}).setdefault(self.role, [])
                                    seen.append(key)
                                    del seen[:-100]
                        for key in re.findall(r"\[指令:([a-f0-9]{12})\]", text):
                            if key in self.sent:
                                work.receipt(self.team.root, key, self.role, "已送达")

    def read(self, stream):
        chunk = stream.read(4 * 1024 * 1024)
        if chunk:
            self.last = time.monotonic()
            if self.prompt:
                lines = (self.partial + chunk).split(b"\n")
                self.partial = lines.pop()
                for line in lines:
                    try:
                        self.observe(json.loads(line))
                    except (ValueError, TypeError):
                        continue

    def poll_messages(self):
        root = self.team.root
        if time.monotonic() < self.next_poll:
            return
        self.next_poll = time.monotonic() + self.team.options["message_interval"]
        events = company.history(root)
        unanswered = {e["id"] for e in company.pending(events, self.role)}
        for msg in sorted(company.visible(events, self.role)[-60:], key=lambda e: e["sender"] != "董事长"):
            if (
                msg["sender"] == "董事长"
                and msg["id"] not in unanswered
                and msg["id"] in self.team.s.get("seen", {}).get(self.role, [])
            ):
                continue
            key = msg["id"]
            if msg["sender"] == self.role or self.role not in msg["recipients"]:
                continue
            if key in self.sent:
                if (
                    msg["sender"] == "董事长"
                    and key not in self.reminded
                    and time.time() - msg["at"] > self.team.options["reply_timeout"]
                ):
                    self.reminded.add(key)
                    if any(m["id"] == key for m in company.pending(company.history(root), self.role)):
                        self.send(f"董事长消息 {key} 仍未回复，请立即用 team_reply 回复。")
                continue
            if key in self.team.s.get("seen", {}).get(self.role, []):
                continue
            self.sent.add(key)
            marker = f"[指令:{key}] " if msg["kind"] == "instruction" else ""
            if msg.get("action") == "urgent":
                marker += "紧急优先 "
            self.send(
                marker
                + f"[会话:{key}] {msg['sender']} {msg['text']}。请优先处理，使用 team_reply 回复提问，继续原任务。"
            )
            work.receipt(root, key, self.role, "发送中")
        for msg in work.mailbox(root):
            key = msg["id"]
            if msg["role"] not in ("all", self.role) or key in self.sent:
                continue
            if msg["action"] not in ("urgent", "message"):
                continue
            status = msg["receipts"].get(self.role)
            if status in ("已读", "接受", "完成", "拒绝", "已回复"):
                continue
            self.sent.add(key)
            self.send(f"[指令:{key}] {msg['sender']} {'紧急优先' if msg['action']=='urgent' else '更新'} "
                      + msg["text"] + f"。请单独回复 ACK:{key}:接受 或 ACK:{key}:拒绝 并说明，之后继续原定输出格式。")
            work.receipt(root, key, self.role, "发送中")
        boss = (root / "boss.md").read_text() if (root / "boss.md").exists() else ""
        replies = work.records(root / "decisions.jsonl")
        if boss != self.boss or len(replies) > self.decisions:
            self.send("最新指示，请即时核对并继续，最终回复格式不变。\n" +
                      (boss if boss != self.boss else "") + json.dumps(replies[self.decisions:], ensure_ascii=False))
            self.boss, self.decisions = boss, len(replies)

    def snapshot(self, why):
        if self.prompt and self.role != "pm" and self.cwd == self.team.work / self.role:
            self.team.capture(self.role, self.cwd, why)
        self.saved = time.monotonic()

    def tick(self, process):
        team = self.team
        team.guard()
        team.controls()
        if team.s.get("paused_roles", {}).get(self.role) or self.role in team.interrupts:
            raise RolePaused(self.role)
        now = time.monotonic()
        elapsed = now - self.start
        if elapsed >= team.timeout:
            raise TimeoutError(f"{self.prefix.name} 硬超时")
        if self.prompt and not self.result:
            self.poll_messages()
            if (
                team.chat_waiting.is_set()
                and self.role in team.s.get("chat_alerts", {})
                and self.kind != "工具执行中"
            ):
                raise RolePaused(self.role)
            if not self.warned and elapsed >= team.soft:
                self.warned = True
                self.snapshot("软超时")
                self.send("接近本次调用上限。请立即保存当前成果，完成可执行自测，汇报剩余工作和风险。")
            self.flush(process)
        if now - self.saved >= team.interval:
            self.snapshot("定期")
        with team.mutex:
            item = team.s["activity"][self.role]
            item.update(signal=classify(self.kind, now-self.last, elapsed, team.soft, team.timeout),
                        warning=self.warned, last_event=time.time()-(now-self.last),
                        remaining=max(0, int(team.timeout-elapsed)))
            if now - item.get("_updated", 0) >= 4:
                item["_updated"] = now
                team.save()

    def run(self, cmd, task):
        team, prefix, prompt = self.team, self.prefix, self.prompt
        team.guard()
        team.log(f"启动 {prefix.name}")
        status = "interrupted"
        with prefix.with_suffix(".out").open("wb") as out, prefix.with_suffix(".err").open("wb") as err, \
                prefix.with_suffix(".out").open("rb") as stream:
            if prompt:
                prefix.with_suffix(".prompt").write_text(prompt)
                self.send(prompt)
            p = subprocess.Popen(cmd, cwd=self.cwd, stdin=subprocess.PIPE if prompt else subprocess.DEVNULL,
                                 stdout=out, stderr=err, env=team.env if prompt else None, start_new_session=True)
            try:
                team.activity(self.role, task, "running", pid=p.pid, log=prefix.name)
                if prompt:
                    os.set_blocking(p.stdin.fileno(), False)
                    self.flush(p)
                while p.poll() is None:
                    self.read(stream)
                    if self.result and not p.stdin.closed:
                        p.stdin.close()
                    self.tick(p)
                    time.sleep(.4)
                self.read(stream)
                status = "failed" if p.returncode or self.kind == "API 异常" else "finished"
            except TimeoutError:
                status = "timeout"
                raise
            except RolePaused:
                status = "paused"
                raise
            finally:
                try:
                    if p.poll() is None:
                        try:
                            os.killpg(p.pid, signal.SIGSTOP)
                        except ProcessLookupError:
                            pass
                        self.snapshot(status)
                finally:
                    if p.stdin and not p.stdin.closed:
                        p.stdin.close()
                    if p.poll() is None:
                        try:
                            os.killpg(p.pid, signal.SIGCONT)
                            os.killpg(p.pid, signal.SIGTERM)
                            p.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            os.killpg(p.pid, signal.SIGKILL)
                            p.wait()
                        except ProcessLookupError:
                            pass
                    team.activity(self.role, task, status, seconds=int(time.monotonic()-self.start),
                                  log=prefix.name, rc=p.poll(), signal=self.kind)
        team.log(f"结束 {prefix.name} rc={p.returncode}")
        return p.returncode
