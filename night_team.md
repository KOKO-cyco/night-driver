# night_driver 团队模式

在 Git 仓库根目录运行。依赖 Python 3.10+、Git、支持 --restricted 的 Claude Code 和 bubblewrap。用实际项目的验收命令替换下面的示例。

```bash
~/night-driver/night_driver.py --team --task-file ~/task.md --check 'make test' --until 08:30
~/night-driver/night_driver.py --status
~/night-driver/night_driver.py --stop
~/night-driver/night_driver.py --resume-team RUN_ID --hours 3
```

- --dry-run 只预览。--max-rounds 限制累计批次，恢复时可提高。--round-timeout 是单次调用或单个测试的秒数上限。
- 默认复制当前已跟踪文件的工作区内容，包括未提交修改。子模块、未跟踪文件和忽略文件默认不复制。用 --include 相对路径 明确加入需要的文件或目录，注意避开密钥。副本没有 .git。
- 项目经理按具体文件分派任务，最多三名研发并行。每批完整合并后再测试、QA 审查和经理复核。各岗位按需启动，按角色复用会话。只有研发可以编辑文件，越界修改会导致整批退回。
- 可重复指定 --check。命令共用一个临时测试副本，使用 Bash 和 pipefail。文件系统只读，测试目录和临时目录可写。网络与主机文件读取仍可用，仅运行可信项目和命令。恢复时重新传 --check 会替换整组命令。
- 未通过会返工。异常、重复无进展或需要决策时暂停。退出码 0 表示完成，2 表示暂停或参数有误。停止后从最近保存的阶段重跑，未合并的修改不会保留。

运行目录为 ~/.night_driver/runs/RUN_ID/。state.json 保存看板，inbox.md 是老板信箱，boss.md 用于填写老板指示，下一次角色调用会读取。没有自动调用 Codex。查看 final_report.txt、evidence.json 和各阶段的 .out、.err 日志。日志、会话和 Git 对象可能包含项目内容，注意保密及磁盘占用。

全部验收通过才会输出 accepted.patch。回到原仓库审阅并检查补丁，有冲突时先核对工作区变化。若原本就满足需求，补丁可为空。

```bash
patch="$HOME/.night_driver/runs/RUN_ID/accepted.patch"
git apply --stat "$patch"
git apply --check "$patch"
git apply "$patch"
```

## 实时看板

运行 `~/night-driver/night_driver.py --web` 并打开 http://127.0.0.1:8765 。远程开发时转发 TCP 8765 到本机。可选 `--ceo-session <Codex 会话 UUID>`，只关联指定会话。看板不会唤醒模型。每两秒刷新，工作中表示岗位调用仍在执行，长时间没有新输出时应结合日志判断。CEO 公开进度来自关联会话，与当前选择的项目批次独立。

团队任务详情包括研发分工、最近工具调用和汇报。工具调用仅说明发起过操作。QA 执行验收命令时由 Python 驱动代为运行。记录来自新版本 --team，旧单会话任务不显示。

批准、驳回及指令追加到运行目录 decisions.jsonl，后续角色调用会收到这些内容。已启动的调用不会被打断，暂停的运行仍需 --resume-team。只在可信的本机环境运行，能访问该端口的本机用户可查看内容及提交批示，不要公开端口。

## 三级决策

| 负责人 | 范围 | 处理方式 |
| --- | --- | --- |
| 项目经理 | 普通 Bug、编译错误、任务分配 | 直接安排，进度写入项目看板 |
| CEO | 技术路线调整、反复返工、架构重构 | 按需唤醒 Codex，在本机处理 |
| 董事长 | 产品方向、重大需求变更、预算 | 在网页决策中心批准或驳回 |

项目经理按事项选择类别，驱动根据类别指定负责人。连续三批复核未通过时，即使代码每批都变化，也会自动提交 CEO。新申请保存在 state.json 的 requests 中，暂停本次运行。处理后手动恢复，项目经理读取 decisions.jsonl 并重新规划。批准不跳过测试与 QA。旧版 inbox.md 的信件保留，已核对的日常纪要可通过运行目录 pm-notes.ids 中的原信件键归档，每行一条。

```bash
./night_driver.py --status --run-id RUN_ID
./night_driver.py --run-id RUN_ID --ceo-decision KEY --verdict 批准 --note '维持需求范围，按方案二重构'
./night_driver.py --resume-team RUN_ID --hours 2
```

CEO 也可以选择驳回。网页只接受董事长对本人待办的批示。这里按操作入口分工，没有独立账号认证。能访问本机命令行的用户可代为执行 CEO 操作。系统不会自动调用 Codex。
