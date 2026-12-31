"""Local team monitor. Only expose selected fields from runtime logs."""
import datetime
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
import uuid

import night_driver as driver
import night_decisions as decisions
import night_work as work
import night_company as company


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


def session_file(session):
    return next((Path.home() / ".codex/sessions").glob(f"*/*/*/*-{uuid.UUID(session)}.jsonl"), None)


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


def tools(root, log):
    if not re.fullmatch(r"\d+-[a-z]+-[0-9a-f]+-(?:[0-9a-f]+-)?([a-z][a-z0-9_]{1,23})", log):
        return []
    result = []
    for event in records(tail(root / (log + ".out"), 350000)):
        if event.get("type") != "assistant":
            continue
        for part in event.get("message", {}).get("content", []):
            if part.get("type") == "tool_use":
                args = part.get("input", {})
                target = args.get("command") or args.get("file_path") or args.get("path") or args.get("pattern") or ""
                result.append(part["name"] + " " + str(target).removeprefix(str(root / "work") + "/")[:220])
    return result[-12:]


def snapshot(run, session):
    folders = runs()
    data = dict(runs=list(folders), teams={}, staff={"ceo": ceo(None)}, status="empty")
    root = folders.get(run or next(iter(folders), ""))
    for name, folder in folders.items():
        path = folder / "state.json"
        try:
            state = json.loads(path.read_text())
            title = driver.read_text(folder / "task.md").strip().splitlines()
            status = state["status"]
            pid = state.get("driver_pid")
            if status == "running" and not (pid and Path(f"/proc/{pid}").exists() and driver.is_running()):
                status = "interrupted"
            data["teams"][name] = dict(title=title[0][:32] if title else name,
                status=status, started=state.get("started_at", ""),
                updated=datetime.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M"))
            if folder == root:
                s = state
        except (OSError, ValueError, KeyError):
            continue
    if root is None or root.name not in data["teams"]:
        data["staff"]["ceo"] = ceo(session)
        return data
    owner = s.get("ceo_session")
    data["ceo_session"] = owner
    data["staff"]["ceo"] = ceo(session_file(owner) if owner else None)
    if s.get("waiting_ceo"):
        data["waiting_ceo"] = s["waiting_ceo"]
    data.update({k:s.get(k) for k in ("status", "phase", "round", "total_cost_usd", "board",
                                      "qa", "stop_reason", "history", "checks_ok", "cwd")})
    data.update(run=root.name, task=driver.read_text(root / "task.md")[:8000],
                inbox=decisions.items(root, s), decisions=decisions.replies(root))
    data["status"] = data["teams"][root.name]["status"]
    data["messages"] = work.mailbox(root)[-60:]
    data["live_controls"] = bool(s.get("queue_version")) or data["status"] != "running"
    data["checkpoints"] = work.records(root / "checkpoints.jsonl")[-50:]
    data["disk_free"] = shutil.disk_usage(root).free
    data.update({k:s.get(k) for k in ("queue", "bugs", "paused_roles", "module_qa", "management_errors", "qa_design", "dispatch", "diagnostics")})
    receipts = {}
    for item in work.records(root / "receipts.jsonl"):
        row = receipts.setdefault(item["id"], {})
        if row.get(item["role"]) != "已回复":
            row[item["role"]] = item["status"]
    data["chat"] = [dict(e, receipts=receipts.get(e["id"], {})) for e in company.history(root)[-150:]]
    data.update(
        roster=company.roster(s),
        rooms=company.ROOMS,
        chat_active=s.get("queue_version", 0) >= 2,
        builds=work.records(root / "builds.jsonl")[-10:],
        released=(root / "accepted.patch").exists(),
        designs=work.records(root / "designs.jsonl")[-8:],
        knowledge=driver.read_text(root / "knowledge.md")[-5000:],
    )
    data.update(
        {k: s.get(k) for k in ("chat_alerts", "capabilities", "integration", "preview", "name", "tree")}
    )
    data["members"] = list(dict.fromkeys(r.split("-")[0] for r in s.get("sessions", {})))
    data["niuma"] = bool(s.get("niuma"))
    data["audits"] = s.get("audits", [])
    data["follow_up"] = s.get("follow_up", "")
    for role, event in s.get("activity", {}).items():
        if role == "ceo":
            continue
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
        if role in s.get("test_logs", {}):
            event["tests"] = work.records(root / s["test_logs"][role])[-3:]
        data["staff"][role] = event
    return data


def resume_path():
    """Keep the dashboard environment and prefer the user's numeric nvm default over legacy Node."""
    path = os.environ.get("PATH", os.defpath)
    nvm = Path(os.environ.get("NVM_DIR") or Path.home() / ".nvm")
    alias = driver.read_text(nvm / "alias/default").strip().removeprefix("v")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,2}", alias):
        return path
    wanted = tuple(map(int, alias.split(".")))
    if wanted[0] < 18:
        return path
    versions = {}
    for folder in (nvm / "versions/node").glob("v*/bin"):
        name = folder.parent.name
        if re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", name):
            version = tuple(map(int, name[1:].split(".")))
            if version[:len(wanted)] == wanted and shutil.which("node", path=str(folder)):
                versions[version] = folder
    if not versions:
        return path
    active = shutil.which("node", path=path)
    if active:
        try:
            version = subprocess.check_output([active, "--version"], text=True, timeout=3,
                                              stderr=subprocess.DEVNULL).strip()
        except (OSError, subprocess.SubprocessError):
            version = ""
        match = re.match(r"v([0-9]+)\.", version)
        if match and int(match[1]) >= 18:
            return path
    return str(versions[max(versions)]) + os.pathsep + path


