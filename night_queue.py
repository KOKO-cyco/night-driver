"""Event-driven scheduling for one PM, one tester and up to three developers."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path
import json
import re
import time
import uuid

import night_work as work
from night_runtime import RolePaused

DEV_ROLES = work.ROLES[1:4]
DEV = """你是研发。只修改分配的 files。遵守项目规范，禁止削弱验收。用 mcp__night__bash 编译、调试、
运行生成脚本并自测。可用 Read 检查图片。测试产物写 build/ 或 /tmp。提交前必须在沙箱实际执行有意义的
基础自测，失败先修复。返回 JSON {"report":"改动、自测证据、风险","self_test":"从仓库根目录可重复执行的模块自测命令"}。
命令将在仅包含提交文件的独立干净副本再次执行。不要依赖其他研发尚未提交的代码。"""
DESIGN = """你是兼任策划的 QA。当前没有新模块可测。结合任务、当前队列和老板指示，产出研发能直接采用的具体方案。
游戏项目可写剧情、对白、关卡触发与玩法规则，其他项目设计用户流程、边界与异常情形。附可执行验收用例。
仅做只读策划，不改代码，不声称已测试或降低验收要求。只返回 JSON {"proposal":"具体设计","cases":"步骤和预期"}。"""
EARLY = """你是 QA。立即针对最新已合入的模块做独立测试，不等其他模块。用 mcp__night__bash 编译、
复现、写测试、跑模拟器，必要时用 Read 审图。未集成模块请标明。输出 JSON
{"evidence":"实测命令、结果、风险","bugs":[{"title":"缺陷标题","steps":"复现、预期和实际"}],"fixed":["复测已修复的缺陷编号"]}。"""
MANAGE = """你是值班项目经理。检查实时进度、当前合入代码、接口冲突、超时、失败和 QA 缺陷，拆出下一批可并行事项。
检查上次入队回执和 QA 策划。只新增有具体需求依据且尚未安排的工作，禁止重派已完成工作。阻塞时可发指令或把任务转给其他研发。
仅返回 JSON {"board":"需求完成情况和阻塞","jobs":[],"actions":[{"role":"dev1","action":"message","text":"协调意见","job":""}]}。
action 可选 message 催促、urgent 插单、pause、resume、assign 转派或 retry 重试；后两者 job 必填任务 ID。
重试只写 actions，jobs 不得包含已有编号。需要新增工作必须填 jobs，口头说明不算派单。不需要动作时返回空数组。不要越过 CEO 或董事长授权。"""
FORMAT = """
每批可排最多 32 项，研发槽位只有三个。每项格式 {"id":"api","task":"具体实现和自测要求","files":["src/a.c"],"depends_on":[]}
依赖填写同批前置任务 id 数组。仅真正有依赖才指定。相同文件禁止同时编辑，文件名应相对项目根目录，不使用通配符。
"""


def validate(jobs, existing=()):
    if not isinstance(jobs, list) or len(jobs) + len(existing) > 32:
        raise ValueError("单次计划最多 32 项")
    deps = {j["id"]: set(j["depends_on"]) for j in existing}
    result = []
    for i, job in enumerate(jobs, len(existing) + 1):
        if not isinstance(job, dict):
            raise ValueError("任务必须为对象")
        task, files = job["task"], job["files"]
        key, needs = job.get("id", f"T{i}"), job.get("depends_on", [])
        if not isinstance(key, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,60}", key) or key in deps:
            raise ValueError("任务编号重复或无效")
        if not isinstance(task, str) or not task.strip() or not isinstance(files, list) or not files:
            raise ValueError("缺少任务或文件")
        if not isinstance(needs, list) or not all(isinstance(n, str) for n in needs):
            raise ValueError("无效依赖")
        for name in files:
            if (not isinstance(name, str) or not name or Path(name).is_absolute()
                    or any(part in ("", ".", "..", ".git") for part in name.split("/"))):
                raise ValueError(f"无效相对路径 {name!r}")
        deps[key] = set(needs)
        result.append(dict(id=key, task=task, files=files, depends_on=needs, state="ready", attempts=0))
    done = set()
    while len(done) < len(deps):
        ready = {k for k, need in deps.items() if need <= done} - done
        if not ready:
            raise ValueError("任务依赖不存在或有循环")
        done.update(ready)
    return result


def validate_plan(answer, existing, initial=False):
    if not isinstance(answer.get("board"), str) or not answer["board"].strip():
        raise ValueError("需要 board 文本")
    jobs = answer.get("jobs")
    if not isinstance(jobs, list):
        raise ValueError("需要 jobs 数组，无新增时填 []")
    if initial:
        if not jobs and not (answer.get("verify") is True or answer.get("decision")):
            raise ValueError("无任务时需明确验收或提出决策")
        return validate(jobs), []
    actions = answer.get("actions", [])
    if not isinstance(actions, list):
        raise ValueError("actions 必须为数组")
    known = {j["id"] for j in existing}
    skipped, additions = [], []
    for job in jobs:
        if not isinstance(job, dict):
            raise ValueError("jobs 元素必须为对象")
        key = job.get("id")
        if key in known:
            skipped.append(key)
        else:
            additions.append(job)
    extra = validate(additions, existing)
    available = known | {j["id"] for j in extra}
    for a in actions:
        if not isinstance(a, dict) or a.get("role") not in (*DEV_ROLES, "qa") or a.get("action") not in work.ACTIONS:
            raise ValueError("无效调度岗位或动作")
        text = a.get("text", "")
        if not isinstance(text, str) or len(text) > 4000 or (a["action"] in ("urgent", "message") and not text.strip()):
            raise ValueError("调度消息须为 1 到 4000 字")
        if a["action"] in ("retry", "assign") and (a.get("job") not in available or a["role"] not in DEV_ROLES):
            raise ValueError("重试和转派需指定有效任务 ID 和研发岗位")
    return extra, skipped


def confirm_dispatch(team, additions, skipped):
    team.save()
    saved = json.loads((team.root / "state.json").read_text())
    ids = [j["id"] for j in additions]
    expected = [j["id"] for j in team.s["queue"]]
    if [j["id"] for j in saved["queue"]] != expected or not set(ids) <= set(expected):
        raise ValueError("派单落盘校验失败")
    team.s["dispatch"] = dict(at=time.time(), added=ids, skipped=skipped, total=len(expected))
    team.log(f"派单回读确认 新增 {ids} 保留原任务 {skipped} 队列共 {len(expected)} 项")
    team.save()


def ready_job(jobs, role):
    done = {j["id"] for j in jobs if j["state"] == "merged"}
    busy = [Path(f) for j in jobs if j["state"] == "running" for f in j["files"]]
    for j in jobs:
        if j["state"] != "ready" or j.get("assigned", role) != role or not set(j["depends_on"]) <= done:
            continue
        if not any(p.is_relative_to(q) or q.is_relative_to(p) for p in map(Path, j["files"]) for q in busy):
            return j


def defects(s, report, tree):
    bugs = s.setdefault("bugs", [])
    for b in report.get("bugs", []):
        if not isinstance(b, dict) or not b.get("title") or not b.get("steps"):
            raise ValueError("缺陷需要标题和复现步骤")
        if not any(x["title"] == b["title"] and x["state"] == "open" for x in bugs):
            bugs.append(dict(id=f"B{len(bugs)+1}", title=b["title"], steps=b["steps"],
                             state="open", tree=tree))
    for b in bugs:
        if b["id"] in report.get("fixed", []) and b["tree"] != tree:
            b.update(state="verified", verified=tree)


def develop_one(team, role, job, base):
    name = job["attempt"]
    path = team.checkout(role, base, job["id"], job.get("recovery"))
    context = {k: job[k] for k in ("id", "task", "files", "depends_on")}
    context.update(last_error=job.get("error"), bugs=team.s.get("bugs", []))
    report = None
    try:
        report = team.answer(role, path, DEV, context)
    finally:
        record = team.capture(role, path, "任务结束")
        try:
            patch = work.submission(team.root, record, job["files"], name)
        except Exception as exc:
            if report is not None:
                raise
            team.log(f"保存补丁失败 {exc}")
        else:
            with team.mutex:
                job.update(patch=patch.name, recovery=record)
                team.save()
    script = report.get("self_test")
    if not isinstance(script, str) or not script.strip() or script.strip() in ("true", ":", "exit 0"):
        raise ValueError("缺少可复现的基础自测")
    candidate = work.merge(team.root, base, patch.read_bytes())
    test = team.checkout("test-" + role, candidate, job["id"])
    prefix = team.root / (name + "-selftest")
    rc = team.check(test, script, prefix, role)
    if rc:
        raise ValueError("基础自测失败 " + team.output(prefix)[-1400:])
    return patch, str(report["report"])[-3000:]


def inspect(team, role, tree, context):
    cwd = team.checkout(role, tree)
    if role == "qa" and "planning" in context:
        try:
            return {"design": team.answer(role, cwd, DESIGN, context)}
        finally:
            team.s.pop("qa_pending", None)
    if role == "pm":
        previews = {}
        snapshots = context.pop("snapshots")
        for j in context["queue"]:
            point = snapshots.get(j.get("role"))
            if j["state"] == "running" and point and point["attempt"] == j["attempt"]:
                with work.index(team.root, team.root, point["base"]) as git:
                    diff = git("diff", "--no-ext-diff", "--no-renames", point["base"], point["tree"], "--", *j["files"])
                previews[j["id"]] = diff[:3000].decode(errors="replace")
        context["in_progress"] = previews
        return team.answer(role, cwd, MANAGE + FORMAT, context)
    try:
        result = team.answer(role, cwd, EARLY, context)
        team.s.pop("qa_pending", None)
        return {"tested": result}
    finally:
        team.capture(role, cwd, "阶段测试")


def finish(team, role, job, tree, future):
    s = team.s
    try:
        result = future.result()
        if not job:
            s.setdefault("management_errors", {}).pop(role, None)
        if job:
            patch, report = result
            if role in team.interrupts or s.get("paused_roles", {}).get(role):
                raise RolePaused(role)
            s["tree"] = work.merge(team.root, s["tree"], patch.read_bytes())
            job.update(state="merged", tree=s["tree"], report=report, error="")
            s["reports"].append(job["id"] + " " + report)
            team.log(f"合入 {job['id']} {patch.name}")
        elif role == "qa" and "design" in result:
            result = result["design"]
            s["qa_design"] = dict(round=s["round"], proposal=result["proposal"], cases=result["cases"], at=time.time())
            team.log("QA 策划已保存，等待经理审阅")
        elif role == "qa":
            result = result["tested"]
            defects(s, result, tree)
            s["module_qa"] = dict(tree=tree, evidence=str(result["evidence"])[-3000:])
        else:
            jobs = s["queue"]
            extra, skipped = validate_plan(result, jobs)
            s["board"] = result["board"]
            jobs.extend(extra)
            s.pop("dispatch", None)
            confirm_dispatch(team, extra, skipped)
            for a in result.get("actions", []):
                if a["role"] in (*DEV_ROLES, "qa"):
                    work.send(team.root, a["role"], a.get("text", ""), a["action"], "项目经理", a.get("job", ""))
    except Exception as e:
        team.log(f"{role} {type(e).__name__} {e}")
        if job:
            record = s.get("snapshots", {}).get(role)
            if record and record.get("attempt") == job["attempt"]:
                job["recovery"] = record
            job["error"] = str(e)[-2000:]
            if isinstance(e, InterruptedError) or role in team.interrupts:
                job["state"] = "ready"
                job["attempts"] -= 1
                if role not in team.interrupts:
                    job["assigned"] = role
            else:
                job["state"] = "ready" if job["attempts"] < 2 else "failed"
        elif not isinstance(e, RolePaused):
            s.setdefault("management_errors", {})[role] = str(e)[-1000:]
    finally:
        team.interrupts.discard(role)
        team.save()


def run(team):
    s = team.s
    if "queue" not in s:
        s["queue"] = validate(s["jobs"])
    jobs = s["queue"]
    s.setdefault("reports", [])
    for j in jobs:
        if j["state"] in ("running", "failed"):
            if j["state"] == "running":
                role = j["role"]
                meta = team.work / ("." + role + ".json")
                if meta.exists():
                    info = json.loads(meta.read_text())
                    if info["attempt"] == j["attempt"]:
                        team.locations[role] = info
                        team.capture(role, team.work / role, "异常退出后恢复")
            j.update(state="ready", attempts=0)
            cached = s.get("snapshots", {}).get(j.get("role"))
            if cached and cached.get("attempt") == j.get("attempt"):
                j["recovery"] = cached
    running = {}
    next_pm = time.monotonic() + team.manage_interval
    inspected = s.get("module_qa", {}).get("tree")
    alerted = set()
    planning = None
    planned = s.get("qa_design", {}).get("round") == s["round"]
    with ThreadPoolExecutor(max_workers=5) as pool:
        try:
            while True:
                team.controls()
                team.guard()
                with team.mutex:
                    for future in list(running):
                        if future.done():
                            finish(team, *running.pop(future), future)
                    if s.get("qa_pending") and s.get("paused_roles", {}).get("qa"):
                        inspected = None
                    busy = {v[0] for v in running.values()}
                    paused = {r for r, value in s.get("paused_roles", {}).items() if value}
                    free = set(work.ROLES) - busy - paused
                    for role in DEV_ROLES:
                        if role not in free:
                            continue
                        job = ready_job(jobs, role)
                        if job:
                            tree = s["tree"]
                            job.update(state="running", role=role, attempts=job["attempts"]+1,
                                       attempt=f"{team.batch}-{role}-{uuid.uuid4().hex[:8]}", base=tree)
                            team.save()
                            running[pool.submit(develop_one, team, role, job, tree)] = (role, job, tree)
                    unfinished = [j for j in jobs if j["state"] != "merged"]
                    if planning in running and (s["tree"] != running[planning][2] or not unfinished):
                        team.interrupts.add("qa")
                    if not unfinished and not running:
                        break
                    if unfinished and "qa" in free and inspected != s["tree"] and s["reports"]:
                        inspected = s["tree"]
                        context = dict(reports=s["reports"][-5:], bugs=s.get("bugs", []))
                        running[pool.submit(inspect, team, "qa", inspected, context)] = ("qa", None, inspected)
                    elif unfinished and "qa" in free and not planned and any(j["state"] == "running" for j in jobs):
                        planned = True
                        context = dict(planning=True, board=s["board"], jobs=[dict(id=j["id"], task=j["task"]) for j in jobs])
                        planning = pool.submit(inspect, team, "qa", s["tree"], context)
                        running[planning] = ("qa", None, s["tree"])
                    alerts = {j["attempt"] for j in unfinished if j.get("error") and j.get("attempt")}
                    alerts.update(a["log"] for a in s.get("activity", {}).values()
                                  if a.get("warning") and a["status"] == "running")
                    if s["reports"] and any(r in free and not ready_job(jobs, r) for r in DEV_ROLES):
                        alerts.add("idle-" + s["tree"])
                    if s.get("qa_design", {}).get("round") == s["round"]:
                        alerts.add("design")
                    alerts.update(b["id"] for b in s.get("bugs", []) if b["state"] == "open")
                    if unfinished and "pm" in free and (alerts-alerted or time.monotonic() >= next_pm):
                        alerted |= alerts
                        next_pm = time.monotonic() + team.manage_interval
                        context = json.loads(json.dumps(dict(board=s["board"], queue=jobs, snapshots=s.get("snapshots", {}), bugs=s.get("bugs", []),
                                                             activity=s.get("activity", {}), dispatch=s.get("dispatch"), qa_design=s.get("qa_design"), qa=s.get("module_qa"))))
                        running[pool.submit(inspect, team, "pm", s["tree"], context)] = ("pm", None, s["tree"])
                    if not running and unfinished:
                        if not any(ready_job(jobs, role) for role in DEV_ROLES):
                            raise InterruptedError("任务阻塞，已保留合入成果，恢复时仅重试未完成项")
                if running:
                    wait(running, timeout=.5, return_when=FIRST_COMPLETED)
                else:
                    team.stop.wait(.5)
        finally:
            if running:
                team.stop.set()
                wait(running)
                with team.mutex:
                    for f, args in running.items():
                        finish(team, *args, f)
    s["phase"] = "qa"
    team.save()
