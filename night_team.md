# night_driver 团队模式

在 Git 仓库根目录运行。依赖 Python 3.10+、Git、支持 --restricted、stream-json 和 MCP 的 Claude Code、bubblewrap 和 prlimit。用实际项目的验收命令替换下面的示例。

```bash
~/night-driver/night_driver.py --team --task-file ~/task.md --check 'make test' --until 08:30
~/night-driver/night_driver.py --status
~/night-driver/night_driver.py --stop
~/night-driver/night_driver.py --resume-team RUN_ID --hours 3
```

- --dry-run 只预览。--max-rounds 限制累计批次，恢复时可提高。团队默认 2700 秒提醒保存，5400 秒硬超时。可指定 --soft-timeout 和 --hard-timeout。项目截止时间仍优先。
- 默认复制当前已跟踪文件的工作区内容，包括未提交修改。子模块、未跟踪文件和忽略文件默认不复制。用 --include 相对路径 明确加入需要的文件或目录，注意避开密钥。副本没有 .git。
- 项目经理维护最多 32 项的计划，按文件和 depends_on 调度。三个研发槽独立领取工作，经理和 QA 各占一个槽，最多五个并发 Claude 调用。经理默认每 300 秒巡检，可用 --manager-interval 改动。空闲、超时预警和缺陷也会触发巡检，可能增加费用。
- 研发和 QA 可编写脚本，使用 mcp__night__bash 在各自离线 bubblewrap 环境自测。默认仅挂载只读系统工具、部分 Mino 工具链和 Node，工作目录 /workspace，临时目录每次命令独立。使用无窗口模拟器，截图要写进工作目录。提前准备离线依赖。只运行可信项目。
- 每项独立生成 patches/ 下的补丁。仅提交声明的普通文件，驱动在干净副本复跑 self_test 后逐项合入。失败默认重试一次，其余任务继续。阻塞时保留进度，--resume-team 只重新调度未完成项。
- QA 可提前测试已合入模块。缺陷须在新版本复测关闭。最终 --check 命令共用独立副本，使用 Bash 和 pipefail，QA 副本不合入。恢复时明确传 --check 会替换整组命令。
- 退出码 0 表示完成，2 表示暂停或参数有误。

## 派单和自动纠错

- 经理通过 jobs 派单。驱动验证任务和依赖，已有 ID 保留原任务，重试和转派通过 actions 单独处理。看板的派单回读来自写入后重新读取的队列，列出新增和保留的编号。仅有口头承诺时不计新增。
- 单一 JSON 代码块前后可带说明。格式错误或工具调用无凭证时，同一岗位在当前工作区最多追加两次纠正调用，可能额外消耗额度。看板岗位详情显示最近一次校验异常。驱动不会执行回复文本中的模拟工具调用。
- 团队子进程设置 ENABLE_TOOL_SEARCH=false，直接暴露允许的工具。研发提交仍须有沙箱命令记录，且驱动独立复跑自测。
- 每批 QA 在有研发工作但没有新模块可测时可兼任一次只读策划。设计方案和用例写入看板并通知经理，不能替代 QA 实测。有新模块时优先测试。

## 调度与恢复

```bash
~/night-driver/night_driver.py --run-id RUN_ID --role all --message '核对最新接口'
~/night-driver/night_driver.py --run-id RUN_ID --role dev1 --action urgent --message '优先处理阻塞'
~/night-driver/night_driver.py --run-id RUN_ID --role dev1 --action pause
~/night-driver/night_driver.py --run-id RUN_ID --role dev2 --action assign --job TASK_ID
~/night-driver/night_driver.py --run-id RUN_ID --role dev1 --action resume
~/night-driver/night_driver.py --run-id RUN_ID --role dev3 --action retry --job TASK_ID
~/night-driver/night_driver.py --run-id RUN_ID --checkpoints
~/night-driver/night_driver.py --run-id RUN_ID --restore TREE --output /tmp/new-directory
~/night-driver/night_driver.py --run-id RUN_ID --clean-work
```

消息在调用中通过标准输入投递，空闲岗位下次启动接收。已送达依据客户端回显，已读、接受、拒绝、完成依据模型明确 ACK。紧急指令可能等待当前工具结束，强制中断请用暂停。无响应和疑似卡死依据输出间隔估算。

默认每 60 秒保存研发和 QA 工作树，可设置 --snapshot-interval。项目经理保留只读会话和日志。中断后同一基线恢复原工作树，基线变化时仅尝试重放任务文件，冲突可导出历史版本人工核对。机器掉电可能损失最后一次保存后的编辑。快照包括生成物，Git 对象去重，默认剩余空间低于 512 MiB 暂停，可用 --min-free-mb 调整。--checkpoints 显示占用和快照。--clean-work 仅在交付后清理工作副本，保留日志、补丁和历史对象，长期归档请备份整个运行目录。

运行目录为 ~/.night_driver/runs/RUN_ID/。state.json 保存看板，inbox.md 是老板信箱，boss.md 用于填写老板指示，新版活动会话会轮询更新。技术升级和牛马模式终审可唤醒原始 Codex 会话。查看 final_report.txt、evidence.json 和各阶段的 .out、.err 日志。日志、会话和 Git 对象可能包含项目内容，注意保密及磁盘占用。

