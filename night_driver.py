#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
night_driver.py — 通宵任务驱动工具（Claude Code 会话自动续发循环）

做什么：
  1. 把任务作为第 1 轮消息发给指定 Claude Code 会话（claude -p --resume <session>）
  2. 该轮进程返回即视为"回复完成"（天然回调），读取它的最终汇报
  3. 用独立的"监工"调用（glm-5.3-flash，无工具、不落会话）读汇报 + git 状态，
     生成下一条严厉的催促/验收指令
  4. 继续发，直到时间到早上（--until）或被 --stop 停止

用法：
  python3 night_driver.py --team --task-file task.md --check "make test"
  python3 night_driver.py --resume-team <run_id>
  python3 night_driver.py --session <uuid> --until 08:30 --task-file ~/.night_driver/task.md
  python3 night_driver.py --status
  python3 night_driver.py --stop
  python3 night_driver.py --list
  python3 night_driver.py --self-test --session <uuid>
  python3 night_driver.py --session <uuid> --dry-run --task-file ~/.night_driver/task.md

数据目录：~/.night_driver/
  task.md                 默认任务文件（任务 + 验收标准）
  STOP                    全局停止标志（--stop 写入）
  driver.lock             单实例锁
  runs/<run_id>/          每次运行的日志：
      driver.log / state.json / task.md / final_report.txt
      round-NNN.prompt.txt / round-NNN.reply.txt / round-NNN.events.jsonl / round-NNN.stderr.txt
      round-NNN.supervisor-input.txt / round-NNN.supervisor-out.txt
"""
import argparse
import datetime
import fcntl
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

HOME = os.path.expanduser("~")
BASE = os.path.join(HOME, ".night_driver")
RUNS_DIR = os.path.join(BASE, "runs")
DEFAULT_TASK_FILE = os.path.join(BASE, "task.md")
GLOBAL_STOP = os.path.join(BASE, "STOP")
STATE_NAME = "state.json"
DEFAULT_UNTIL = "08:30"
DEFAULT_SUPERVISOR_MODEL = "glm-5.3-flash"
DEFAULT_ROUND_TIMEOUT = 2700      # 单轮上限 45 分钟
DEFAULT_SUPERVISOR_TIMEOUT = 180  # 监工调用上限 3 分钟

_ACTIVE = {"p": None, "stop": False}


def now():
    return datetime.datetime.now()


def ts():
    return now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    print("[%s] %s" % (ts(), msg), flush=True)


def ensure_dir(p):
    os.makedirs(p, exist_ok=True)


def read_text(p, default=""):
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return default


def write_text(p, s):
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(s)
    os.replace(tmp, p)


def save_state(run_dir, state):
    write_text(os.path.join(run_dir, STATE_NAME), json.dumps(state, ensure_ascii=False, indent=1))


# --------------------------------------------------------------------------- env

def find_claude():
    pats = [
        os.path.join(HOME, ".vscode-server/extensions/anthropic.claude-code-*/resources/native-binary/claude"),
        os.path.join(HOME, ".claude/local/claude"),
        os.path.join(HOME, ".local/bin/claude"),
    ]
    cands = []
    for pat in pats:
        cands += [f for f in glob.glob(pat) if os.path.isfile(f) and os.access(f, os.X_OK)]
    if cands:
        return sorted(cands, key=lambda x: os.path.getmtime(x))[-1]
    w = shutil.which("claude")
    if w:
        return w
    raise SystemExit("找不到 claude 可执行文件（检查 ~/.vscode-server/extensions 或 PATH）")


def clamp_session(session):
    return (session or "").strip()


def find_session_file(session):
    hits = glob.glob(os.path.join(HOME, ".claude/projects/*", session + ".jsonl"))
    return hits[0] if hits else None


def guess_cwd(session):
    for f in glob.glob(os.path.join(HOME, ".claude/sessions/*.json")):
        try:
            d = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        if d.get("sessionId") == session and d.get("cwd"):
            return d["cwd"]
    sf = find_session_file(session)
    if sf:
        try:
            with open(sf, encoding="utf-8", errors="replace") as fh:
                fh.readline()
        except Exception:
            pass
    return os.getcwd()


def parse_deadline(until_s, hours):
    n = now()
    if hours:
        return n + datetime.timedelta(hours=float(hours))
    if not until_s:
        until_s = DEFAULT_UNTIL
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.datetime.strptime(until_s, fmt)
        except ValueError:
            pass
    try:
        parts = until_s.split(":")
        h, m = int(parts[0]), int(parts[1])
        sec = int(parts[2]) if len(parts) > 2 else 0
    except Exception:
        raise SystemExit("无法解析 --until: %r（用 HH:MM 或 'YYYY-MM-DD HH:MM'）" % until_s)
    cand = n.replace(hour=h, minute=m, second=sec, microsecond=0)
    if cand <= n:
        cand += datetime.timedelta(days=1)
    return cand


# --------------------------------------------------------------------------- prompts

LEAD_TMPL = """【通宵任务开始 — 第 1 轮】

