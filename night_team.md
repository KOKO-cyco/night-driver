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
- 项目经理维护最多 32 项的计划，按文件和 depends_on 调度。默认三个研发槽独立领取工作，经理和 QA 可并行工作。经理默认每 60 秒巡检，可用 --manager-interval 改动。空闲、超时预警和缺陷也会触发巡检，可能增加费用。
- 研发和 QA 可编写脚本，使用 mcp__night__bash 在各自离线 bubblewrap 环境自测。默认仅挂载只读系统工具、部分 Mino 工具链和 Node，工作目录 /workspace，临时目录每次命令独立。使用无窗口模拟器，截图要写进工作目录。提前准备离线依赖。只运行可信项目。
- 每项独立生成 patches/ 下的补丁。仅提交声明的普通文件，驱动在干净副本复跑 self_test 后逐项合入。失败默认重试一次，其余任务继续。阻塞时保留进度，--resume-team 只重新调度未完成项。
- QA 可提前测试已合入模块。缺陷须在新版本复测关闭。最终 --check 命令共用独立副本，使用 Bash 和 pipefail，QA 副本不合入。恢复时明确传 --check 会替换整组命令。
- 退出码 0 表示完成，2 表示暂停或参数有误。

## 派单和自动纠错

- 经理通过 jobs 派单。驱动验证任务和依赖，已有 ID 保留原任务，重试和转派通过 actions 单独处理。看板的派单回读来自写入后重新读取的队列，列出新增和保留的编号。仅有口头承诺时不计新增。
- 单一 JSON 代码块前后可带说明。格式错误或工具调用无凭证时，依次纠正、注入示例并检查工具、重建会话、独立诊断，连续五次失败后尝试换人，持续失败交给经理，可能额外消耗额度。看板岗位详情显示最近一次校验异常。驱动不会执行回复文本中的模拟工具调用。
- 团队子进程设置 ENABLE_TOOL_SEARCH=false，直接暴露允许的工具。研发提交仍须有沙箱命令记录，且驱动独立复跑自测。
- QA 在有研发工作但没有新模块可测时持续策划或准备测试。设计方案和用例写入看板并通知经理，不能替代 QA 实测。有新模块时优先测试。

## 轻量协作

保持一个 Python 调度器、一个本地 HTTP 看板，按岗位启动 Claude Code 和本地 MCP，不依赖数据库或前端构建。默认使用 glm-5.3-flash，模型服务仍需在 Claude Code 配置。可用 --model 指定服务支持的名称。默认三名研发、经理和 QA，共享 5 个模型调用槽位。集成检查使用本地进程。可选 --team-config ~/company.json，设置保存在项目中，恢复时可覆盖。配置示例：

```json
{
  "name": "示例团队",
  "developers": 3,
  "max_concurrent": 5,
  "auto_scale": false,
  "specialists": {"lead": "技术负责人，审查接口", "artist": "美术总监，审查素材"},
  "scheduler_interval": 2,
  "message_interval": 1,
  "idle_interval": 15,
  "stall_interval": 180,
  "progress_interval": 300,
  "reply_timeout": 90,
  "cooldown_minutes": 30,
  "max_context_chars": 8000,
  "preview_command": "",
  "preview_html": ""
}
```

- specialists 是按需审查、策划与建议岗位，每个版本可独立检查一次。研发才会领正式代码任务。auto_scale 开启后，队列积压时可增派临时研发。并发上限由 max_concurrent 指定，结合本机可用内存、CPU 负载、磁盘和服务限流降低同时调用数。扩大前请核对服务限额与机器资源。
- 点击 Flash 成员头像私聊，或使用工作、研发、美术、测试群和公告。发送到 CEO 需明确点击消耗额度的发送按钮，只有绑定的原发起会话可回复。广播不包含 CEO。聊天保存在 chat.jsonl，看板展示最近 150 条，可查看完整历史。旧版运行中的团队须使用新版恢复后才能消费新聊天。
- 在岗人员通过 MCP team_reply 回复，空闲或超时岗位可用独立只读问答调用。问答只按项目记录与历史回复，未执行的承诺不属于完成证据。已送达依据客户端回显或聊天处理器接收，已读依据实质回复。暂停时保留消息。消息超时可能等待安全中断点或可用槽位。
- 每个岗位可用 team_list、team_status、team_tasks、team_send、team_broadcast、team_help、team_reply、team_report、team_issue、team_handover、team_share 和 team_read。交接与新工作建议由经理确认。只允许共享本岗位副本内最大 8 MiB 的普通文件，拒绝符号链接。授权接收人按共享 ID 读取。董事长看板可查看团队记录，私聊不对本机看板管理员保密。
- 项目经理在 knowledge.md 维护约定。岗位启动时检查通信、工作目录和沙箱，记录可见编译工具与图片文件读写。该检查不能证明模型视觉能力或项目专属工具链完整性。没有 MCP 执行凭证时，允许研发或 QA 单独提交 {"action":"run_command","command":"make test","cwd":"."}，由驱动在原副本的同一离线沙箱执行并返回真实结果。禁止从普通文本提取命令执行。
- QA 可检查未合入快照组合，保存设计稿到 designs.jsonl。只有职责内的独立检查可用于验收。工作中断、快照冲突或模型失效时，查看恢复点、diagnosis.jsonl 和岗位详情。临时工作和聊天不会自动进入交付补丁。

