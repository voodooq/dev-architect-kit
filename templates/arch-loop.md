---
description: 零 API Key 双阶段架构闭环工作流（支持 Antigravity 内部全自动闭环与 Gemini 网页/桌面端一键快传接力）
---

# `/arch-loop` 全局双阶段架构协作闭环

本工作流不绑定具体业务仓库，也不消耗任何外部 `GEMINI_API_KEY`，由本地确定性 MCP `dev-architect-kit` 提供上下文采集、红线预检、Diff 瘦身脱敏与 3 轮硬熔断状态机。

---

## 模式 A：Antigravity 内部全自动闭环（默认）

### 阶段 1 · 架构师模式（规划与风险收敛，严禁直接改业务代码）
1. 调用 `dev-architect-kit:collect_project_brief(repo_path, user_goal)` 获取当前仓库的技术栈、最近提交、2 层目录树与 `.architect/guardrails.md`。
2. 调用 `dev-architect-kit:loop_track_round(repo_path, task_id, stage="plan", notes="...")` 记录规划起点。
3. **仅输出架构设计方案**，必须包含：
   - 变更边界与拟修改文件清单；
   - 潜在回归风险与不可触碰红线；
   - 可验证的验收清单（含拟执行的 `run_verified_check` 预设命令）。
4. 若需求存在重大歧义或需触碰锁定文件，停下来向用户确认；否则进入阶段 2。

### 阶段 2 · 执行者模式（编码、单测与确定性红线预检）
1. 严格按阶段 1 清单完成最小必要改动，禁止顺手重构无关文件。
2. 调用 `dev-architect-kit:loop_track_round(repo_path, task_id, stage="code", notes="...")`。
3. 调用 `dev-architect-kit:run_verified_check(repo_path, preset)` 运行对应技术栈的白名单校验命令（`pytest` / `dotnet_test` / `dotnet_build` / `mvn_test` / `npm_test` / `npm_build` / `git_status`）。
4. 调用 `dev-architect-kit:check_guardrails(repo_path)` 执行 0 秒确定性红线预检（SHA-256 锁定、禁改路径、Schema 关键词、Diff 防泄密扫描）。
   - 若 `passed: false`，必须先在本地修复所有违规项并重跑预检，再进入阶段 3。

### 阶段 3 · 独立复核与 3 轮硬熔断（严禁自动 `git push`）
1. 调用 `dev-architect-kit:collect_clean_diff(repo_path)` 获取瘦身脱敏后的最终 Diff。
2. 切换至**严苛审稿人视角**，逐条对照阶段 1 验收清单、红线约束与测试结果审查 Diff：
   - 无阻断缺陷 → 调用 `loop_track_round(..., stage="review", verdict="pass")`，立即停机向用户汇报改动摘要与验证结果。
   - 存在阻断缺陷 → 调用 `loop_track_round(..., stage="review", verdict="fail", notes="<缺陷列表>")`：
     - 若返回 `circuit_breaker_triggered: true`（已达 3 轮上限），**强制立即停机**，完整列出遗留问题并交由人工决策，严禁继续自动返工。
     - 若未触发熔断，返回阶段 2 仅针对阻断缺陷定向修复。
3. **硬性禁令**：全程严禁自动执行 `git push`、强推或修改仓库外文件。

---

## 模式 B：Gemini 网页/桌面端一键快传接力（大架构拍板）

当遇到复杂产品/架构决策，需要交给外部 Gemini 对话窗口深度评审时：

- **用户说“打包给 Gemini 审”或“打包规划上下文”**：
  - 规划阶段调用 `dev-architect-kit:export_packet_to_clipboard(repo_path, packet_type="plan", user_goal="...")`；
  - 审 Diff 阶段调用 `dev-architect-kit:export_packet_to_clipboard(repo_path, packet_type="review", user_goal="...", test_summary="...")`。
  - 工具会自动脱敏、落盘 `.architect/outbox/latest_packet.md` 并写入 Windows 剪贴板，用户切到 Gemini 窗口直接 `Ctrl+V` 即可。
- **用户说“接单执行”**：
  - 调用 `dev-architect-kit:ingest_plan_from_clipboard(repo_path, title="architect-plan")`；
  - 工具会读取剪贴板中的方案、脱敏并落盘到 `.architect/inbox/current_task.md`（同时归档历史副本），随后严格按该任务单进入阶段 2 执行。

---

## 模式 C：零粘贴 File Bridge 直连（与 Gemini 桌面端共享信箱）

当通过共享信箱 `bridge/<repo_slug>/` 与 Gemini 桌面端零粘贴互通时：

- **用户仅输入 `/arch-loop 签到`（或 `/arch-loop` 不带需求）**：直接调用一次 `dev-architect-kit:collect_project_brief(repo_path, "register-active-project")` 完成当前活跃项目登记（自动更新 `bridge/active_project.json` 与 `bridge/projects.json`）并简短汇报。
- **用户说 `/arch-loop 接单` 或“从信箱接单”**：
  1. 调用 `dev-architect-kit:pull_bridge_task(repo_path)` 读取 `inbox/current_task.md` 与 `status.json`（存在任务单时自动更新状态为 `IN_PROGRESS`）；
  2. 若 `found: false`，直接如实告知信箱暂无待办任务并停下；
  3. 若 `found: true`，严格按任务单进入阶段 2 编码、执行白名单测试（`run_verified_check`）与确定性红线预检（`check_guardrails`）。
- **完成交卷**：
  1. 调用 `dev-architect-kit:push_bridge_report(repo_path, summary, test_summary, task_id)` 生成脱敏验收报告，写入 `outbox/latest_report.md` 并归档到 `outbox/history/<YYYYMMDD-HHMMSS>.md`，状态自动更新为 `READY_FOR_REVIEW`；
  2. 向用户汇报报告路径与红线/测试结果，并提示用户切回 Gemini 桌面端说“审一下”；
  3. **硬性禁令**：严禁自动执行 `git push`。
- **用户说 `/arch-loop 上报问题`（支持 MCP 离线回退）**：
  1. 将结构化问题报告写入 `bridge/<repo_slug>/issues/latest_issue.md`（若需留存历史可同步归档 `bridge/<repo_slug>/issues/history/<YYYYMMDD-HHMMSS>.md`）；
  2. **硬性保护**：严禁覆盖 `outbox/latest_report.md`，严禁修改或破坏已有的 `APPROVED` `status.json`；
  3. **离线回退**：当 `dev-architect-kit` MCP 服务不可用（如重启后未挂载）时，允许直接写入上述本地文件，随后向用户汇报问题摘要与文件路径。
