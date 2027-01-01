# Project Architecture Guardrails

> 放置于 `<repo_path>/.architect/guardrails.md`，由 `dev-architect-kit` 在架构规划与评审阶段自动发现并加载。

## 1. 核心架构红线（不可破坏）
- 严禁在未获人工明确批准的情况下修改核心数据协议、公开 API 签名或持久化 Schema。
- 严禁在代码、配置或提交记录中硬编码任何 API Key、Token、密码或内网推流地址。
- 所有改动必须保持最小影响面，禁止顺手格式化或重构无关模块。

## 2. 锁定资产与禁改目录
- 需由 `rules.json` 中 `sha256_locks` 保护的关键配置或核心基线文件，任何未经解锁的修改均视为阻断缺陷。
- 生产部署脚本、历史迁移脚本与第三方依赖锁文件非必要不改动。

## 3. 验收与测试基线
- 提交复核前必须通过 `run_verified_check` 对应的构建与单元测试。
- 提交复核前 `check_guardrails` 必须返回 `passed: true`。
- 严禁自动执行 `git push`。
