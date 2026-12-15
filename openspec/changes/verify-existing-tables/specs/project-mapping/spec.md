# Spec Delta

## ADDED Requirements

### Requirement: 排除非现役副本

系统 SHALL 在默认扫描中排除常见归档和备份目录，避免旧副本改变现役组件的派单名称。

#### Scenario: 当前组件与历史副本并存

- **WHEN** 客户端和服务端各有一个当前组件，归档目录下也保存着同名旧组件
- **THEN** 发现结果保留当前组件和双端开发选项，跳过归档副本
