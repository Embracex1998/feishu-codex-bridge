# Proposal

## Why

项目已能从两张表派单和扫描组件，但选择处理方式仍依赖人工，原有固定电脑和原生 Codex 的约束阻碍跨平台协作。需要保留发布授权、独立工作树与可追溯回执，同时让不同设备和 Agent 安全接手。

## What Changes

- 采用 OpenSpec 跟踪约定，根目录 AGENTS.md 从规范刷新索引，经验由维护者复核。
- 可选 AI 决策与按项目授权的单处文案修正，保留原有明确授权流程。
- 发布时只填主项，可由 AI 在原行补齐项目指定的业务空列，保留人工内容与派单权限。
- 增加两列可选指派、协调端、主动领取的执行端、持久化开工凭据和断线核对。
- 保留原生 Codex，支持本机 ACP v1 标准输入输出、会话接续、权限拒绝与中断。
- 增加 macOS 普通用户的运行控制、登录启动和跨平台持续验证。

## Capabilities

### New Capabilities

- `project-guidance` 维护可再生成的协作说明和验收证据。
- `project-mapping` 纳入已合并的自动扫描映射，明确派单名称、组件范围与执行授权之间的关系。
- `task-policy` 独立判定建议、项目授权和实际变更。
- `row-completion` 经核对后补齐已发布行，避免覆盖和重复派单。
- `device-dispatch` 绑定设备及执行者，防止重放与错派。
- `agent-sessions` 本机管理原生和 ACP 会话。
- `host-runtime` Windows 和 macOS 单机及执行端运行。

### Modified Capabilities

无既有 OpenSpec 规范。原有项目映射、发布校验与 Git 进度继续使用。

## Impact

涉及配置、飞书字段读取、调度、验收工作树、Git 进度、命令行和 CI。新增功能显式启用，旧表无需加列。Python 运行时保留标准库依赖。测试使用隔离的模拟飞书数据。
