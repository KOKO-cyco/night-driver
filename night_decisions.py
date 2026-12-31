"""Decision ownership and durable replies shared by the runner and the dashboard."""
import fcntl
import hashlib
import json
import re
import uuid

import night_driver as driver


OWNERS = {
    "技术路线调整": "CEO", "反复返工": "CEO", "架构重构": "CEO",
    "产品方向": "董事长", "重大需求变更": "董事长", "预算": "董事长",
}
POLICY = """
普通 Bug、编译错误、任务分配由项目经理自行决定，记录在 board，不要发信。
decision 通常为 null。确实需要授权才填 {"category":"技术路线调整","question":"问题、备选方案、利弊与建议"}。
类别严格选用：技术路线调整、反复返工、架构重构由 CEO 决定；产品方向、重大需求变更、预算由董事长决定。
跨级事项优先提交董事长。申请时暂停派工，jobs 留空，done 为 false。收到驳回后放弃原案并按批示重新规划。
"""


def request(state, decision):
    if decision is None:
        return
    if not isinstance(decision, dict) or decision.get("category") not in OWNERS:
        raise ValueError("决策类别不正确")
    text = decision.get("question")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("决策内容为空")
    key = uuid.uuid4().hex
    state.setdefault("requests", {})[key] = dict(
        category=decision["category"], question=text.strip(), at=driver.ts(), batch=state["round"])
    state.update(phase="plan", jobs=[], recent=[])
    raise InterruptedError("等待" + OWNERS[decision["category"]] + "决策")


def items(root, state):
    result = {key: dict(value, owner=OWNERS[value["category"]])
              for key, value in state.get("requests", {}).items()}
    # Preserve original keys so replies from older dashboards still match.
    archived = set(driver.read_text(root / "pm-notes.ids").splitlines())
    for q in re.split(r"(?m)^## (?=\d{4}-\d\d-\d\d )", driver.read_text(root / "inbox.md")):
        if q.strip():
            key = hashlib.sha256(q.encode()).hexdigest()
            owner = "CEO" if q.partition("\n")[2].lstrip().startswith("【CEO】") else "董事长"
            result[key] = dict(owner="项目经理" if key in archived else owner,
                               category="历史信件", question=q.strip())
    return result


def replies(root):
    return [json.loads(line) for line in driver.read_text(root / "decisions.jsonl").splitlines()
            if line.strip()]


def pending(root, state):
    answered = {d["key"] for d in replies(root) if d.get("action") in ("批准", "驳回")}
    return {k:v for k,v in items(root, state).items()
            if k not in answered and v["owner"] != "项目经理"}


def respond(root, actor, key, action, note):
    if not isinstance(note, str) or not isinstance(key, str):
        raise ValueError("批示格式无效")
    note = note.strip()
    with (root / "decisions.jsonl").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        state = json.loads((root / driver.STATE_NAME).read_text())
        if state["status"] == "completed":
            raise ValueError("已完成")
        if action == "下达指令" and actor == "董事长" and not key and note:
            question = ""
        elif action in ("批准", "驳回"):
            item = pending(root, state).get(key)
            if not item or actor != item["owner"]:
                raise ValueError("事项不存在、已处理或审批角色不符")
            question = item["question"]
        else:
            raise ValueError("无效操作")
        entry = dict(at=driver.ts(), key=key, actor=actor, question=question, action=action, note=note)
        print(json.dumps(entry, ensure_ascii=False), file=f, flush=True)
