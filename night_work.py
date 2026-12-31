"""Durable task trees, isolated Git indexes and append-only role messages."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import uuid

ROLES = ("pm", "dev1", "dev2", "dev3", "qa")
ACTIONS = ("message", "urgent", "pause", "resume", "retry", "assign")


def append(path, record):
    with path.open("a", encoding="utf8") as out:
        fcntl.flock(out, fcntl.LOCK_EX)
        print(json.dumps(record, ensure_ascii=False), file=out, flush=True)


def records(path):
    if not path.is_file():
        return []
    with path.open(encoding="utf8") as f:
        fcntl.flock(f, fcntl.LOCK_SH)
        return [json.loads(line) for line in f if line.endswith("\n") and line.strip()]


def send(root, role, text, action="message", sender="董事长", job=""):
    members = ROLES
    state = {}
    if (root / "state.json").exists():
        state = json.loads((root / "state.json").read_text())
        members = state.get("roster", ROLES)
    if role not in (*members, "all") or action not in ACTIONS:
        raise ValueError("无效岗位或操作")
    if action in ("assign", "retry") and (not job or not role.startswith("dev")):
        raise ValueError("需要任务 ID 和研发岗位")
    if not isinstance(text, str) or len(text) > 4000 or (action in ("message", "urgent") and not text.strip()):
        raise ValueError("请填写不超过 4000 字的消息")
    msg = dict(id=uuid.uuid4().hex[:12], role=role, text=text.strip(), action=action,
               sender=sender, job=job, at=time.time())
    if sender == "董事长" and action in ("message", "urgent") and state.get("queue_version", 0) >= 2:
        recipients = list(members) if role == "all" else [role]
        append(root / "chat.jsonl", dict(msg, to=role, recipients=recipients, kind="instruction"))
    append(root / "messages.jsonl", msg)
    return msg


def mailbox(root):
    receipts = {}
    for event in records(root / "receipts.jsonl"):
        row = receipts.setdefault(event["id"], {})
        role, status = event["role"], event["status"]
        stages = {"发送中": 1, "已送达": 2, "已读": 3, "接受": 4, "拒绝": 4, "完成": 5, "已回复": 6}
        if stages.get(status, 0) >= stages.get(row.get(role), 0):
            row[role] = status
    return [dict(m, receipts=receipts.get(m["id"], {})) for m in records(root / "messages.jsonl")]


def receipt(root, msg_id, role, status):
    append(root / "receipts.jsonl", dict(id=msg_id, role=role, status=status, at=time.time()))


@contextmanager
def index(root, cwd, tree):
    """Each worker owns its index. Only the object database is shared."""
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=tmp + "/index", GIT_LITERAL_PATHSPECS="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

        def git(*args, data=None):
            p = subprocess.run(["git", "--git-dir=" + str(root / "objects.git"),
                                "--work-tree=" + str(cwd), *args], cwd=cwd,
                               input=data, capture_output=True, env=env)
            if p.returncode:
                raise RuntimeError(p.stderr.decode(errors="replace")[-1200:])
            return p.stdout

        git("read-tree", tree)
        yield git


def materialize(root, tree, dest):
    dest.mkdir(parents=True, exist_ok=False)
    with index(root, dest, tree) as git:
        git("checkout-index", "-a")


def checkpoint(root, path, base, role, job, reason):
    with index(root, path, base) as git:
        git("add", "-Af", "--", ".")
        tree = git("write-tree").decode().strip()
        git("update-ref", "refs/night/checkpoints/" + tree, tree)
    record = dict(at=time.time(), role=role, job=job, tree=tree, base=base, reason=reason)
    append(root / "checkpoints.jsonl", record)
    return record


def delta(root, base, tree, files):
    with index(root, root, base) as git:
        return git("diff", "--no-ext-diff", "--no-renames", "--binary", base, tree, "--", *files)


def merge(root, current, patch):
    if not patch:
        return current
    with index(root, root, current) as git:
        git("apply", "--cached", "--binary", "-", data=patch)
        tree = git("write-tree").decode().strip()
        git("update-ref", "refs/night/merged/" + tree, tree)
        return tree


def submission(root, record, files, name):
    with index(root, root, record["base"]) as git:
        tracked = git("diff", "--no-renames", "--diff-filter=MDT", "--name-only", "-z",
                      record["base"], record["tree"])
        extra = set(os.fsdecode(tracked).split("\0")) - set(files) - {""}
        entries = git("ls-tree", "-r", "-z", record["tree"], "--", *files)
        for entry in entries.split(b"\0"):
            if entry:
                meta, path = entry.split(b"\t", 1)
                if os.fsdecode(path) not in files or not meta.startswith(b"100"):
                    raise ValueError("仅允许提交任务清单中的普通文件")
    patch = delta(root, record["base"], record["tree"], files)
    folder = root / "patches"
    folder.mkdir(exist_ok=True)
    dest = folder / (name + ".patch")
    dest.write_bytes(patch)
    if extra:
        raise ValueError(f"越界修改已跟踪文件 {sorted(extra)[:10]}")
    return dest


def export(root, tree, dest):
    if not re.fullmatch("[a-f0-9]{40,64}", tree):
        raise ValueError("需要完整快照 ID")
    state = json.loads((root / "state.json").read_text())
    if tree not in (state["base"], state["tree"]) and not any(
            c["tree"] == tree for c in records(root / "checkpoints.jsonl")):
        raise ValueError("快照不属于此项目")
    materialize(root, tree, dest)


def clean_work(root):
    with (root.parent.parent / "driver.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads((root / "state.json").read_text())
        if state.get("status") != "completed" or state.get("phase") != "done":
            raise ValueError("仅可清理已交付项目的工作副本")
        if (root / "work").exists():
            shutil.rmtree(root / "work")


def storage(root):
    total = sum(p.stat(follow_symlinks=False).st_size for path, _, files in os.walk(root)
                for name in files if (p := Path(path) / name).exists())
    return {"bytes": total, "free": shutil.disk_usage(root).free}
