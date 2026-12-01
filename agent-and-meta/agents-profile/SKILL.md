---
name: agents-profile
description: Distill cross-project global lessons, host environment updates, and reusable agent rules into ~/skills/agent-and-meta/agents-profile/, or review pending global rule candidates from ~/.cache/agents-profile/INBOX.md. Use whenever the user asks to summarize or record global lessons/pitfalls from a session, update global AGENTS.md/profile, sync habits across Claude/Codex/OpenCode/AGY, or review the profile INBOX. Do not use for single-repository or single-project documentation (use sort-out or project AGENTS.md instead).
---

# Agents Profile（全局经验与跨工具规范维护）

本 Skill 负责将跨项目、长期有效的全局经验与环境规范沉淀到唯一真源目录 `~/skills/agent-and-meta/agents-profile/`，同步覆盖 Claude Code、Codex、OpenCode 与 Antigravity (`agy`)。

## 准入边界（严格过滤）

### 允许记录
1. **全局环境与工具链变化**：Ubuntu 宿主环境、代理命令（`gg`）、通用 CLI 用法或跨项目工具约束。
2. **跨项目工程踩坑**：可在多个仓库或工具中复用的报错定位套路、参数陷阱与避坑方法。
3. **跨工具行为偏好**：长期有效的回复风格、验证纪律、澄清规则与编码准则。

### 严禁记录（必须过滤）
1. **单项目/单仓库细节**：仅适用于某个仓库、某块开发板、某个特定业务流程的规则（应提示用户写入该项目的 `AGENTS.md` 或 `docs/`）。
2. **一次性或易变状态**：临时节点、临时端口、某次排障进度、短期实验数据（如个人设备/账号状态建议交由 OpenViking 记忆）。
3. **任何凭据与私密信息**：密码、Token、API Key、订阅链接、私有证书、私密 IP 或邮箱——一律拦截，绝不落盘。

---

## 两层分流与策略 A（确认门禁）

由于 `AGENTS.md` 会在每轮对话全量注入，且受 Antigravity 单文件 24,000 字节上限约束，所有合格条目必须按以下规则分流：

| 目标文件 | 适用内容 | 体积与格式约束 | 写入权限（策略 A） |
| :--- | :--- | :--- | :--- |
| `~/skills/agent-and-meta/agents-profile/AGENTS.md` | 高频影响决策的全局环境、核心原则与高频约定 | 软上限 ≤ 12 KB、硬上限 < 20 KB；**无 YAML frontmatter**；优先更新或合并旧条目，保持每条 1–2 句 | **必须先向用户展示精简 diff 并获确认后再写入** |
| `~/skills/agent-and-meta/agents-profile/LESSONS.md` | 跨项目可复用的具体踩坑与避坑做法 | 按 `L01`、`L02`… 递增编号，包含「现象/风险」「做法」；插入在 `---`（`## 新增记录模板` 之前） | 查重与脱敏检查通过后，可直接追加并汇报 |

---

## 两种运行模式

### 模式 1：当前会话手动沉淀
1. **提取与初筛**：从当前任务上下文中提炼候选项，先剔除单项目细节、一次性临时信息及敏感内容。
2. **读取与查重**：读取 `~/skills/agent-and-meta/agents-profile/AGENTS.md` 与 `~/skills/agent-and-meta/agents-profile/LESSONS.md`，判定每条是「更新旧条」「新增到 `AGENTS.md`」「追加到 `LESSONS.md`」还是「拒绝写入」。
3. **脱敏自检**：确认无任何密码、Token、订阅链接、密钥或私密邮箱/IP。
4. **按策略 A 落盘**：
   - `LESSONS.md` 条目：直接按最小增量追加并编号，检查软链无异常。
   - `AGENTS.md` 条目：先向用户展示精确 diff 预览与合并理由，获得确认后再编辑，并核验文件大小 < 20 KB。
5. **结构化汇报**：列出已追加条目、待确认 diff（如有），以及被过滤的单项目/临时条目与建议去处。

### 模式 2：审阅后台候选队列（`INBOX.md`）
当用户要求审阅、清理或合并 `~/.cache/agents-profile/INBOX.md` 时：
1. 先确认 `~/.cache/agents-profile/INBOX.md` 是否存在；不存在或为空时直接告知无需审阅。
2. 读取 `INBOX.md`（优先展示重复命中 ≥ 2 次、标有 `★` 的候选条目）与现有 `AGENTS.md` / `LESSONS.md` 对照去重。
3. 逐条列出建议处理方式供用户确认：
   - **合并进 `AGENTS.md`**（附拟修改 diff）；
   - **降级写入 `LESSONS.md`**（更适合作为排障经验而非每轮常驻规则）；
   - **丢弃**（单项目或过时条目）。
4. 按用户确认结果执行写入后，从 `~/.cache/agents-profile/INBOX.md` 中移除已审阅条目（或清空已处理项），并汇报最终文件大小与软链状态。
