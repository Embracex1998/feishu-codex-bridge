# project-guidance Specification

## Purpose

让根目录的维护说明随着项目规范演进，同时保留经审查的人工经验。贡献者能用同一条可重复的命令在本地和持续集成环境核对文档是否过期。

## Requirements

### Requirement: 规范索引可复现

系统 SHALL 从受版本控制的主规范生成确定性索引并保留人工维护区。

#### Scenario: 约定变化

- **WHEN** 主规范的目的、需求或场景发生变更
- **THEN** 检查报告索引过期，刷新后再次运行无差异

#### Scenario: 人工内容损坏

- **WHEN** 生成区边界缺少或重复
- **THEN** 刷新失败且原文件不变

### Requirement: 知识有验证依据

系统 SHALL 提供将修复沉淀到回归测试、使用说明和项目约定的操作流程。

#### Scenario: 验收范围

- **WHEN** 仅在模拟飞书环境验证
- **THEN** 进度中清楚标注模拟范围和未验证条件