全部验收通过才会输出 accepted.patch。回到原仓库审阅并检查补丁，有冲突时先核对工作区变化。若原本就满足需求，补丁可为空。

```bash
patch="$HOME/.night_driver/runs/RUN_ID/accepted.patch"
git apply --stat "$patch"
git apply --check "$patch"
git apply "$patch"
```

## 实时看板

运行 `~/night-driver/night_driver.py --web` 并打开 http://127.0.0.1:8765 。远程开发时转发 TCP 8765 到本机。可选 `--ceo-session <Codex 会话 UUID>`，未选择项目时显示该会话。浏览看板不会唤醒模型，确认继续原团队会启动调度。每两秒刷新，工作中表示岗位调用仍在执行，长时间没有新输出时应结合日志判断。选择团队后，CEO 公开进度来自该项目的发起会话，可能包含该会话处理的其他任务。

团队任务详情包括研发分工、最近工具调用和汇报。工具调用仅说明发起过操作。QA 可主动运行测试，固定验收命令由驱动独立运行。记录来自新版本 --team，旧单会话任务不显示。

批准、驳回及指令追加到运行目录 decisions.jsonl，后续角色调用会收到这些内容。已启动的调用不会被打断，暂停后可从看板继续原团队或使用 --resume-team。只在可信的本机环境运行，能访问该端口的本机用户可查看内容及提交批示，不要公开端口。

## 项目发起人

从 Codex 直接执行 `--team` 时，驱动记录 CODEX_THREAD_ID（回退到 CODEX_SESSION_ID）。经 systemd 等不继承当前环境的方式启动时，请在发起会话内展开并传入 `--ceo-session "$CODEX_THREAD_ID"`。一个项目始终沿用原负责人，网页恢复、另一个会话续跑或追加需求都不会转移负责人。未绑定项目可在恢复时显式指定。缺少绑定时仅保留本机待办。

技术决策和牛马模式终审通过 `codex queue --thread UUID --resume` 投递，使用原会话的模型和额度。只发送本机材料位置、待办编号和回复方法。原会话只负责复核，仍使用该会话自身的权限。终审应阅读 review.patch、evidence.json 和经理报告，回复必须写明依据。驱动从 decisions.jsonl 读取回复后继续，仍受原截止时间、批次上限和停止指令约束。队列投递成功不保证已唤醒。入队失败时保留待办并暂停，不新建会话。原会话可以用下方命令手动回复，若驱动已经暂停，回复后还需恢复。

## 牛马模式

在历史团队中选择项目，点「继续原团队」，勾选「牛马模式」并确认。已交付项目可以留空需求，仅复查现有功能。命令行启动或恢复时也可指定 `--niuma`，恢复默认沿用上次设置，指定 `--no-niuma` 关闭。已交付项目通过命令行恢复时还要用 `--follow-up` 指定本次任务。

常规验收通过后项目经理主动找反例，确认无可行动问题后通过原发起会话提交 CEO 终审。CEO 只做评审，退回意见由经理分派，修改后重新验收。双方批准才交付。看板的「运行记录」显示复核依据。CEO 调用消耗 Codex 额度，不计入 Claude 费用。调用失败时保留检查点。同一版本复核退回三次后升级为技术决策。原有停止、时间、批次和权限限制仍有效。

## 三级决策

| 负责人 | 范围 | 处理方式 |
| --- | --- | --- |
| 项目经理 | 普通 Bug、编译错误、任务分配 | 直接安排，进度写入项目看板 |
| CEO | 技术路线调整、反复返工、架构重构 | 按需唤醒 Codex，在本机处理 |
| 董事长 | 产品方向、重大需求变更、预算 | 在网页决策中心批准或驳回 |

项目经理按事项选择类别，驱动根据类别指定负责人。连续三批复核未通过时，即使代码每批都变化，也会自动提交 CEO。新申请保存在 state.json 的 requests 中。董事长待办会暂停本次运行，处理后手动恢复。项目经理读取 decisions.jsonl 并重新规划。批准不跳过测试与 QA。旧版 inbox.md 的信件保留，已核对的日常纪要可通过运行目录 pm-notes.ids 中的原信件键归档，每行一条。

```bash
./night_driver.py --status --run-id RUN_ID
./night_driver.py --run-id RUN_ID --ceo-decision KEY --verdict 批准 --note '维持需求范围，按方案二重构'
./night_driver.py --resume-team RUN_ID --hours 2
```

CEO 也可以选择驳回。网页只接受董事长对本人待办的批示。已绑定的项目校验 CEO 命令所在的 Codex 线程 ID。此校验用于防止串项目，环境变量不提供本机用户之间的身份认证。

### Web 恢复时的 Node.js 环境

看板通过 systemd 恢复团队时显式传递看板的 PATH。若 Node.js 缺失或低于 18，会优先使用 nvm 数字默认别名（例如 22、v22.23.2）对应的最新已安装版本，保留其余工具路径。未找到匹配版本时沿用原 PATH，不自动安装软件。使用其他版本管理器时，请在启动看板前将所需 Node.js 加入 PATH。
