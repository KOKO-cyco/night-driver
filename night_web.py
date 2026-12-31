"""Local team monitor. Only expose selected fields from runtime logs."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
import uuid

import night_driver as driver


def tail(path, limit):
    try:
        with path.open("rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - limit))
            return f.read().decode(errors="replace")
    except OSError:
        return ""


def records(text):
    for line in text.splitlines():
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                yield item
        except ValueError:
            continue


def ceo(path):
    if not path:
        return dict(status="offline", task="未关联 Codex 会话")
    result = dict(status="unknown", task="暂无公开进度")
    for item in records(tail(path, 2_000_000)):
        payload = item.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if item.get("type") == "event_msg":
            if kind == "task_started":
                result = dict(status="running", task="已收到请求，等待公开进度")
            elif kind in ("task_complete", "turn_aborted"):
                result["status"] = "finished" if kind == "task_complete" else "interrupted"
        elif item.get("type") == "response_item" and payload.get("role") == "assistant":
            if payload.get("phase") == "commentary":
                result["task"] = " ".join(c.get("text", "") for c in payload.get("content", [])
                                          if c.get("type") == "output_text")[:500]
        if result["status"] == "running":
            result["last"] = item.get("timestamp")
    if result.get("last"):
        result["at"] = datetime.datetime.fromisoformat(result["last"].replace("Z", "+00:00")).timestamp()
        if result["status"] == "running" and time.time() - result["at"] > 120:
            result["status"] = "quiet"
    return result


def runs():
    return {p.name: p for p in sorted(Path(driver.RUNS_DIR).glob("*-team-*"), reverse=True)
            if re.fullmatch(r"\d{8}-\d{6}-team-[a-f0-9]{6}", p.name)
            and (p / "state.json").is_file() and not p.is_symlink()}


def questions(root):
    inbox = driver.read_text(root / "inbox.md")
    return {hashlib.sha256(q.encode()).hexdigest(): q.strip()
            for q in re.split(r"(?m)^## (?=\d{4}-\d\d-\d\d )", inbox) if q.strip()}


def tools(root, log):
    if not re.fullmatch(r"\d+-[a-z]+-[0-9a-f]+-(pm|dev[123]|qa)", log):
        return []
    result = []
    for event in records(tail(root / (log + ".out"), 350000)):
        if event.get("type") != "assistant":
            continue
        for part in event.get("message", {}).get("content", []):
            if part.get("type") == "tool_use":
                args = part.get("input", {})
                target = args.get("file_path") or args.get("path") or args.get("pattern") or ""
                result.append(part["name"] + " " + str(target).removeprefix(str(root / "work") + "/")[:220])
    return result[-12:]


def snapshot(run, session):
    folders = runs()
    data = dict(runs=list(folders), staff={"ceo": ceo(session)}, status="empty")
    root = folders.get(run or next(iter(folders), ""))
    if root is None:
        return data
    s = json.loads((root / "state.json").read_text())
    data.update({k:s.get(k) for k in ("status", "phase", "round", "total_cost_usd", "board",
                                      "qa", "stop_reason", "history", "checks_ok", "cwd")})
    data.update(run=root.name, task=driver.read_text(root / "task.md")[:8000],
                inbox=questions(root), decisions=list(records(driver.read_text(root / "decisions.jsonl"))))
    pid = s.get("driver_pid")
    if s["status"] == "running" and not (pid and Path(f"/proc/{pid}").exists() and driver.is_running()):
        data["status"] = "interrupted"
    for role, event in s.get("activity", {}).items():
        if event["status"] == "running":
            if data["status"] != "running" or not Path(f"/proc/{event['pid']}").exists():
                event["status"] = "interrupted"
        event["tools"] = tools(root, event["log"])
        path = root / (event["log"] + ".out")
        if path.exists():
            event["last_output"] = path.stat().st_mtime
        if role.startswith("dev") and event["status"] == "finished":
            for record in records(tail(path, 64000)):
                if record.get("type") == "result":
                    event["report"] = str(record.get("result", ""))[:2000]
        data["staff"][role] = event
    return data


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_body(self, body, mime="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def local(self):
        return self.headers.get("Host") in (f"127.0.0.1:{self.server.server_port}",
                                              f"localhost:{self.server.server_port}")

    def do_GET(self):
        if not self.local():
            return self.send_error(403)
        url = urlsplit(self.path)
        if url.path == "/":
            return self.send_body(Path(__file__).with_suffix(".html").read_bytes(), "text/html")
        if url.path != "/api":
            return self.send_error(404)
        run = parse_qs(url.query).get("run", [""])[0]
        data = snapshot(run, self.server.session)
        data["token"] = self.server.token
        self.send_body(json.dumps(data).encode())

    def do_POST(self):
        with self.server.write_lock:
            self.decision()

    def decision(self):
        if not self.local() or self.headers.get("X-Night-Token") != self.server.token:
            return self.send_error(403)
        try:
            length = int(self.headers["Content-Length"])
            if self.path != "/decision" or not 0 < length <= 16384:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            root = runs()[body["run"]]
            if json.loads((root / "state.json").read_text())["status"] == "completed":
                return self.send_error(409)
            action = body["action"]
            note = body["note"].strip()
            key = body["key"]
            if action not in ("批准", "驳回", "下达指令") or (action == "下达指令" and not note):
                raise ValueError
            question = questions(root)[key] if action != "下达指令" else ""
            path = root / "decisions.jsonl"
            if question and any(d["key"] == key for d in records(driver.read_text(path))):
                return self.send_error(409)
            entry = dict(at=driver.ts(), key=key, question=question, action=action, note=note)
            with path.open("a") as f:
                print(json.dumps(entry, ensure_ascii=False), file=f)
        except (ValueError, TypeError, KeyError, AttributeError):
            return self.send_error(400)
        self.send_body(b"{}")


def serve(port, session):
    path = None
    if session:
        session = str(uuid.UUID(session))
        path = next((Path.home() / ".codex/sessions").glob(f"*/*/*/*-{session}.jsonl"), None)
        if not path:
            raise SystemExit("未找到指定 Codex 会话")
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        server.write_lock = threading.Lock()
        server.session = path
        server.token = secrets.token_urlsafe()
        print(f"http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()
