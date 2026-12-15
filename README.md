# Feishu Codex Bridge

[AGPL-3.0-only](LICENSE) · Windows · Python 3.12

把飞书多维表里正式发布的研发任务和测试问题，交给本机 Codex 独立处理。日常只需填任务、点发布，再从飞书里的会话链接继续讨论。

![飞书派单加速演示。第一行发布后先评审，负责人授权开发后，同一行依次显示本地已提交、已推送和已合并。第二行保持草稿。](docs/feishu-git-progress.gif)

启用 [Git 进度核对](#会话接续后的-git-进度) 后，在原行的 `Codex 执行状态` 就能看到提交、推送和合并进度。[按钮 Cookbook](COOKBOOK.md) 介绍如何配置发布按钮、验证回执，以及判断哪些组件还没合并。

[查看路线图](ROADMAP.md) · 计划支持 AI 判断简单任务、按电脑和 Agent 指派、ACP 接入与 macOS 本机运行。

## 自动扫描映射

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
| 选定开发范围，任务或说明中明确写下 `立即执行` | 按固定提交检出指定组件，开始本轮实施 |
| 选 `提交验收`，补充候选版本、复测说明并明确要求立即执行 | 在独立验收会话核对版本，按条件启动本地联调并汇总 |

扫描器每 60 秒轮询一次，首次看到新版本后还要稳定至少 60 秒。最多并行处理 10 个普通任务，另有一个串行验收会话。每次发布先记本地领取凭据再发送，异常中断时保留原会话供核对。发布人不符、内容变化、版本冲突或已有任务被占用时会等待核对。

## 会话接续后的 Git 进度

在 `bridge.local.json` 配置 `gitProgress.branches`，为每个组件填写可信目标分支，具体结构见 [bridge.example.json](bridge.example.json)。每次扫描都会核对已领取的原记录与实际工作树。即使首轮只做评审，后续在桌面会话提交代码，飞书的 `Codex 执行状态` 也能显示本地提交、推送或合并进度。会话链接、业务状态和验收结论保持独立。

使用 `python -B -X utf8 scripts/feishu_dispatch.py progress` 只读预览。要在状态末尾附上已核实的 GitLab 提交链接，可设置 `gitProgress.links` 为 `true`。旧配置未提供 `gitProgress` 时，保持原行为。详见[判定规则](docs/运行与迁移.md#git-进度核对)。

## 适用环境

- Windows 普通用户，Windows PowerShell 5.1、Git、Python 3.12（含 `pythonw.exe`），Python 代码只使用标准库。
- 已登录的飞书 `lark-cli` 与 Codex 桌面端。使用支持项目、会话和工作树关联接口的本地 `codex.exe app-server`。项目归属由桌面端管理，若侧栏未及时显示，可用飞书回填的会话链接打开。
- 一个业务项目对应两张固定字段结构的表。使用自动扫描映射时，根仓库可包含普通目录和 Git 子模块。未启用映射时沿用客户端和服务端两个子模块，也支持将三份仓库并列存放。所有组件都必须能从根仓库的固定提交核实，所需提交需已在本机。
- 新工作树在 `%USERPROFILE%\.codex\worktrees` 内，分支使用 `codex/` 前缀。只读评审先检出项目说明，开发和验收按需展开组件。资源检出跳过 Git LFS 自动下载，运行前需单独核对所需资源。

## 首次配置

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

桥接程序在本机运行，通过飞书 CLI 读表，只更新 `Codex 执行状态` 和 `Codex 会话`。任务内容、原表链接、有限源码摘录和本地路径会作为上下文提供给 Codex。接入前确认相关内容允许用于模型处理。不要把密钥放入任务、配置示例或问题报告。

附件令牌仅用于本机比对记录变化。交接材料中的附件信息只包含文件名和大小。启用 Git 进度后，分支标签和短提交号会显示到飞书，提交链接默认关闭。发布项目时请从 Git 已跟踪文件生成分发包，避免把本机配置、会话和运行日志打包。可用 `git ls-files -ci --exclude-standard` 检查已被跟踪的忽略文件。

自动评审按轮次使用只读权限。明确授权的实施使用独立任务目录的工作区写权限，执行轮次禁用网络。桌面端后续对话的实际权限由该轮配置决定。桥接不会自动向远端推送业务代码或部署。

## 开发与测试

```powershell
python -B -X utf8 -m unittest discover -s scripts -p 'test_*.py'
```

离线测试使用模拟飞书数据、工作树和会话，并在临时目录创建 Git 仓库核对固定提交与稀疏检出。可选设置 `$env:BRIDGE_TEST_CODEX_LOCAL='1'` 后重跑，使用临时 `CODEX_HOME` 验证本地 Codex 会话持久化和关联，不发起模型轮次。GitHub Actions 在 Windows 运行离线测试与 PowerShell 语法检查。

## 许可证

本项目采用 [GNU Affero General Public License 第 3 版](LICENSE)，仅适用该版本。SPDX 标识为 `AGPL-3.0-only`。

Feishu Codex Bridge is licensed under version 3 only of the GNU Affero General Public License. See [LICENSE](LICENSE) for the full terms.
