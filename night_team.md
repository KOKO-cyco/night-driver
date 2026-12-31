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

运行目录为 ~/.night_driver/runs/RUN_ID/。state.json 保存看板，inbox.md 是老板信箱，boss.md 用于填写老板指示，下一次角色调用会读取。技术升级和牛马模式终审可唤醒原始 Codex 会话。查看 final_report.txt、evidence.json 和各阶段的 .out、.err 日志。日志、会话和 Git 对象可能包含项目内容，注意保密及磁盘占用。

全部验收通过才会输出 accepted.patch。回到原仓库审阅并检查补丁，有冲突时先核对工作区变化。若原本就满足需求，补丁可为空。

```bash
patch="$HOME/.night_driver/runs/RUN_ID/accepted.patch"
git apply --stat "$patch"
git apply --check "$patch"
git apply "$patch"
```

## 实时看板

运行 `~/night-driver/night_driver.py --web` 并打开 http://127.0.0.1:8765 。远程开发时转发 TCP 8765 到本机。可选 `--ceo-session <Codex 会话 UUID>`，未选择项目时显示该会话。浏览看板不会唤醒模型，确认继续原团队会启动调度。每两秒刷新，工作中表示岗位调用仍在执行，长时间没有新输出时应结合日志判断。选择团队后，CEO 公开进度来自该项目的发起会话，可能包含该会话处理的其他任务。

团队任务详情包括研发分工、最近工具调用和汇报。工具调用仅说明发起过操作。QA 执行验收命令时由 Python 驱动代为运行。记录来自新版本 --team，旧单会话任务不显示。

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