def resume_team(root, note, niuma=None):
    if driver.is_running():
        return "已有团队在工作，请等它暂停或完成"
    path = root / "state.json"
    before = path.stat().st_mtime_ns
    state = json.loads(path.read_text())
    blocker = decisions.resume_blocker(root, state)
    if blocker:
        return blocker
    if niuma is not None and type(niuma) is not bool:
        return "模式设置无效"
    if niuma and state["phase"] == "done" and note == "":
        note = "在原授权范围内对现有功能进行深度复查和优化，保留原验收标准。"
    if not isinstance(note, str) or bool(note.strip()) != (state["phase"] == "done"):
        return "请刷新团队状态，已完成项目需填写新需求"
    cmd = [sys.executable, str(Path(driver.__file__).resolve()), "--resume-team", root.name]
    if niuma is not None:
        cmd.append("--niuma" if niuma else "--no-niuma")
    if note:
        cmd.append("--follow-up=" + note)
    result = subprocess.run(["systemd-run", "--user", "--collect", "--quiet",
                             "--unit=night-team-" + root.name, "--setenv=PATH=" + resume_path(), *cmd], capture_output=True)
    if result.returncode:
        return "启动失败，请检查用户 systemd 服务"
    for _ in range(50):
        if path.stat().st_mtime_ns != before:
            return None
        time.sleep(0.05)
    return "尚未确认启动，请刷新并查看团队服务日志"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_body(self, body, mime="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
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
        if url.path == "/play":
            try:
                root = runs()[parse_qs(url.query)["run"][0]]
                state = json.loads((root / "state.json").read_text())
                play = state["preview"]["play"]
                if not play or play != state["options"]["preview_html"]:
                    return self.send_error(404)
                content = company.file_bytes(root / "preview", play, 16 * 1024 * 1024)
            except (KeyError, ValueError, OSError):
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header(
                "Content-Security-Policy",
                "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' 'wasm-unsafe-eval' blob:; style-src 'unsafe-inline'; img-src data: blob:; media-src data: blob:; frame-ancestors 'self'; form-action 'none'; base-uri 'none'",
            )
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if url.path in ("/asset", "/history", "/compare"):
            q = parse_qs(url.query)
            try:
                root = runs()[q["run"][0]]
                if url.path == "/history":
                    return self.send_body(json.dumps(company.history(root)).encode())
                name = q["name"][0]
                if url.path == "/compare":
                    state = json.loads((root / "state.json").read_text())
                    versions = {x["tree"] for x in work.records(root / "builds.jsonl")} | {
                        state["base"],
                        state["tree"],
                    }
                    old = q.get("old", [state["base"]])[0]
                    if name not in versions or old not in versions:
                        raise ValueError
                    with work.index(root, root, old) as git:
                        return self.send_body(git("diff", "--stat", old, name)[:120000], "text/plain")
                if name == "preview.patch":
                    state = json.loads((root / "state.json").read_text())
                    patch = work.delta(root, state["base"], state["preview"]["tree"], [])
                    return self.send_body(patch, "application/octet-stream")
                if name == "accepted.patch":
                    return self.send_body(
                        company.file_bytes(root, name, 128 * 1024 * 1024), "application/octet-stream"
                    )
                if name.startswith("shares/"):
                    if not re.fullmatch(r"shares/[a-f0-9]{32}", name):
                        raise ValueError
                    value = company.file_bytes(root, name)
                else:
                    state = json.loads((root / "state.json").read_text())
                    if name not in state.get("preview", {}).get("images", []):
                        raise ValueError
                    value = company.file_bytes(root / "preview", name)
                mime = "application/octet-stream"
                for magic, fmt in ((b"\x89PNG", "png"), (b"\xff\xd8", "jpeg"), (b"RIFF", "webp")):
                    if value.startswith(magic):
                        mime = "image/" + fmt
                return self.send_body(value, mime)
            except (ValueError, KeyError, OSError, RuntimeError):
                return self.send_error(404)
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
            if self.path not in ("/decision", "/resume", "/message", "/chat") or not 0 < length <= 16384:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            root = runs()[body["run"]]
            if self.path == "/chat":
                state = json.loads((root / "state.json").read_text())
                if state["status"] == "completed":
                    return self.send_error(409)
                if body["role"] == "ceo" and body.get("wake_ceo") is not True:
                    return self.send_error(409)
                msg = company.post(root, state, "董事长", body["role"], body["note"], "chair")
                return self.send_body(json.dumps(msg).encode())
            if self.path == "/message":
                state = json.loads((root / "state.json").read_text())
                if state["status"] == "completed" or (state["status"] == "running" and not state.get("queue_version")):
                    return self.send_error(409)
                msg = work.send(root, body["role"], body.get("note", ""), body["action"], job=body.get("job", ""))
                return self.send_body(json.dumps(msg).encode())
            if self.path == "/resume":
                error = resume_team(root, body["note"], body.get("niuma"))
                return self.send_body(json.dumps({"error": error}).encode())
            decisions.respond(root, "董事长", body["key"], body["action"], body["note"])
        except (ValueError, TypeError, KeyError, AttributeError):
            return self.send_error(400)
        self.send_body(b"{}")


def serve(port, session):
    path = None
    if session:
        path = session_file(session)
        if not path:
            raise SystemExit("未找到指定 Codex 会话")
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        server.write_lock = threading.Lock()
        server.session = path
        server.token = secrets.token_urlsafe()
        print(f"http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()