## 集成与预览

working/ 指向岗位工作区，合入基线以 state.json 的 tree 为准。每次合入触发独立集成检查，构建期间有新提交时下一次取最新版本。检查通过才切换 preview/，失败保留上一个通过版本。release/ 只在正式交付时更新。看板提供最近构建的耗时、日志、文件变更、图片、预览源码补丁及交付补丁。检查通过只说明指定命令成功。

如项目支持离线截图，可把生成命令填入 preview_command，输出 PNG、JPEG 或 WebP 到项目副本。若能生成自包含 HTML，可将 preview_html 设置为产物相对路径，手动打开无网络、无同源权限的 iframe 预览。不会自动把原生程序转换成浏览器游戏。预览脚本和固定检查均需由用户配置，应只运行可信项目。每个通道保留最近版本，历史源代码树仍可通过恢复点导出。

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

默认每 30 秒保存研发和 QA 工作树，可设置 --snapshot-interval。项目经理保留只读会话和日志。中断后同一基线恢复原工作树，基线变化时仅尝试重放任务文件，冲突可导出历史版本人工核对。机器掉电可能损失最后一次保存后的编辑。快照包括生成物，Git 对象去重，默认剩余空间低于 512 MiB 暂停，可用 --min-free-mb 调整。--checkpoints 显示占用和快照。--clean-work 仅在交付后清理工作副本，保留日志、补丁和历史对象，长期归档请备份整个运行目录。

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

普通返工、工具失败和技术路线调整留在 Flash 团队。核心难题要求两种不同尝试、影响、失败原因、建议与证据。自动技术升级使用精简决策包和冷却期。牛马模式仍需要原会话终审。重大技术决策和牛马模式终审通过 `codex queue --thread UUID --resume` 投递，使用原会话的模型和额度。只发送本机材料位置、待办编号和回复方法。原会话只负责复核，仍使用该会话自身的权限。终审应阅读 review.patch、evidence.json 和经理报告，回复必须写明依据。驱动从 decisions.jsonl 读取回复后继续，仍受原截止时间、批次上限和停止指令约束。队列投递成功不保证已唤醒。入队失败时保留待办并暂停，不新建会话。原会话可以用下方命令手动回复，若驱动已经暂停，回复后还需恢复。

## 牛马模式

在历史团队中选择项目，点「继续原团队」，勾选「牛马模式」并确认。已交付项目可以留空需求，仅复查现有功能。命令行启动或恢复时也可指定 `--niuma`，恢复默认沿用上次设置，指定 `--no-niuma` 关闭。已交付项目通过命令行恢复时还要用 `--follow-up` 指定本次任务。

常规验收通过后项目经理主动找反例，确认无可行动问题后通过原发起会话提交 CEO 终审。CEO 只做评审，退回意见由经理分派，修改后重新验收。双方批准才交付。看板的「运行记录」显示复核依据。CEO 调用消耗 Codex 额度，不计入 Claude 费用。调用失败时保留检查点。同一版本复核退回三次后升级为技术决策。原有停止、时间、批次和权限限制仍有效。

## 三级决策

| 负责人 | 范围 | 处理方式 |
| --- | --- | --- |
| 项目经理 | 普通 Bug、编译错误、任务分配 | 直接安排，进度写入项目看板 |
| CEO | 重大架构重构、不可逆授权、核心技术难题 | 按需唤醒 Codex，在本机处理 |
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
