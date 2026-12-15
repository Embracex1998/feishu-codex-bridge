# agent-sessions Specification

## Purpose

保留原生 Codex 桌面会话，提供独立的 ACP v1 客户端和本机 Agent 管理。通过能力协商、权限拒绝和受控中断，使同一套派单能接入不同执行程序。

## Requirements

### Requirement: 登记和协商

系统 SHALL 在本机登记、启停、检查 Agent，使用标准输入输出协商协议、身份要求和会话能力。

#### Scenario: 不可用

- **WHEN** 协议不兼容、缺少认证、未启用或无法确认只读隔离
- **THEN** 不派发不满足要求的任务

#### Scenario: 保留原生

- **WHEN** 未配置外部 Agent
- **THEN** 继续使用原有 Codex 工作树和会话

### Requirement: 回合与接续

系统 SHALL 展示可核对的进度，拒绝自动授权请求并支持中断与能力约束下的恢复。

#### Scenario: 执行中

- **WHEN** 收到工具授权或取消指令
- **THEN** 明确拒绝授权，发送中断并记录结果，未知结果不得当作完成

#### Scenario: 接续

- **WHEN** 同一记录重新发布且已保存会话
- **THEN** 支持恢复时加载原会话，不支持时保留交接摘要，等负责人选择是否开新会话
