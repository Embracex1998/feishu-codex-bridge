# macOS 本机运行

使用日常登录的普通用户，准备 Git、Python 3.12 和桥接仓库。以下命令从桥接仓库根目录运行。项目配置、表格字段、发布授权与 Windows 相同。工作树使用 `~/.codex/worktrees`。本机配置需要使用 Mac 上的绝对路径。

## 先检查依赖

```sh
python3.12 -B -X utf8 scripts/bridge_service.py doctor
python3.12 -B -X utf8 scripts/bridge_service.py doctor --role worker
```

第一条检查扫描器，第二条检查执行端。`doctor` 查看工具位置、普通用户身份和本机配置情况，不会登录或连接飞书。工具查找会检查桌面应用资源目录、`PATH` 和常用的 Homebrew、用户程序目录。找不到时先在当前终端验证程序路径。

- 单机需要已登录的 `lark-cli` 与支持项目和工作树关联的原生 Codex。
- 协调端负责飞书。启用 AI 补全或任务建议时还需要 Codex。
- 纯执行端无需安装飞书 CLI。根据本机许可准备 Codex 或已启用的 ACP 程序。多机初始化按[角色部署说明](多机指派与Agent.md)进行。

## 单机初始化

1. 复制 `bridge.example.json` 为 `bridge.local.json`，已有配置请保留。把 `project`、`targets`、组件和文档路径替换成本机业务项目的值。原表按[表格说明](飞书表格配置.md)配置。首次绑定时必须没有已发布的记录。
2. 如需[自动扫描映射](自动扫描映射.md)，在准备会话之前确认组件与派单选项。
3. 在桌面端打开业务项目，准备协调会话。将以下变量替换为实际目录、固定提交、会话 UUID 和验收批次。首次预览不创建工作树。

```sh
repos="$HOME/projects/example-product"
index="替换为根仓库固定提交号"
owner="替换为本机协调会话UUID"
batch="pilot-01"

python3.12 -B -X utf8 scripts/feishu_tasks.py
python3.12 -B -X utf8 scripts/bridge_sessions.py \
  --repos "$repos" --index "$index" --owner "$owner" --accept "$batch"
python3.12 -B -X utf8 scripts/bridge_sessions.py \
  --repos "$repos" --index "$index" --owner "$owner" --accept "$batch" --prepare
python3.12 -B -X utf8 scripts/feishu_dispatch.py configure \
  --repos "$repos" --index "$index" --owner "$owner" --accept "$batch"
python3.12 -B -X utf8 scripts/feishu_dispatch.py check
```

`configure` 只执行一次。它与 `check` 会连接原表，离线测试不需要执行上述步骤。已有实例先看[运行与迁移](运行与迁移.md)。

## 启停和登录启动

```sh
python3.12 -B -X utf8 scripts/bridge_service.py start
python3.12 -B -X utf8 scripts/bridge_service.py status
python3.12 -B -X utf8 scripts/bridge_service.py stop
```

执行端在每条命令后加 `--role worker`。启动后查看进程锁、最近检查时间及错误数。停止命令只发出当前项目匹配的停止请求，已开工的任务会等待处理结束。需要明确取消某个执行端任务时，使用[中断命令](多机指派与Agent.md#断线改派与回执)。

只在需要登录后自动运行时安装登录项。`install` 和 `uninstall` 分别开启和关闭下次登录启动，不改变当前运行中的进程。

```sh
python3.12 -B -X utf8 scripts/bridge_service.py install
python3.12 -B -X utf8 scripts/bridge_service.py status
python3.12 -B -X utf8 scripts/bridge_service.py uninstall
```

登录项在用户的 `~/Library/LaunchAgents`，每个角色使用独立文件。保存 Python 与脚本绝对路径、可执行文件搜索路径及显式指定的 `CODEX_HOME`。同名外部文件或链接会被保留。升级 Python 或移动仓库之前，先用原路径卸载登录项。更换工具路径后重新安装。无需 `sudo`。机制参见 [Apple 用户级启动代理](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)。

## 恢复和验证

状态默认保存在 `~/Library/Application Support/FeishuCodexBridge`。`stateFolder` 可更改末级目录名。扫描器的 `dispatch.log` 和执行端的 `worker-state/executor.log` 分开保存。保留台账、凭据、工作树与设备队列。项目之间使用独立的状态目录和工作树前缀。

进程异常退出时，系统会释放文件锁。扫描间隔异常或时钟回拨后先重新观察稳定期。旧的开工凭据仍有效，结果不明时请回原会话核对，不要通过清空状态重放。设备休眠时协调端会将它标为离线。

```sh
python3.12 -B -X utf8 -m unittest discover -s scripts -p 'test_*.py'
```

GitHub Actions 的 macOS 15 Intel 环境运行上述离线回归，使用 `plutil` 校验临时登录项。覆盖进程锁、启停、崩溃重启、模拟时钟变化、模拟飞书、Git 工作树与设备指派。尚未验证物理 Mac 的真实休眠、图形登录自动启动、原生桌面会话及线上表格联调。
