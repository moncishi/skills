# Agents Profile（全局指令单一真源与跨工具自动沉淀）

本目录作为本机所有兼容 `AGENTS.md` / `CLAUDE.md` 的 AI 编程工具的统一全局指令真源（SSOT），实现“修改一处、全局同步”，并通过各工具的生命周期 Hook / 插件在后台自动沉淀跨项目经验。

> 想快速回看完整设计背景、实测坑点与日常速查命令，直接阅读 [GUIDE.md](GUIDE.md)。

## 目录结构

```text
~/skills/agent-and-meta/agents-profile/   # 注意：~/skills/AGENTS.md 为仓库规范文档，不作个人 profile 软链
├── AGENTS.md           # 汇总后的全局个人 Profile 与行为规范（唯一真源，无 frontmatter）
├── LESSONS.md          # 跨工具通用踩坑经验（L01+）
├── SKILL.md            # agents-profile Skill 入口（策略 A：AGENTS.md 改动前需确认）
├── README.md           # 说明文档、新设备部署指南与映射关系
├── GUIDE.md            # 设计总结、架构取舍与日常速查手册
├── sync.sh             # 跨设备幂等一键部署脚本（全局软链 + 4 工具 Hook/插件）
└── scripts/
    ├── enqueue.py      # 极速 Hook 入队脚本（<50ms 退出，setsid 脱钩，免疫 Ctrl+C）
    ├── worker.py       # 后台提炼脚本（支持 AGY/Claude/Codex/OpenCode，调 agy 氢气模型）
    ├── opencode-plugin.js # OpenCode 全局插件（监听 session.idle / session.deleted）
    └── schema.json     # 提炼输出 JSON Schema
```

## 新设备一键部署

1. **拉取仓库并检查依赖**：
   - 将 `skills` 仓库克隆到 `~/skills`（或任意目录，脚本会自动定位自身所在路径）。
   - 前置依赖：`python3`、`bash`、`agy`（已登录 Antigravity CLI，用于后台提炼；若本机位于大陆网络环境，可同时安装 `gg` 或在环境中配置 `HTTP_PROXY`/`HTTPS_PROXY`）；OpenCode 需 Node.js / Bun 运行时。
2. **执行一键部署脚本**：

```bash
~/skills/agent-and-meta/agents-profile/sync.sh
```

- 仅重建软链：`~/skills/agent-and-meta/agents-profile/sync.sh --links-only`
- 仅部署 Hook/插件：`~/skills/agent-and-meta/agents-profile/sync.sh --hooks-only`
- 脚本幂等，支持重复执行；替换普通文件或修改已有配置前会自动按日期备份（`*.bak-YYYYMMDD`）。

3. **新设备首次授权提示**：
   - **Codex CLI**：出于安全机制，非内置新增 Hook 首次启用时，需打开 Codex CLI 在交互界面运行 `/hooks` 信任一次新写入的 `SessionEnd` Hook。
   - **AGY / Claude Code / OpenCode**：`sync.sh` 部署后即自动生效，无需额外配置。

## 4 工具同步与 Hook 映射表

| 工具 | 全局指令同步方式 | 生命周期触发位置 | 备份与注意事项 |
| :--- | :--- | :--- | :--- |
| **Skills 仓库入口** | `~/skills/AGENTS.md` → 相对软链 `agents-profile/AGENTS.md` | — | — |
| **Antigravity (`agy`)** | `~/.gemini/config/AGENTS.md` → 软链 `AGENTS.md` | `~/.gemini/config/hooks.json` (`Stop`) | 由 `worker.py` 按会话冷却防抖（默认 180s）避免每轮频繁调用 |
| **Claude Code** | `~/.claude/CLAUDE.md` → 软链 `AGENTS.md` | `~/.claude/settings.json` (`hooks.SessionEnd`) | 保持 `0600` 权限；退出、`/clear`、`/resume` 均触发 |
| **Codex CLI** | `~/.codex/AGENTS.md` → 软链 `AGENTS.md` | `~/.codex/hooks.json` (`hooks.SessionEnd`) | 保持 `0600` 权限；新设备首次需在 TUI 用 `/hooks` 信任 |
| **OpenCode** | `~/.config/opencode/AGENTS.md` → 软链 `AGENTS.md` | `~/.config/opencode/plugins/agents-profile.js` | 监听 `session.idle` 与 `session.deleted`，导出消息后异步入队 |

## 后台提炼机制与环境变量

- **防递归机制**：`worker.py` 调用 `agy --print` 时会注入 `AGENTS_PROFILE_WORKER=1` 并把工作目录设为 `/tmp/agents-profile-worker-cwd`；`enqueue.py` 与 `opencode-plugin.js` 检测到该环境变量会立即跳过，避免递归自触发。
- **策略 A 分流**：
  - 高置信跨项目踩坑 → 经过正反两轮脱敏拦截与查重后直接追加到 `LESSONS.md`；
  - 全局规范/环境候选 → 写入 `~/.cache/agents-profile/INBOX.md`（不污染 `~/skills` Git 仓库；重复命中 ≥ 2 次标 `★ 建议晋升`），待你审阅确认后再合入 `AGENTS.md`。
- **常用环境变量**：
  - `AGENTS_PROFILE_MODEL`：覆盖后台提炼使用的 AGY 模型 ID（默认 `gemini-4-hydrogen-low`）。
  - `AGENTS_PROFILE_WORKER=1`：显式跳过本次会话入队/提炼。
- **本机运行缓存与日志路径**（全部在 `~/.cache/agents-profile/`，不入库）：
  - `queue.jsonl`：待处理会话队列
  - `state.json`：各会话上次处理的字节偏移与冷却时间戳
  - `INBOX.md`：等待人工确认合入 `AGENTS.md` 的候选规则
  - `worker.log`：后台提炼日志（超过 512 KB 自动截断保留后半段）
  - `transcripts/`：OpenCode 插件导出的临时会话 JSONL

## 排障、手动验证与回滚

```bash
# 1. 对任意历史会话手动做一次不落盘测试（支持 AGY / Claude / Codex / OpenCode JSONL）
python3 ~/skills/agent-and-meta/agents-profile/scripts/worker.py --dry-run --transcript <会话文件路径.jsonl>

# 2. 查看后台执行日志与待审队列
tail -n 30 ~/.cache/agents-profile/worker.log
cat ~/.cache/agents-profile/INBOX.md
```

- **临时停用后台自动提炼**：在命令环境中设置 `AGENTS_PROFILE_WORKER=1`，或移除对应工具配置里的 `enqueue.py` Hook / 删掉 `~/.config/opencode/plugins/agents-profile.js` 软链（全局 `AGENTS.md` 软链不受影响）。
- **日常维护**：只编辑 `~/skills/agent-and-meta/agents-profile/AGENTS.md`（保持体积远小于 Antigravity 单文件 24 KB 上限、不加 YAML frontmatter），全部 4 个工具即时同步生效。

## 安全约定

- 严禁在 `~/skills/agent-and-meta/agents-profile/` 内写入任何密码、Token、API Key、订阅链接、密钥、设备 ID 或私密邮箱。
