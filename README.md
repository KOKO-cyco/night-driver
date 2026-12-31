# Night Driver

用 Claude Code 在本机持续执行开发任务。项目经理拆分工作，默认三名研发并行修改独立副本。驱动合并修改、运行验收命令，再交给 QA 和项目经理分别审查。每项独立保存补丁，全部验收通过才生成最终交付补丁。

支持岗位私聊、团队群、缺陷直报、受控命令兜底、持续集成与本地预览。默认共用五个 Flash 调用槽，支持通过 JSON 配置团队规模。

## 快速开始

适用于 Linux，需 Python 3.10+、Git、bubblewrap（`bwrap`）、prlimit以及已配置好模型、支持 MCP、stream-json 和 `--restricted` 的 Claude Code CLI。Python 端只使用标准库。

```bash
git clone https://github.com/KOKO-cyco/night-driver.git ~/night-driver
cd ~/night-driver
python3 -m unittest discover -s tests
./night_driver.py --help
```

在目标 Git 仓库根目录准备一份 Markdown 任务书，写清允许改动的范围、预期行为与验收条件。将示例中的测试命令换成项目实际使用的命令。先预览，再启动。

```bash
~/night-driver/night_driver.py --team --task-file ~/task.md --check 'make test' --dry-run
~/night-driver/night_driver.py --team --task-file ~/task.md --check 'make test' --hours 2 --max-rounds 6
```

另开终端启动[本地看板](http://127.0.0.1:8765)，查看岗位活动、审批请求和运行历史。

```bash
~/night-driver/night_driver.py --web
```

查看[团队模式使用说明](night_team.md)了解恢复、验收和补丁交付流程。运行目录默认位于 `~/.night_driver/runs/`，包含私有源码快照、日志和会话数据，请勿提交到 Git。

## 使用边界

- 团队模式按依赖连续派工，经理巡检，QA 提前测试。发起项目的 Codex 会话担任该项目 CEO。董事长直接向 CEO 发消息、重大技术升级和可选的牛马模式终审会尝试唤醒原会话并消耗额度。
- 正式运行会调用本机配置的模型，可能产生费用。时间和批次上限不能保证费用上限。
- 团队模式默认包含已跟踪文件的本地修改。测试运行在独立副本，通过 bubblewrap 离线执行，工具链需提前准备。只运行可信代码，看板只供可信本机用户访问。
- 旧版单会话模式（`--session`）直接在目标工作区运行，默认跳过 Claude 权限确认。使用前请检查提示词、模型配置及工作区权限。
