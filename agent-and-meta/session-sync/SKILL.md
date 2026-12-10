---
name: session-sync
description: Pack and unpack Claude Code, Codex, and Antigravity (agy) local session histories into three separate, single-file SQLite databases (claude.db, codex.db, agy.db) for cross-machine migration, incremental backup, CWD path remapping (--map-cwd), and FTS5 full-text search. Use whenever the user wants to sync, backup, export, restore, migrate, or search coding agent sessions across machines (note: OpenCode natively stores sessions in ~/.local/share/opencode/opencode.db).
---

# Session Sync（跨机 SQLite 会话同步）

零依赖 Python 3 工具，将 **Claude Code**、**Codex**、**Antigravity (`agy`)** 的本地会话记录分别增量打包为三个独立的单文件 SQLite 数据库（`claude.db`、`codex.db`、`agy.db`），支持跨机迁移还原、`--map-cwd` 工作目录重映射与 FTS5 全文检索。

> OpenCode 原生已将全部会话存入 `~/.local/share/opencode/opencode.db`，跨机同步时直接拷贝该文件即可，无需本工具转换。

## 路径约定

- 核心脚本：`scripts/session_sync.py`（可通过 `session-sync` 命令调用）
- 单元测试：`tests/test_session_sync.py`
- 默认数据库输出目录：`~/tools/session-sync/db/`（可通过环境变量 `SESSION_SYNC_DB_DIR` 或 `--out-dir` / `--in-dir` 覆盖）：
  - `claude.db`
  - `codex.db`
  - `agy.db`

## 标准工作流

### 1. 旧机器：增量打包（只读源目录）

```bash
# 打包全部三个工具到默认目录
python3 scripts/session_sync.py pack all

# 仅打包单个工具
python3 scripts/session_sync.py pack claude
python3 scripts/session_sync.py pack codex
python3 scripts/session_sync.py pack agy

# 指定输出目录或强制全量重建
python3 scripts/session_sync.py pack all --out-dir ~/sync-db --full
```

常用参数：
- `--full`：忽略 `(size, mtime_ns)` 缓存，强制重新读取并校验。
- `--prune`：从 `.db` 中清理源目录已删除的文件（默认不删，方便多机增量汇总）。
- `--no-fts`：跳过 FTS5 全文索引，仅打包原始文件与会话元数据。
- `--no-memory`：跳过 Claude Code 的 `memory/` 文件。

### 2. 查看状态与全文检索

```bash
python3 scripts/session_sync.py status
python3 scripts/session_sync.py search "关键词"
python3 scripts/session_sync.py search "关键词" --tool claude --limit 10
```

### 3. 新机器：预览并迁移还原

```bash
# 1) 先预览，不改动任何磁盘文件
python3 scripts/session_sync.py unpack all --in-dir ~/sync-db --dry-run

# 2) 执行还原并重映射旧工作目录（支持多次传入 --map-cwd）
python3 scripts/session_sync.py unpack all --in-dir ~/sync-db \
  --map-cwd /home/olduser=/home/newuser \
  --backup
```

常用参数：
- `--map-cwd OLD=NEW`：按最长前缀边界重映射路径（可重复多次）。
- `--conflict newer|skip|overwrite`：冲突策略，默认 `newer`（按时间戳保留较新版本）。
- `--backup`：合并目标 Codex `state_*.sqlite` 前，先备份为 `state_N.sqlite.bak.<timestamp>`。
- `--dry-run`：仅输出统计信息，不写入磁盘。

## 关键机制与安全红线

1. **单文件便携性**：每次 `pack` 结束自动执行 `PRAGMA wal_checkpoint(TRUNCATE)` 并切回 `PRAGMA journal_mode=DELETE`，不残留 `-wal`/`-shm` 副作用文件，只需拷贝单个 `*.db` 即可跨机迁移。
2. **严格只读与凭据过滤**：`pack` 全程只读源目录；自动跳过 `.credentials.json`、`auth.json*`、`config.toml*`、`oauth*`、`settings*.json`、临时日志与缓存目录。生成的 `*.db` 严禁提交到 `~/skills` 仓库。
3. **跨机合并语义**：
   - **Claude Code**：按重映射后的目录 slug 还原 `projects/`，重写 JSONL 内的 `cwd` 字段，并与目标 `history.jsonl` 按条目去重合并。
   - **Codex**：重写 rollout JSONL 中 `session_meta` / `turn_context` 的 `cwd`，去重合并 `history.jsonl`，并将 `threads` 表按列交集合并进目标 `state_*.sqlite`（自动更新 `rollout_path` 为新机器绝对路径）。
   - **Antigravity (`agy`)**：支持对活跃 WAL 模式 `.db` 做安全热快照；还原覆盖 `.db` 时会自动清理残留 `-wal`/`-shm`，若 `daemon/` 非空建议先退出 `agy` 再覆盖。
4. **沙箱提示**：在 agent 沙箱中运行 `pack agy` 可能仅能看到当前会话目录；如需打包完整历史 `agy` 会话，请在宿主机终端执行 `session-sync pack agy`。
