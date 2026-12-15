# host-runtime Specification

## Purpose

让 Windows 和 macOS 普通用户以统一的配置与授权规则运行桥接主机或执行端。操作系统差异集中处理，出现休眠、退出和重启时保留原有领取证据。

## Requirements

### Requirement: 本机生命周期

系统 SHALL 支持依赖检查、状态查询、启动、停止和可选的用户登录启动。

#### Scenario: 服务管理

- **WHEN** 用户启停或安装登录启动
- **THEN** 只操作本用户与当前项目匹配的服务，保留同名外部文件

#### Scenario: 环境差异

- **WHEN** Windows 或 macOS 寻找工具并管理状态
- **THEN** 按平台查找可执行文件、数据目录和单实例锁

### Requirement: 恢复和持续验证

系统 SHALL 在两种系统执行离线回归，重启与休眠后保留领取语义。

#### Scenario: 单实例

- **WHEN** 第二个进程尝试运行同一角色
- **THEN** 拒绝重复实例，退出后可重新获取锁

#### Scenario: 离线恢复

- **WHEN** 主机休眠或进程在开工后中断
- **THEN** 重新核对原记录和凭据，未确定的回合不再启动
