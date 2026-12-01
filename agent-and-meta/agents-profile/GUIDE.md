# Agents Profile 设计总结与日常速查手册

> 备忘文档：记录这套跨工具全局配置与自动沉淀系统的设计背景、架构取舍、实测坑点与日常速查命令，方便日后回看或在新设备快速恢复。

---

## 一、这套方案解决什么问题（与 OpenViking 的分工）

本机同时使用 **Antigravity (`agy`)**、**Claude Code**、**Codex CLI** 与 **OpenCode**。以前全局指令分散在 `~/.claude/CLAUDE.md`、`~/.codex/AGENTS.md`、`~/.config/opencode/AGENTS.md` 等处，容易漂移且经验无法互通。

本方案将全局规则与记忆清晰拆成两层：

| 系统 | 职责定位 | 存放位置 | 特点 |
| :--- | :--- | :--- | :--- |
| **agents-profile** | **跨项目、低体积、可入 Git、4 工具每轮必读**的硬性行为准则、本机环境约定与通用避坑清单 | `~/skills/agent-and-meta/agents-profile/`（仓库根目录 `~/skills/AGENTS.md` 为仓库自身规范文档，互不覆盖） | 唯一真源（SSOT），通过软链同步到 4 个工具 |
| **OpenViking** | **全量会话细节、设备/硬件事实、项目上下文、易变状态**与语义检索 | OpenViking 服务端记忆库 | 负责细节召回，不占用每轮全局规则预算 |

---

## 二、为什么做成「极速入队 + 脱钩后台 + INBOX 审核」

### 1. 四大工具退出 Hook 能力与约束

| 工具 | 触发事件 | 同步限制与注意点 |
| :--- | :--- | :--- |
| **AGY (`agy`)** | `hooks.json` 的 `Stop` | 无 `SessionEnd`，仅支持同步 `command` 类型；每轮结束都会触发，需冷却防抖 |
| **Claude Code** | `settings.json` 的 `SessionEnd` | 退出、`/clear`、`/resume`、`SIGTERM` 均触发；时间预算极短（默认约 1.5s），不可阻塞 |
| **Codex CLI** | `hooks.json` 的 `SessionEnd` | 默认超时极短（1–3s），`Ctrl+C` 时无法在 Hook 内同步完成大模型总结；新设备首次需 `/hooks` 信任 |
| **OpenCode** | 全局插件 `session.idle` / `session.deleted` | 需通过插件 API `client.session.messages` 导出消息后再交给统一入队器 |

如果直接在 Hook 里同步调用大模型总结，几乎必然超时被杀、拖慢退出或被 `Ctrl+C` 中断。

### 2. 核心链路与实测避坑设计

```text
4 工具生命周期 Hook / 插件
   └─► enqueue.py (<50ms 写 ~/.cache/agents-profile/queue.jsonl + setsid 脱钩拉起 worker 后立即返回)
          └─► worker.py (flock 单实例锁 + Stop 冷却防抖 180s + 增量阈值 2000B + 规则预筛)
                 └─► agy --model gemini-4-hydrogen-low (隔离工作目录 /tmp/agents-profile-worker-cwd)
                        ├─► 跨项目高置信踩坑 (lessons) ──► 去重脱敏后直接追加 ~/skills/agent-and-meta/agents-profile/LESSONS.md
                        └─► 全局规范候选 (agents_md_candidates) ──► 写入 ~/.cache/agents-profile/INBOX.md (待确认)
```

实测过程中已经发现并规避了以下关键坑点：
1. **防递归死循环**：`worker.py` 在内部调用 `agy --print` 时会触发 AGY 的 `Stop` Hook。通过注入 `AGENTS_PROFILE_WORKER=1` 并把工作目录设为 `/tmp/agents-profile-worker-cwd`，`enqueue.py` 与 `opencode-plugin.js` 在首行即拦截退出。
2. **`agy -p` 参数顺序陷阱**：`-p` 会把紧随其后的参数当作 prompt，因此 `--model`、`--output-format` 等参数必须放在 `-p` 之前，`prompt` 紧跟在 `-p` 之后。
3. **JSON 尾注解析兼容**：`agy` 在全局 `AGENTS.md` 约束下有时会在 JSON 结尾附加 `置信度：高` 等文字导致整段 `json.loads` 报 `Extra data`。`worker.py` 使用 `json.JSONDecoder().raw_decode` 从首个 `{` 提取有效 JSON 对象，自动忽略尾注。
4. **策略 A 两层分流防膨胀**：
   - `AGENTS.md` 受 AGY 单文件 **24,000 字节** 上限约束且每轮全量注入，因此后台**绝不自动修改 `AGENTS.md`**，所有候选均进入 `~/.cache/agents-profile/INBOX.md`（相同条目重复命中 ≥ 2 次标 `★ 建议晋升`），待人工确认 diff 后再合入。
   - `LESSONS.md` 在通过「跨项目高置信筛选 + 归一化去重 + 正反两轮脱敏正则拦截」后自动追加编号（已在真实会话中自动沉淀出 `L06`）。

---

## 三、日常使用与新设备部署速查表

| 场景 | 命令或操作 |
| :--- | :--- |
| **新设备一键部署** | `git clone https://github.com/moncishi/skills.git ~/skills && ~/skills/agent-and-meta/agents-profile/sync.sh`（需先装好 `python3` 并登录 `agy`；新机首次进 Codex 执行 `/hooks` 信任一次 `SessionEnd`） |
| **只重建软链 / 只重配 Hook** | `~/skills/agent-and-meta/agents-profile/sync.sh --links-only` 或 `--hooks-only` |
| **修改全局规则** | 直接编辑 `~/skills/agent-and-meta/agents-profile/AGENTS.md`（无 frontmatter，保持 < 20 KB），4 个工具立即同步生效 |
| **手动总结当前会话** | 在任意工具对话中直接说：“用 `agents-profile` skill 总结这次的全局经验” |
| **审阅后台待合并规则** | 查看 `~/.cache/agents-profile/INBOX.md`，或在对话中说：“用 `agents-profile` 审阅 INBOX” |
| **查看后台提炼日志** | `tail -n 30 ~/.cache/agents-profile/worker.log` |
| **`--dry-run` 调试某条会话** | `python3 ~/skills/agent-and-meta/agents-profile/scripts/worker.py --dry-run --transcript <会话文件.jsonl>` |
| **切换后台提炼模型** | 设置环境变量 `AGENTS_PROFILE_MODEL=<model-id>`（默认 `gemini-4-hydrogen-low`） |
| **临时禁用自动入队/提炼** | 在命令或会话环境中设置 `AGENTS_PROFILE_WORKER=1` |

---

## 四、参考的开源设计思路

- **BayramAnnakov/claude-reflect**：借鉴「Hook 极速入队 + 人工 `/reflect` 审核再写入全局规则」两阶段解耦模式，避免低质量规则直接污染主提示词。
- **Dicklesworthstone/cass_memory_system**：借鉴跨 Agent 会话汇聚与「重复命中计数晋升」机制，只让反复出现的规范进入核心指令。
- **thedotmack/claude-mem**：借鉴极速非阻塞生命周期采集 + 后台异步压缩思路，但去掉重型数据库，使会话检索继续交由本机 OpenViking 承担。