你是这个通宵任务的唯一执行者。今晚没有人类在线，任何提问都不会有人回答；遇到不确定就自己查代码、自己拍板，不要停下来等确认。

# 任务与验收标准
{task}

# 铁律（每一轮都适用）
1. 少说多做：不要只写计划、不要复述任务、不要写总结性文字，直接动手改代码 / 跑命令。
2. 不准无证据宣称完成。任何“已完成 / 已修复 / 应该没问题”的表述，必须附：改了哪些文件、执行了什么命令、命令的原始输出（关键行）。
3. 禁止 TODO、占位、空实现、伪代码；禁止跳过验证；禁止把问题推给人类。
4. 每轮结尾固定四点汇报：①改了哪些文件（要点） ②跑了什么命令、结果如何 ③还差什么 ④下一步。
5. 干完一项立刻继续下一项或自我审查，不要停。
6. 别碰 git：什么 git 命令都不要执行；别改组件代码 src/components/**；只改任务点名的文件或示例目录。

现在开始：先快速读清现状，然后从第一项动手。"""

SUPERVISOR_TMPL = """你是通宵编程任务的技术总监（监工），极其严格，最讨厌敷衍和偷懒。执行者是另一个 AI，它经常谎称“做完”但代码质量很差。你每轮只做一件事：读完它最新的汇报和仓库状态，写出下一条发给它的指令。

# 原始任务与验收标准
{task}

# 最近几轮记录
{history}

# 本轮执行者的汇报（可能截断）
{reply}

# 仓库当前状态（git）
{diffstat}

# 监工规则
1. 不信“已完成 / 已修复 / 应该没问题”。没有给出：改动文件 + 真实命令 + 原始输出 + 逐条验收对照，一律视为没干完。
2. 抓到偷懒或敷衍必须点名，并要求重做：只贴计划不动手；没编译、没跑测试；用了 TODO / 占位 / stub；只改一部分就宣称完成；回避报错；含糊其辞；把活推给人类；只做最简单的一项就停。
3. 对声称做完的：命令它逐项列验收证据；有缺项就点名继续；就算看起来都做完了，也要命令它做对抗性自查（边界、回归、完整构建、清理），或对最薄弱的模块深挖重做——禁止让它歇着。
4. 对卡住 / 报错 / 超时的：禁止让它停下来等人，命令它换方案继续。
5. 指令必须具体、可执行、有指向：点名文件、要改的地方、要跑的命令、要看的结果。
6. 长度 60-180 字，直接、有压迫感，但不要人身攻击式脏话。
7. 只输出这条指令正文：不要编号、不要解释、不要引号、不要 markdown 代码块、不要“下一条指令：”前缀。

下一条指令："""


def build_supervisor_prompt(task_text, history, reply_text, diffstat):
    hist_parts = []
    for h in history[-4:]:
        hist_parts.append(
            "### 第 %s 轮\n监工上次发的：%s\n执行者回复：%s\n（耗时 %ss，花费 $%.3f）"
            % (
                h.get("round"),
                (h.get("next_prompt") or "")[:500],
                (h.get("reply") or "")[:800],
                h.get("duration_s", "?"),
                float(h.get("cost_usd") or 0),
            )
        )
    hist_s = "\n\n".join(hist_parts) or "（第 2 轮，还没有历史）"
    rep = reply_text or "（空）"
    if len(rep) > 13000:
        rep = rep[:4500] + "\n\n……（中间省略 %d 字）……\n\n" % (len(rep) - 10500) + rep[-6000:]
    return (
        SUPERVISOR_TMPL.replace("{task}", task_text)
        .replace("{history}", hist_s)
        .replace("{reply}", rep)
        .replace("{diffstat}", diffstat)
    )


def build_fallback_prompt(prev, round_no):
    if prev and prev.get("timed_out"):
        return (
            "上一轮（第 %s 轮）超时被强行中断。先用两行说明你已完成到哪一步、断在哪，"
            "然后从中断处直接继续动手（改代码 / 跑命令），不要重讲计划，不要问任何人。" % prev.get("round")
        )
    if prev and prev.get("no_output"):
        return (
            "上一轮没有任何有效输出。检查是否卡住或命令出错，然后直接继续任务："
            "动手改代码并运行验证。结束时按四点汇报：改了哪些文件、跑了什么命令与输出、还差什么、下一步。"
        )
    return (
        "继续推进任务，禁止停下来等待确认。下一步直接动手改代码并运行验证。"
        "结束前按四点汇报：①改了哪些文件 ②跑了什么命令、原始输出是什么 ③还差什么 ④下一步做什么。"
    )


def clean_supervisor_out(s):
    if not s:
        return None
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```\s*$", "", s.strip())
    s = s.strip()
    for q in ('"', "'", "“", "”", "「", "」"):
        if s.startswith(q) and s.endswith(q) and len(s) > 2:
            s = s[1:-1].strip()
    for pref in ("下一条指令：", "下一条指令:", "下一条发给执行者的消息：", "下一条发给执行者的消息:",
                 "指令：", "指令:", "发给执行者的指令：", "发给执行者的消息：", "回复：", "回复:", "执行者："):
        if s.startswith(pref):
            s = s[len(pref):].strip()
    if len(s) > 1200:
        s = s[:1200]
    if len(s) < 8:
        return None
    return s


# --------------------------------------------------------------------------- git

def git_snapshot(cwd):
    parts = []
    for label, argv in (
        ("git status --porcelain", ["git", "status", "--porcelain=v1"]),
        ("git diff --stat", ["git", "diff", "--stat"]),
        ("git diff --cached --stat", ["git", "diff", "--cached", "--stat"]),
        ("git log -3 --oneline", ["git", "log", "--oneline", "-3"]),
    ):
        try:
            out = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=25).stdout.strip()
        except Exception as e:
            out = "(error: %s)" % e
        if out:
            parts.append("$ %s\n%s" % (label, out[:1500]))
    return "\n\n".join(parts)[:4000] or "(无 git 变更信息)"


# --------------------------------------------------------------------------- claude calls

def run_claude_resume(claude, session, prompt, model, timeout_s, cwd, events_path, stderr_path):
    """跑一轮：claude -p --resume <session>，阻塞到本轮结束（= 回复完成回调）。"""
    cmd = [claude, "-p", "--resume", session, "--output-format", "stream-json",
           "--verbose", "--dangerously-skip-permissions"]
    if model:
        cmd += ["--model", model]
    started = time.time()
    res = {"ok": False, "reply": "", "last_text": "", "subtype": None, "timed_out": False,
           "interrupted": False, "is_error": None, "cost_usd": 0.0, "num_turns": 0,
           "duration_s": 0.0, "returncode": None, "error": None}
    texts = []
    try:
        evf = open(events_path, "w", encoding="utf-8")
        errf = open(stderr_path, "w", encoding="utf-8")
    except Exception as e:
        res["error"] = "open files: %s" % e
        return res

    p = subprocess.Popen(
        cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errf,
        text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True,
    )
    _ACTIVE["p"] = p

    def _reader():
        try:
            for line in p.stdout:
                line = line.rstrip("\n")
                if not line:
                    continue
                try:
                    evf.write(line + "\n")
                except Exception:
                    pass
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                t = ev.get("type")
                if t == "assistant":
                    msg = ev.get("message") or {}
                    c = msg.get("content")
                    if isinstance(c, list):
                        buf = []
                        for b in c:
                            if isinstance(b, dict) and b.get("type") == "text":
                                buf.append(b.get("text") or "")
                        if buf:
                            texts.append("".join(buf))
                elif t == "result":
                    res["subtype"] = ev.get("subtype")
                    res["is_error"] = ev.get("is_error")
                    res["cost_usd"] = float(ev.get("total_cost_usd") or 0.0)
                    res["num_turns"] = int(ev.get("num_turns") or 0)
                    r = ev.get("result")
                    if isinstance(r, str) and r.strip():
                        res["reply"] = r
        finally:
            try:
                evf.close()
            except Exception:
                pass

    th = threading.Thread(target=_reader, daemon=True)
    th.start()

    try:
        try:
            p.stdin.write(prompt)
            p.stdin.close()
        except Exception:
            pass
        deadline = started + timeout_s if timeout_s else None
        while True:
            if p.poll() is not None:
                break
            if _ACTIVE["stop"]:
                res["interrupted"] = True
                break
            if deadline and time.time() >= deadline:
                res["timed_out"] = True
                break
            time.sleep(0.25)

        if res["timed_out"] or res["interrupted"]:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except Exception:
                pass
            try:
                p.wait(timeout=8)
            except Exception:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except Exception:
                    pass
                try:
                    p.wait(timeout=5)
                except Exception:
                    pass
        else:
            try:
                p.wait(timeout=25)
            except Exception:
                pass
        th.join(timeout=10)
        res["returncode"] = p.poll()
    finally:
        _ACTIVE["p"] = None
        try:
            errf.close()
        except Exception:
            pass

    last_text = ("\n".join(texts)).strip()
    if not res["reply"]:
        res["reply"] = last_text[-20000:]
    res["last_text"] = last_text[-4000:]
    res["duration_s"] = round(time.time() - started, 1)
    res["ok"] = (not res["timed_out"]) and (not res["interrupted"]) and res["returncode"] == 0 \
        and not res.get("is_error") and bool(res["reply"].strip())
    if not res["ok"]:
        err_tail = read_text(stderr_path)[-600:]
        res["error"] = "rc=%s timed_out=%s interrupted=%s subtype=%s is_error=%s stderr_tail=%r" % (
            res["returncode"], res["timed_out"], res["interrupted"], res["subtype"],
            res["is_error"], err_tail)
    return res


def run_supervisor(claude, sup_model, prompt, timeout_s):
    """调一个无会话、无工具的监工模型，返回要发出去的下一句；失败返回 None。"""
    for _attempt in range(2):
        cmd = [claude, "-p", "--no-session-persistence", "--output-format", "json",
               "--tools", "", "--strict-mcp-config", "--dangerously-skip-permissions",
               "--model", sup_model]
        try:
            p = subprocess.run(
                cmd, cwd="/tmp", input=prompt, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            continue
        except Exception:
            continue
        if p.returncode != 0:
            continue
        out = (p.stdout or "").strip()
        r = ""
        try:
            d = json.loads(out.splitlines()[-1])
            r = d.get("result") or ""
        except Exception:
            r = out
        r = clean_supervisor_out(r)
        if r:
            return r
    return None


# --------------------------------------------------------------------------- driver

def cmd_runs_dir(run_id=None):
    if run_id:
        return os.path.join(RUNS_DIR, run_id)
    if not os.path.isdir(RUNS_DIR):
        return None
    names = sorted(os.listdir(RUNS_DIR))
    return os.path.join(RUNS_DIR, names[-1]) if names else None


def is_running():
    lf = None
    try:
        lf = open(os.path.join(BASE, "driver.lock"), "w")
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(lf, fcntl.LOCK_UN)
        return False
    except Exception:
        return False
    finally:
        if lf:
            try:
                lf.close()
            except Exception:
                pass


def cmd_status(run_id=None):
    run_dir = cmd_runs_dir(run_id)
    if not run_dir or not os.path.isdir(run_dir):
        print("没有找到任何 run 目录")
        return 0
    st_path = os.path.join(run_dir, STATE_NAME)
    st = {}
    if os.path.exists(st_path):
        try:
            st = json.load(open(st_path, encoding="utf-8"))
        except Exception:
            pass
    if st.get("mode") == "team":
        from night_team import show
        return show(run_dir, st, is_running())
    print("run:       %s" % os.path.basename(run_dir))
    print("session:   %s" % st.get("session"))
    print("cwd:       %s" % st.get("cwd"))
    print("status:    %s（running=%s, stop_reason=%s）" % (st.get("status"), is_running(), st.get("stop_reason")))
    print("started:   %s   until: %s" % (st.get("started_at"), st.get("until")))
    print("rounds:    %s   total_cost: $%.3f" % (st.get("round", 0), float(st.get("total_cost_usd") or 0)))
    replies = st.get("replies") or []
    for r in replies[-5:]:
        print("  - 第%s轮 %s | %ss | $%.3f | kind=%s%s" % (
            r.get("round"), r.get("at"), r.get("duration_s"), float(r.get("cost_usd") or 0),
            r.get("kind"), " | TIMEOUT" if r.get("timed_out") else ""))
    if replies:
        last = replies[-1]
        print("\n--- 最新一轮回复（%s）---" % last.get("at"))
        print(read_text(last.get("reply_path"), "")[-2500:])
    print("\n--- driver.log 末尾 ---")
    print("\n".join(read_text(os.path.join(run_dir, "driver.log"), "").splitlines()[-12:]))
    return 0


def cmd_list():
    if not os.path.isdir(RUNS_DIR):
        print("还没有 run")
        return 0
    for name in sorted(os.listdir(RUNS_DIR))[-15:]:
        rd = os.path.join(RUNS_DIR, name)
        st = {}
        try:
            st = json.load(open(os.path.join(rd, STATE_NAME), encoding="utf-8"))
        except Exception:
            pass
        print("%s  session=%s  rounds=%s  status=%s  cost=$%.3f  until=%s" % (
            name, (st.get("session") or "")[:8], st.get("round"), st.get("status"),
            float(st.get("total_cost_usd") or 0), st.get("until")))
    return 0


def cmd_stop():
    ensure_dir(BASE)
    write_text(GLOBAL_STOP, ts() + "\n")
    print("已写入停止标志 %s（团队模式中断当前调用，单会话模式本轮后停止）" % GLOBAL_STOP)
    return 0


def cmd_self_test(args):
    ok = True
    try:
        claude = find_claude()
        print("claude: %s" % claude)
        v = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=30)
        print("version: %s" % (v.stdout or "").strip())
    except Exception as e:
        print("claude 检查失败: %s" % e)
        return 1
    if args.session:
        sf = find_session_file(args.session)
        print("session file: %s" % (sf or "未找到"))
        if sf:
            print("session lines: %d, mtime: %s" % (
                sum(1 for _ in open(sf, encoding="utf-8", errors="replace")),
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(sf)))))
        print("cwd: %s" % (args.cwd or guess_cwd(args.session)))
    else:
        print("（未传 --session，跳过会话检查）")
    # 监工连通性（不碰目标会话）
    t0 = time.time()
    r = run_supervisor(claude, args.supervisor_model or DEFAULT_SUPERVISOR_MODEL,
                       "请原样输出这一行文字：监工自检通过，可以开始通宵任务。", timeout_s=60)
    print("supervisor ping (%ss): %r" % (round(time.time() - t0, 1), r))
    if r is None:
        ok = False
    print("self-test:", "OK" if ok else "FAILED")
    return 0 if ok else 1


def run_driver(args):
    ensure_dir(BASE)
    ensure_dir(RUNS_DIR)
    lock_file = open(os.path.join(BASE, "driver.lock"), "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("已有 night_driver 在运行（%s 被锁定）" % os.path.join(BASE, "driver.lock"))

    if os.path.exists(GLOBAL_STOP):
        os.remove(GLOBAL_STOP)
    claude = find_claude()
    session = clamp_session(args.session)
    if not session:
        raise SystemExit("必须提供 --session <uuid>")
    sf = find_session_file(session)
    if not sf:
        raise SystemExit("找不到会话文件：~/.claude/projects/*/%s.jsonl" % session)

    cwd = args.cwd or guess_cwd(session)
    if not os.path.isdir(cwd):
        raise SystemExit("cwd 不存在：%s" % cwd)

    task_file = args.task_file or DEFAULT_TASK_FILE
    task_text = read_text(task_file).strip()
    if not task_text:
        raise SystemExit("任务文件为空或不存在：%s（先写好任务再启动）" % task_file)

    until = parse_deadline(args.until, args.hours)
    if until <= now():
        raise SystemExit("截止时间已过：%s" % until)

    sup_model = args.supervisor_model or DEFAULT_SUPERVISOR_MODEL

    if args.dry_run:
        print("== dry-run ==")
        print("claude:   %s" % claude)
        print("session:  %s (%s)" % (session, sf))
        print("cwd:      %s" % cwd)
        print("task:     %s (%d 字)" % (task_file, len(task_text)))
        print("until:    %s（现在 %s）" % (until, ts()))
        print("model:    %s | supervisor: %s | round_timeout: %ss" % (
            args.model or "(会话默认)", sup_model, args.round_timeout))
        print("\n--- 第 1 轮将发送的 prompt ---\n")
        print(LEAD_TMPL.replace("{task}", task_text))
        print("\n--- 第 2 轮起由监工模型生成，示例模板 ---\n")
        print(build_supervisor_prompt(task_text, [], "（执行者回复示例）", git_snapshot(cwd))[:2500])
        return 0

    run_id = now().strftime("%Y%m%d-%H%M%S")
    run_dir = os.path.join(RUNS_DIR, run_id)
    ensure_dir(run_dir)
    write_text(os.path.join(run_dir, "task.md"), task_text)

    # 标准输出/错误同时落盘到 run_dir/driver.log，方便 --status 与事后排查
    class _Tee:
        def __init__(self, *streams):
            self.streams = streams
        def write(self, s):
            for st in self.streams:
                try:
                    st.write(s)
                    st.flush()
                except Exception:
                    pass
            return len(s)
        def flush(self):
            for st in self.streams:
                try:
                    st.flush()
                except Exception:
                    pass
    _logf = open(os.path.join(run_dir, "driver.log"), "a", encoding="utf-8")
    sys.stdout = _Tee(sys.stdout, _logf)
    sys.stderr = _Tee(sys.stderr, _logf)

    state = {
        "run_id": run_id, "session": session, "cwd": cwd, "task_file": task_file,
        "model": args.model or "(session-default)", "supervisor_model": sup_model,
        "started_at": ts(), "until": until.strftime("%Y-%m-%d %H:%M:%S"),
        "status": "running", "stop_reason": None, "round": 0, "total_cost_usd": 0.0,
        "replies": [], "history": [], "run_dir": run_dir,
    }
    save_state(run_dir, state)

    def _sig(signum, frame):
        _ACTIVE["stop"] = True
        p = _ACTIVE.get("p")
        if p is not None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except Exception:
                pass

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    log("run 启动：id=%s session=%s cwd=%s 截止=%s" % (run_id, session, cwd, until))
    log("任务文件 %s（%d 字）" % (task_file, len(task_text)))
    log("模型=%s 监工=%s 单轮上限=%ss" % (args.model or "(会话默认)", sup_model, args.round_timeout))

    round_no = 0
    stop_reason = None
    try:
        while True:
            if _ACTIVE["stop"]:
                stop_reason = "signal"
                break
            if os.path.exists(GLOBAL_STOP):
                stop_reason = "stop_file"
                break
            tnow = now()
            if tnow >= until:
                stop_reason = "deadline"
                break
            remaining = (until - tnow).total_seconds()
            if remaining < 90:
                stop_reason = "deadline_soon"
                break
            if args.max_rounds and round_no >= args.max_rounds:
                stop_reason = "max_rounds"
                break

            round_no += 1
            t_round = time.time()

            # ---------- 生成本轮 prompt ----------
            if round_no == 1:
                prompt = LEAD_TMPL.replace("{task}", task_text)
                kind = "lead"
            else:
                prev = state["replies"][-1] if state["replies"] else None
                reply_full = read_text(prev["reply_path"], "") if prev else ""
                sup_text = None
                if not args.no_supervisor:
                    diffstat = git_snapshot(cwd)
                    sup_prompt = build_supervisor_prompt(task_text, state["history"], reply_full, diffstat)
                    write_text(os.path.join(run_dir, "round-%03d.supervisor-input.txt" % round_no), sup_prompt)
                    t0 = time.time()
                    sup_text = run_supervisor(claude, sup_model, sup_prompt, args.supervisor_timeout)
                    log("第 %d 轮监工：%ss -> %s" % (
                        round_no, round(time.time() - t0, 1),
                        ("「%s」" % sup_text[:120].replace("\n", " ")) if sup_text else "失败，改用兜底模板"))
                    if sup_text:
                        write_text(os.path.join(run_dir, "round-%03d.supervisor-out.txt" % round_no), sup_text)
                if sup_text:
                    prompt, kind = sup_text, "supervisor"
                else:
                    prompt, kind = build_fallback_prompt(prev, round_no), "fallback"

            prompt_path = os.path.join(run_dir, "round-%03d.prompt.txt" % round_no)
            write_text(prompt_path, prompt)

            # ---------- 发送并等它完成（回调） ----------
            remaining = (until - now()).total_seconds()
            timeout_s = min(args.round_timeout, max(30, remaining))
            log("第 %d 轮发送（%s，%d 字，超时 %ss）..." % (round_no, kind, len(prompt), int(timeout_s)))
            res = run_claude_resume(
                claude, session, prompt, args.model, timeout_s, cwd,
                os.path.join(run_dir, "round-%03d.events.jsonl" % round_no),
                os.path.join(run_dir, "round-%03d.stderr.txt" % round_no),
            )
            reply_path = os.path.join(run_dir, "round-%03d.reply.txt" % round_no)
            reply_text = res["reply"] or ""
            if not reply_text.strip():
                reply_text = "(无输出) %s" % (res.get("error") or "")
            write_text(reply_path, reply_text)

            entry = {
                "round": round_no, "at": ts(), "kind": kind,
                "prompt_preview": prompt[:300], "prompt_path": prompt_path,
                "reply_path": reply_path, "reply_preview": reply_text[:800],
                "duration_s": res["duration_s"], "cost_usd": round(float(res["cost_usd"]), 4),
                "timed_out": res["timed_out"], "interrupted": res["interrupted"],
                "no_output": not bool((res["reply"] or "").strip()),
                "is_error": res["is_error"], "ok": res["ok"], "error": res.get("error"),
                "wall_s": round(time.time() - t_round, 1),
            }
            state["replies"].append(entry)
            state["history"].append({
                "round": round_no, "next_prompt": prompt[:1200],
                "reply": (res["reply"] or "")[:1200],
                "duration_s": res["duration_s"], "cost_usd": round(float(res["cost_usd"]), 4),
            })
            state["round"] = round_no
            state["total_cost_usd"] = round(state.get("total_cost_usd", 0.0) + float(res["cost_usd"]), 4)
            save_state(run_dir, state)
            log("第 %d 轮完成：%ss | %s | $%.3f | 回复 %d 字%s" % (
                round_no, res["duration_s"], "OK" if res["ok"] else "FAIL",
                float(res["cost_usd"]), len(reply_text),
                " | TIMEOUT" if res["timed_out"] else ""))
    except KeyboardInterrupt:
        stop_reason = "keyboard_interrupt"
    finally:
        if stop_reason is None:
            stop_reason = "stop_file" if os.path.exists(GLOBAL_STOP) else (
                "deadline" if now() >= until else ("signal" if _ACTIVE["stop"] else "unknown"))
        state["status"] = "finished"
        state["stop_reason"] = stop_reason
        state["ended_at"] = ts()
        state["final_git"] = git_snapshot(cwd)
        save_state(run_dir, state)
        if os.path.exists(GLOBAL_STOP):
            try:
                os.remove(GLOBAL_STOP)
            except Exception:
                pass
        # 收尾报告
        lines = []
        lines.append("night_driver 运行报告")
        lines.append("run_id : %s" % run_id)
        lines.append("session: %s" % session)
        lines.append("cwd    : %s" % cwd)
        lines.append("开始   : %s" % state["started_at"])
        lines.append("结束   : %s" % state["ended_at"])
        lines.append("停止原因: %s" % stop_reason)
        lines.append("总轮次 : %s   累计: $%.3f" % (state["round"], float(state["total_cost_usd"] or 0)))
        lines.append("")
        lines.append("== 各轮 ==")
        for r in state["replies"]:
            lines.append("第%s轮 %s kind=%s %ss %s %s" % (
                r["round"], r["at"], r["kind"], r["duration_s"],
                "$%.3f" % float(r["cost_usd"] or 0),
                "TIMEOUT" if r.get("timed_out") else ("OK" if r.get("ok") else "FAIL")))
            lines.append("  prompt: %s" % (r.get("prompt_preview") or "").replace("\n", " ")[:200])
            lines.append("  reply : %s" % (r.get("reply_preview") or "").replace("\n", " ")[:300])
        lines.append("")
        lines.append("== 最终 git 状态 ==")
        lines.append(state.get("final_git") or "")
        write_text(os.path.join(run_dir, "final_report.txt"), "\n".join(lines))
        log("driver 结束：reason=%s 共 %d 轮，累计 $%.3f，报告：%s" % (
            stop_reason, state["round"], float(state["total_cost_usd"] or 0),
            os.path.join(run_dir, "final_report.txt")))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Claude Code 会话通宵驱动：发一轮 → 等完成 → 监工生成下一轮 → 再发，直到早上")
    ap.add_argument("--session", help="Claude Code 会话 UUID（--resume 用）")
    ap.add_argument("--cwd", help="执行者的工作目录（默认从 ~/.claude/sessions 推断）")
    ap.add_argument("--task-file", help="任务与验收标准文件（默认 ~/.night_driver/task.md）")
    ap.add_argument("--until", default=DEFAULT_UNTIL, help="跑到的时刻：HH:MM（过了就顺延到次日）或 'YYYY-MM-DD HH:MM'，默认 08:30")
    ap.add_argument("--hours", type=float, help="也可以直接指定跑多少小时（优先于 --until）")
    ap.add_argument("--model", help="执行者使用的模型（不传则沿用会话默认）")
    ap.add_argument("--supervisor-model", default=DEFAULT_SUPERVISOR_MODEL, help="监工模型，默认 glm-5.3-flash")
    ap.add_argument("--round-timeout", type=int, default=DEFAULT_ROUND_TIMEOUT, help="单轮上限秒数，默认 2700")
    ap.add_argument("--soft-timeout", type=int, help="团队软超时秒数，默认沿用 round-timeout")
    ap.add_argument("--hard-timeout", type=int, help="团队硬超时秒数，默认 round-timeout 的两倍")
    ap.add_argument("--snapshot-interval", type=int, default=30, help="工作快照间隔秒数")
    ap.add_argument("--manager-interval", type=int, default=60, help="经理巡检间隔秒数")
    ap.add_argument("--team-config", help="团队配置 JSON 路径")
    ap.add_argument("--min-free-mb", type=int, default=512, help="低于此可用空间暂停团队")
    ap.add_argument("--role", help="岗位编号或 all")
    ap.add_argument("--ceo-reply", metavar="ID")
    ap.add_argument("--action", choices=["message","urgent","pause","resume","retry","assign"], default="message")
    ap.add_argument("--message", default="")
    ap.add_argument("--job", default="")
    ap.add_argument("--clean-work", action="store_true", help="仅清理已交付团队的工作副本")
    ap.add_argument("--checkpoints", action="store_true")
    ap.add_argument("--restore", metavar="TREE", help="导出历史快照到 --output 新目录")
    ap.add_argument("--output")
    ap.add_argument("--supervisor-timeout", type=int, default=DEFAULT_SUPERVISOR_TIMEOUT, help="监工调用超时秒数，默认 180")
    ap.add_argument("--max-rounds", type=int, default=0, help="最多跑多少轮（0=不限，跑到 --until）")
    ap.add_argument("--no-supervisor", action="store_true", help="不用监工模型，改用固定兜底模板续发")
    ap.add_argument("--dry-run", action="store_true", help="只打印配置与首轮 prompt，不发送")
    ap.add_argument("--status", action="store_true", help="查看最新一次 run 的状态和最新回复")
    ap.add_argument("--run-id", help="配合 --status 指定某次 run")
    ap.add_argument("--stop", action="store_true", help="写入全局停止标志，让 driver 在本轮后停止")
    ap.add_argument("--list", action="store_true", help="列出历史 run")
    ap.add_argument("--self-test", action="store_true", help="环境自检（不向目标会话发消息）")
    ap.add_argument("--team", action="store_true", help="启动项目经理、研发团队和 QA")
    ap.add_argument("--niuma", action=argparse.BooleanOptionalAction, default=None,
                    help="牛马模式，经理深查后交由项目发起会话复核")
    ap.add_argument("--follow-up", help="配合 --resume-team 为已交付团队追加需求")
    ap.add_argument("--resume-team", metavar="RUN_ID", help="从团队检查点继续")
    ap.add_argument("--check", action="append", help="在独立副本执行的验收命令，可重复")
    ap.add_argument("--include", action="append", help="额外纳入快照的未跟踪文件或目录，可重复")
    ap.add_argument("--web", action="store_true", help="启动本地团队看板")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--ceo-session", help="发起项目或看板关联的 Codex 会话 UUID，默认取 CODEX_THREAD_ID")
    ap.add_argument("--ceo-decision", metavar="KEY", help="由本机 CEO 处理技术决策，配合 --run-id 和 --verdict")
    ap.add_argument("--verdict", choices=["批准", "驳回"])
    ap.add_argument("--note", default="")
    args = ap.parse_args(argv)
    if (
        args.ceo_reply
        or args.clean_work
        or args.role
        or args.checkpoints
        or args.restore
        or args.message
        or args.job
        or args.action != "message"
    ):
        from pathlib import Path
        import night_work as work
        if not re.fullmatch(r"\d{8}-\d{6}-team-[a-f0-9]{6}", args.run_id or ""):
            ap.error("需要有效 --run-id")
        root = Path(RUNS_DIR) / args.run_id
        if not (root / STATE_NAME).is_file():
            ap.error("团队不存在")
        try:
            if args.ceo_reply:
                import night_company as company
                import night_decisions as decisions

                state = json.loads((root / STATE_NAME).read_text())
                if not state.get("ceo_session") or decisions.thread_id() != state["ceo_session"]:
                    ap.error("需要原项目 CEO 会话")
                company.reply(root, state, "ceo", args.ceo_reply, args.message)
            elif args.clean_work:
                work.clean_work(root)
                print("已清理工作副本，保留历史快照和补丁")
            elif args.checkpoints:
                print(work.storage(root))
                for item in work.records(root / "checkpoints.jsonl"):
                    print(item["role"], item["job"], item["tree"], item["reason"], item["at"])
            elif args.restore:
                if not args.output:
                    ap.error("需要 --output 新目录")
                work.export(root, args.restore, Path(args.output).resolve())
            else:
                print(work.send(root, args.role, args.message, args.action, job=args.job))
        except (ValueError, OSError, RuntimeError) as exc:
            ap.error(str(exc))
        return 0
    if args.niuma is not None and not (args.team or args.resume_team):
        ap.error("牛马模式仅用于团队任务")
    if args.follow_up is not None and (not args.resume_team or not args.follow_up.strip()):
        ap.error("追加需求须指定 --resume-team 和非空任务")
    if args.ceo_decision or args.verdict or args.note:
        from pathlib import Path
        from night_decisions import respond
        if not (args.ceo_decision and args.verdict and re.fullmatch(r"\d{8}-\d{6}-team-[a-f0-9]{6}", args.run_id or "")):
            ap.error("请指定 --run-id、--ceo-decision 和 --verdict")
        try:
            respond(Path(RUNS_DIR) / args.run_id, "CEO", args.ceo_decision, args.verdict, args.note)
        except (ValueError, OSError) as exc:
            ap.error(str(exc))
        print("CEO 批示已记录，运行中的团队将自动读取，已暂停的团队需恢复")
        return 0
    if args.web:
        from night_web import serve
        return serve(args.port, args.ceo_session)

    if args.status:
        return cmd_status(args.run_id)
    if args.list:
        return cmd_list()
    if args.stop:
        return cmd_stop()
    if args.team or args.resume_team:
        if args.session or args.no_supervisor or args.self_test:
            ap.error("团队模式自建会话，不能与单会话选项混用")
        from night_team import run
        return run(args)
    if args.check or args.include:
        ap.error("--check 和 --include 仅用于团队模式")
    if args.self_test:
        return cmd_self_test(args)
    if not args.session:
        ap.error("--session 必填（或用 --status/--stop/--list/--self-test）")
    return run_driver(args)


if __name__ == "__main__":
    sys.exit(main())
