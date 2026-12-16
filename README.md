# Feishu Codex Bridge

[AGPL-3.0-only](LICENSE) · Windows 与 macOS · Python 3.12

在飞书多维表填一个任务标题或问题描述，点发布。桥接默认交给本机 Codex 做只读评审。项目可选用 AI 补全空白业务列，也可指定由哪台电脑上的哪个 Agent 接手。

![飞书派单加速演示。第一行发布后先评审，负责人授权开发后，同一行依次显示本地已提交、已推送和已合并。第二行保持草稿。](docs/feishu-git-progress.gif)

启用 [Git 进度核对](#会话接续后的-git-进度) 后，在原行的 `Codex 执行状态` 就能跟踪 **本地已提交 → 已推送 → 已合并 → 已验收**。前三步自动核对，最后一步由负责人复测后[确认验收](COOKBOOK.md#合并后确认验收)。

| 想做什么 | 从哪里开始 |
| --- | --- |
| 只填主项，自动补齐其余九列 | [AI 补全与任务分配](docs/AI补全与任务分配.md) · [十列示例](examples/auto-fill.json) |
| 为项目设置可读的派单选项 | [自动扫描映射](docs/自动扫描映射.md) |
| 指定设备、管理 ACP Agent、查看交接 | [多机指派与 Agent](docs/多机指派与Agent.md) |
| 在 Mac 上运行或设置登录启动 | [macOS 操作](docs/macOS.md) |
| 核对哪些场景已实测、如何贡献 | [路线图与验收](ROADMAP.md) · [维护说明](AGENTS.md) |

## 只填一项，其余由 AI 补齐

例如在 `阶段/任务` 填写“按月导出工单”。启用 [autoFill](docs/AI补全与任务分配.md) 后，桥接会在原行补齐任务目标、使用场景、用户故事、建议优先级、验收标准、实现建议、边界情况、风险提示和测试建议。已有内容会保留。列名和填写要求由项目定义，发布人、负责人、执行授权、指派和回执不交给模型填写。

已有项目将[示例](examples/auto-fill.json)的 `autoFill` 合入本机配置，按本表实际列名和类型调整。第一条命令仅读表头，核对必需列与补全配置。检查通过后可用第二条命令预览一行，将 `recExample` 换为实际记录 ID。预览调用模型，不写表。首次开启补全会保留已领取发布的原会话和进度。

```text
python -B -X utf8 scripts/feishu_tasks.py --check-fields --json
python -B -X utf8 scripts/feishu_tasks.py --record recExample --fill --json
```

## 自动扫描映射

表里的 `客户端开发` 是一个派单选项，默认对应 `desktop` 组件。名称可以改成业务团队熟悉的词，一个选项也可以对应多个组件。实际检出哪些目录由已确认的映射决定，选中名称本身不授予写权限。

项目有 Web 前端、管理后台、移动端或其他组件时，可扫描项目目录，生成可编辑的飞书派单选项。单仓目录和 Git 子模块可以混用。以下两步可在配置飞书前离线试用。

```powershell
python -B -X utf8 scripts/bridge_mapping.py scan D:\projects\example-product --output bridge.mapping.local.json
python -B -X utf8 scripts/bridge_mapping.py suggest '修复前端页面和登录接口' --draft bridge.mapping.local.json
```

例如扫描到 `web/` 和 `api/` 时，上面的任务会建议 `web + api`，对应“全栈开发”。核对草稿后，用 `confirm` 启用映射。可选 `--ai` 让 Codex 辅助命名或推荐范围。详见[自动扫描映射](docs/自动扫描映射.md)。

## 发布与处理

| 发布内容 | 桥接行为 |
| --- | --- |
| 草稿、暂停、已撤回 | 不领取新一轮。已经开始的任务在原会话处理 |
| 只写标题或问题描述并发布 | 创建独立会话，先只读评审，再等负责人决定 |
| 已配置 `autoFill` 且存在可填空列 | 先核对授权与原行，补齐业务资料，再核对写入历史并派单 |
| 项目单独授权了单处文案修正 | 仅在四项判断与本机文件规则均通过时改字并检查，保留未提交的工作树 |
| 选定开发范围，任务或说明中明确写下 `立即执行` | 按固定提交检出指定组件，开始本轮实施 |
| 选 `提交验收`，补充候选版本、复测说明并明确要求立即执行 | 在独立验收会话核对版本，按条件启动本地联调并汇总 |

扫描器每 60 秒轮询一次，首次看到新版本后还要稳定至少 60 秒。最多并行处理 10 个普通任务，另有一个串行验收会话。每次发布先记本地领取凭据再发送，异常中断时保留原会话供核对。发布人不符、内容变化、版本冲突或已有任务被占用时会等待核对。

## 会话接续后的 Git 进度

在 `bridge.local.json` 配置 `gitProgress.branches`，为每个组件填写可信目标分支，具体结构见 [bridge.example.json](bridge.example.json)。每次扫描都会核对已领取的原记录与实际工作树。即使首轮只做评审，后续在桌面会话提交代码，飞书的 `Codex 执行状态` 也能显示本地提交、推送或合并进度。会话链接、业务状态和验收结论保持独立。

看到“已合并”且复测通过后，负责人只需在原行 `Codex 执行状态` 中输入 `确认验收`。扫描器核对通过后会显示 `已验收 · 客户端 main a1b2c3d4` 等回执。无需加列或重新发布。输入 `撤销验收` 可恢复合并进度。`提交验收` 派发的独立会话负责出报告，最终结论由负责人确认。

使用 `python -B -X utf8 scripts/feishu_dispatch.py progress` 只读预览。要在状态末尾附上已核实的 GitLab 提交链接，可设置 `gitProgress.links` 为 `true`。旧配置未提供 `gitProgress` 时，保持原行为。详见[判定规则](docs/运行与迁移.md#git-进度核对)。

## 适用环境

- Windows 或 macOS 普通用户、Git、Python 3.12。Python 运行时只用标准库。Windows 快捷方式另需 PowerShell 5.1 与 `pythonw.exe`。
- 扫描器使用已登录的飞书 `lark-cli`。Windows 需能找到原生 `lark-cli.exe`，包括 npm 包内的二进制文件，避免命令脚本重新解释生成的单元格内容。单机或原生执行端需要支持项目、会话和工作树关联接口的 Codex 桌面端与 `codex app-server`。项目归属由桌面端管理，可用飞书回填的会话链接在原电脑打开。独立执行端无需飞书账号。
- 一个业务项目对应两张固定字段结构的表。使用自动扫描映射时，根仓库可包含普通目录和 Git 子模块。未启用映射时沿用客户端和服务端两个子模块，也支持将三份仓库并列存放。所有组件都必须能从根仓库的固定提交核实，所需提交需已在本机。
- 新工作树在 `%USERPROFILE%\.codex\worktrees` 内，分支使用 `codex/` 前缀。只读评审先检出项目说明，开发和验收按需展开组件。资源检出跳过 Git LFS 自动下载，运行前需单独核对所需资源。

## 首次配置

以下步骤适用于 Windows 单机。Mac 使用[终端步骤](docs/macOS.md)。多机项目先看[角色和初始化顺序](docs/多机指派与Agent.md)，协调端与执行端各自绑定本机基线。

1. 按[飞书表格配置](docs/飞书表格配置.md)准备两张表和发布工作流。在 Codex 中打开业务项目根目录，保留一个该目录下的协调会话。
2. 在本仓库根目录复制[配置示例](bridge.example.json)。填写本机路径、两张表标识和[仓库目录映射](docs/运行与迁移.md#项目配置)。项目背景、文档、检索规则和浏览链接按需配置。用只读命令检查表格。

```powershell
Copy-Item -LiteralPath .\bridge.example.json -Destination .\bridge.local.json
# 编辑 bridge.local.json 后运行
python -B -X utf8 scripts/feishu_tasks.py
```

3. 如需自定义组件，在准备验收工作树之前执行 `python -B -X utf8 scripts/bridge_mapping.py confirm bridge.mapping.local.json`，核对两张表的派单选项和本机配置，再预览一次。使用原有派单选项可以跳过。
4. 准备验收工作树并绑定扫描器。下列参数请替换为实际值。`project` 是 Codex 已打开的业务项目，`$repos` 是代码基线所在目录，二者可以不同。协调会话链接中最后一段即为 `$owner`。

```powershell
$repos = 'D:\projects\example-product'
$index = '替换为已核对的根仓库提交号'
$owner = '替换为协调会话 UUID'
$batch = 'pilot-01'
$baseline = @('--repos', $repos, '--index', $index, '--owner', $owner, '--accept', $batch)

python -B -X utf8 scripts/bridge_sessions.py @baseline
python -B -X utf8 scripts/bridge_sessions.py @baseline --prepare
python -B -X utf8 scripts/feishu_dispatch.py configure @baseline
python -B -X utf8 scripts/feishu_dispatch.py check
```

首次初始化会校验登录人、基线、项目与验收会话，表中若有已发布记录会拒绝初始化。已安装的实例请保留原配置、台账、领取凭据和工作树，按[运行与迁移说明](docs/运行与迁移.md)接续。

5. 在普通用户 PowerShell 启动并核对状态。需要登录后自动运行时再执行 `Install`。

```powershell
.\scripts\feishu_dispatch.ps1 Start
.\scripts\feishu_dispatch.ps1 Status
.\scripts\feishu_dispatch.ps1 Install
```

## 数据和权限

默认只更新 `Codex 执行状态` 和 `Codex 会话`。显式启用 `autoFill` 后，扫描器还可补写指定的业务空列。补全读写有并发窗口，建议使用专用列。任务内容、有限源码摘录和本地路径可能进入模型上下文。多机模式只把已核对的任务发给获准开工的设备，不转发原表链接、设备密钥或启动命令。接入前确认相关内容允许用于模型处理。不要把密钥放入任务、配置示例或问题报告。

附件令牌仅用于本机比对记录变化。交接材料中的附件信息只包含文件名和大小。启用 Git 进度后，分支标签和短提交号会显示到飞书，提交链接默认关闭。发布项目时请从 Git 已跟踪文件生成分发包，避免把本机配置、会话和运行日志打包。可用 `git ls-files -ci --exclude-standard` 检查已被跟踪的忽略文件。

原生 Codex 自动评审按轮次使用只读权限。明确授权的实施限定在独立任务目录，执行轮次禁用网络。ACP 评审必须另有本机隔离保证。桌面端后续对话的实际权限由该轮配置决定。桥接不会自动向远端推送业务代码或部署。

## 开发与测试

```powershell
python -B -X utf8 -m unittest discover -s scripts -p 'test_*.py'
```

常规测试在临时目录使用模拟飞书、独立协议进程、回环 HTTP 与 HTTPS、真实 Git 仓库。GitHub Actions 在 Windows 与 macOS 运行，另检查 PowerShell 语法和 OpenSpec。可选的[真实客户端联调](docs/多机指派与Agent.md#真实客户端离线联调)使用隔离目录和本机模拟模型，不需要线上表格。

本仓库已初始化项目级 OpenSpec。提交前按 [AGENTS.md](AGENTS.md) 检查活动变更、主规范索引与回归用例。运行 `python -B -X utf8 scripts/maintain_agents.py --write` 仅刷新自动生成的规范清单。

## 许可证

本项目采用 [GNU Affero General Public License 第 3 版](LICENSE)，仅适用该版本。SPDX 标识为 `AGPL-3.0-only`。

Feishu Codex Bridge is licensed under version 3 only of the GNU Affero General Public License. See [LICENSE](LICENSE) for the full terms.
