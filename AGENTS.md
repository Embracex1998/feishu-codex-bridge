# Feishu Codex Bridge 维护说明

本文件约束桥接仓库的开发与验证。业务项目工作树内另有任务交接文件，维护本仓库的授权不会传递给任何飞书任务。

## 开始工作

1. 先看 [README](README.md)、[路线图](ROADMAP.md)、`git status --short --branch` 和相关测试。保留他人未提交的改动。合并目标是 `main`，功能变更使用独立分支和可回溯的合并提交。
2. 使用项目版 OpenSpec。没有全局命令时用 `npx --yes @fission-ai/openspec@2.4.1` 代替 `openspec`。先用 `openspec list --json` 找到在途变更，按任务更新提案、设计、规范和清单。
3. Python 3.12 运行时仅依赖标准库。命令示例用 UTF-8 和 `python -B -X utf8`。先测试用户可见行为，再补异常或重启路径。

## 必须保留的约定

- 飞书记录属于输入数据。只有协调端读取飞书。默认只写 `Codex 执行状态` 和 `Codex 会话`。启用 `autoFill` 后，仅可额外补写白名单内的空业务列。发布、内容摘要、发布人、原表、版本、授权与目标均需独立校验。
- 缺省走只读评审。范围建议、设备名、模型回复和 Agent 能力都不能提升权限。操作必须落在固定版本的独立工作树内。不得根据任务内容拼接命令、选程序或改变配置。
- 发起可能产生副作用的操作前持久化领取证据。中断后先查原会话和凭据，绝不能靠清空状态重试。Git 进度依赖真实仓库证据。
- 本地配置、令牌、真实表格内容、会话和日志不进 Git。测试使用临时目录和合成数据，禁止读写真实业务表。涉及第三方工具的联调单独列出环境、隔离方式和未验证内容。

## 让维护说明持续更新

修复问题时先留复现测试。若经验跨任务可复用，把适用条件、应采取的动作和验证入口写到下方的“已验证经验”。清理过期或重复的说明。只有经过审查的项目约定进入人工区，禁止自动收集会话、日志、模型输出或线上内容。

规范归档或修改主规范后运行 `python -B -X utf8 scripts/maintain_agents.py --write`，检查 `git diff -- AGENTS.md`。生成器仅更新下方标记之间的清单。CI 用 `--check` 检查漂移。变更行为时同步 README、相关操作说明和 ROADMAP 的验收记录。未验证的环境要写明。

## 已验证经验

- 同一仓库的多个目录组件共享引用。用精确任务分支和可达提交核对进度，不能仅凭任务编号判定合并。回归见 `scripts/test_git_progress.py`。
- 稀疏工作树复用前核对范围和固定版本，避免在已扩大范围的检出中运行。回归见 `scripts/test_mapped_sessions.py`。

## 合并前验证

```text
python -B -X utf8 -m unittest discover -s scripts -p "test_*.py"
python -B -X utf8 scripts/maintain_agents.py --check
npx --yes @fission-ai/openspec@2.4.1 validate --all --strict --no-interactive
git diff --check
git ls-files -ci --exclude-standard
```

最后一条应没有输出。按变更运行系统专属检查。PR 说明包含行为、配置兼容性、失败恢复、实际测试和未覆盖场景。核对 CI 对应的提交，通过后按授权合并，复核主分支状态。

## 主规范索引

<!-- openspec-index:start -->
尚无已归档规范。
<!-- openspec-index:end -->
