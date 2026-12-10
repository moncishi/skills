#!/usr/bin/env python3
"""Cross-machine session sync tool for Claude Code, Codex, and Antigravity (agy).

Packs local session histories into three separate, single-file SQLite databases
(claude.db, codex.db, agy.db) with FTS5 full-text search, incremental sync,
WAL-safe SQLite snapshotting, and path-remapped unpack/merge on target machines.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

SCHEMA_VERSION = "1"
TOOLS = ("claude", "codex", "agy")
DEFAULT_DB_DIR = Path(
    os.environ.get("SESSION_SYNC_DB_DIR", str(Path.home() / "tools" / "session-sync" / "db"))
)


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_tool_roots() -> dict[str, Path]:
    home = Path.home()
    return {
        "claude": home / ".claude",
        "codex": home / ".codex",
        "agy": home / ".gemini" / "antigravity-cli",
    }


def remap_path(path: str, cwd_maps: list[tuple[str, str]]) -> str:
    """Remap path using longest-prefix-first boundary matching."""
    if not path or not cwd_maps:
        return path
    # Sort longest old prefix first
    sorted_maps = sorted(cwd_maps, key=lambda pair: len(pair[0].rstrip("/")), reverse=True)
    for old_raw, new_raw in sorted_maps:
        old = old_raw.rstrip("/") or "/"
        new = new_raw.rstrip("/") or "/"
        if path == old:
            return new
        if old == "/":
            return new.rstrip("/") + path
        if path.startswith(old + "/"):
            return new + path[len(old):]
    return path


def encode_claude_slug(path: str) -> str:
    """Encode filesystem path to Claude project directory slug."""
    return re.sub(r"[^a-zA-Z0-9-]", "-", path)


def snapshot_sqlite_bytes(src_path: Path) -> bytes:
    """Safely snapshot a live (possibly WAL-mode) SQLite file into standalone bytes."""
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        try:
            src_conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=5.0)
        except sqlite3.OperationalError:
            src_conn = sqlite3.connect(str(src_path), timeout=5.0)
        dst_conn = sqlite3.connect(str(tmp_path))
        src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA journal_mode=DELETE;")
        dst_conn.commit()
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None
        return tmp_path.read_bytes()
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass


def merge_jsonl_lines(
    existing_bytes: bytes | None,
    incoming_bytes: bytes,
    key_fn: Callable[[dict[str, Any]], Any],
    sort_key_fn: Callable[[dict[str, Any]], Any],
    transform_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> bytes:
    """Merge two JSONL files by key, preserving existing entries and sorting output."""
    merged: dict[Any, dict[str, Any]] = {}

    def _ingest(raw: bytes, apply_transform: bool) -> None:
        for line in raw.decode("utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if apply_transform and transform_fn is not None:
                obj = transform_fn(obj)
            k = key_fn(obj)
            merged[k] = obj

    if existing_bytes:
        _ingest(existing_bytes, apply_transform=False)
    _ingest(incoming_bytes, apply_transform=True)

    items = sorted(merged.values(), key=sort_key_fn)
    out_lines = [json.dumps(item, ensure_ascii=False) for item in items]
    return ("\n".join(out_lines) + ("\n" if out_lines else "")).encode("utf-8")


def _extract_text_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text")
                if isinstance(t, str) and t.strip():
                    parts.append(t)
        return "\n".join(parts)
    return ""


def _make_title(text: str, max_len: int = 120) -> str:
    clean = " ".join(text.strip().split())
    if len(clean) > max_len:
        return clean[: max_len - 3] + "..."
    return clean


# ---------------------------------------------------------------------------
# SQLite archive DB management
# ---------------------------------------------------------------------------


def open_archive_db(db_path: Path, tool: str) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=OFF;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS files (
            rel_path TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            session_id TEXT,
            encoding TEXT NOT NULL,
            content BLOB NOT NULL,
            size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            synced_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            rel_path TEXT NOT NULL,
            cwd TEXT,
            title TEXT,
            created_at TEXT,
            updated_at TEXT,
            message_count INTEGER DEFAULT 0,
            extra_json TEXT
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            role TEXT,
            timestamp TEXT,
            text_content TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, seq);
        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            session_id UNINDEXED,
            role UNINDEXED,
            text_content,
            content='messages',
            content_rowid='id'
        );
        CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid, session_id, role, text_content)
            VALUES (new.id, new.session_id, new.role, new.text_content);
        END;
        CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
            INSERT INTO messages_fts(messages_fts, rowid, session_id, role, text_content)
            VALUES ('delete', old.id, old.session_id, old.role, old.text_content);
        END;
        """
    )
    if tool == "codex":
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS codex_threads (
                id TEXT PRIMARY KEY,
                updated_at INTEGER,
                rollout_rel_path TEXT,
                cwd TEXT,
                row_json TEXT NOT NULL
            );
            """
        )
    conn.commit()
    return conn


def finalize_archive_db(conn: sqlite3.Connection) -> None:
    """Flush changes and switch to DELETE journal mode so DB is a single portable file."""
    conn.commit()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    except sqlite3.DatabaseError:
        pass
    conn.execute("PRAGMA journal_mode=DELETE;")
    conn.commit()
    conn.close()


def set_meta(conn: sqlite3.Connection, tool: str, source_root: Path) -> None:
    pairs = {
        "schema_version": SCHEMA_VERSION,
        "tool": tool,
        "source_home": str(Path.home()),
        "source_root": str(source_root),
        "hostname": socket.gethostname(),
        "last_packed_at": utc_now_iso(),
    }
    for k, v in pairs.items():
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (k, v),
        )


def upsert_session_and_messages(
    conn: sqlite3.Connection,
    session_id: str,
    rel_path: str,
    cwd: str | None,
    title: str | None,
    created_at: str | None,
    updated_at: str | None,
    msgs: list[tuple[int, str, str | None, str]],
    extra: dict[str, Any] | None,
    no_fts: bool,
) -> None:
    conn.execute(
        """
        INSERT INTO sessions(session_id, rel_path, cwd, title, created_at, updated_at, message_count, extra_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(session_id) DO UPDATE SET
            rel_path=excluded.rel_path,
            cwd=COALESCE(excluded.cwd, sessions.cwd),
            title=COALESCE(excluded.title, sessions.title),
            created_at=COALESCE(excluded.created_at, sessions.created_at),
            updated_at=COALESCE(excluded.updated_at, sessions.updated_at),
            message_count=excluded.message_count,
            extra_json=COALESCE(excluded.extra_json, sessions.extra_json)
        """,
        (
            session_id,
            rel_path,
            cwd,
            title,
            created_at,
            updated_at,
            len(msgs),
            json.dumps(extra, ensure_ascii=False) if extra is not None else None,
        ),
    )
    conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
    if not no_fts and msgs:
        conn.executemany(
            "INSERT INTO messages(session_id, seq, role, timestamp, text_content) VALUES (?, ?, ?, ?, ?)",
            [(session_id, seq, role, ts, text) for (seq, role, ts, text) in msgs],
        )


# ---------------------------------------------------------------------------
# File collection & incremental packing
# ---------------------------------------------------------------------------


@dataclass
class CollectedFile:
    rel_path: str
    abs_path: Path
    category: str
    session_id: str | None
    is_sqlite_snapshot: bool = False


@dataclass
class PackStats:
    tool: str
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    pruned: int = 0
    sessions_indexed: int = 0
    total_bytes: int = 0


def _read_file_payload(item: CollectedFile) -> tuple[bytes, int, int]:
    st = item.abs_path.stat()
    if item.is_sqlite_snapshot:
        raw = snapshot_sqlite_bytes(item.abs_path)
        return raw, len(raw), st.st_mtime_ns
    raw = item.abs_path.read_bytes()
    return raw, st.st_size, st.st_mtime_ns


def _pack_collected_files(
    conn: sqlite3.Connection,
    items: list[CollectedFile],
    parse_session_fn: Callable[[CollectedFile, bytes], tuple[str, str | None, str | None, str | None, str | None, list[tuple[int, str, str | None, str]], dict[str, Any] | None] | None],
    full: bool,
    prune: bool,
    no_fts: bool,
    stats: PackStats,
) -> dict[str, bytes]:
    """Incrementally pack collected files into `files` + `sessions`/`messages`.

    Returns a dict of `rel_path -> raw_bytes` for files that were newly read (e.g. snapshots).
    """
    now = utc_now_iso()
    existing_rows = {
        r["rel_path"]: (r["size"], r["mtime_ns"], r["sha256"])
        for r in conn.execute("SELECT rel_path, size, mtime_ns, sha256 FROM files")
    }
    seen_paths: set[str] = set()
    read_cache: dict[str, bytes] = {}

    for item in items:
        seen_paths.add(item.rel_path)
        try:
            st = item.abs_path.stat()
        except OSError:
            continue

        prev = existing_rows.get(item.rel_path)
        if (
            not full
            and not item.is_sqlite_snapshot
            and prev is not None
            and prev[0] == st.st_size
            and prev[1] == st.st_mtime_ns
        ):
            stats.unchanged += 1
            stats.total_bytes += st.st_size
            continue

        try:
            raw, size, mtime_ns = _read_file_payload(item)
        except OSError:
            continue

        read_cache[item.rel_path] = raw
        sha = hashlib.sha256(raw).hexdigest()
        stats.total_bytes += size

        if not full and prev is not None and prev[2] == sha:
            conn.execute(
                "UPDATE files SET size=?, mtime_ns=?, synced_at=? WHERE rel_path=?",
                (size, mtime_ns, now, item.rel_path),
            )
            stats.unchanged += 1
            continue

        compressed = zlib.compress(raw, level=6)
        conn.execute(
            """
            INSERT INTO files(rel_path, category, session_id, encoding, content, size, mtime_ns, sha256, synced_at)
            VALUES (?, ?, ?, 'zlib', ?, ?, ?, ?, ?)
            ON CONFLICT(rel_path) DO UPDATE SET
                category=excluded.category,
                session_id=excluded.session_id,
                encoding=excluded.encoding,
                content=excluded.content,
                size=excluded.size,
                mtime_ns=excluded.mtime_ns,
                sha256=excluded.sha256,
                synced_at=excluded.synced_at
            """,
            (item.rel_path, item.category, item.session_id, compressed, size, mtime_ns, sha, now),
        )
        if prev is None:
            stats.added += 1
        else:
            stats.updated += 1

        parsed = parse_session_fn(item, raw)
        if parsed is not None:
            sid, cwd, title, created_at, updated_at, msgs, extra = parsed
            upsert_session_and_messages(
                conn, sid, item.rel_path, cwd, title, created_at, updated_at, msgs, extra, no_fts
            )
            stats.sessions_indexed += 1

    if prune:
        to_delete = [p for p in existing_rows if p not in seen_paths]
        for p in to_delete:
            row = conn.execute(
                "SELECT category, session_id FROM files WHERE rel_path=?", (p,)
            ).fetchone()
            conn.execute("DELETE FROM files WHERE rel_path=?", (p,))
            if row and row["session_id"] and row["category"] in ("session", "archived_session", "brain", "transcript"):
                sid = row["session_id"]
                conn.execute("DELETE FROM messages WHERE session_id=?", (sid,))
                conn.execute("DELETE FROM sessions WHERE session_id=?", (sid,))
            stats.pruned += 1

    return read_cache


# ---------------------------------------------------------------------------
# Claude Code pack & unpack
# ---------------------------------------------------------------------------


def collect_claude_files(root: Path, no_memory: bool) -> list[CollectedFile]:
    items: list[CollectedFile] = []
    if not root.exists():
        return items

    hist = root / "history.jsonl"
    if hist.is_file():
        items.append(CollectedFile("history.jsonl", hist, "history", None))

    projects_dir = root / "projects"
    if projects_dir.is_dir():
        for p in sorted(projects_dir.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            parts = Path(rel).parts  # ('projects', slug, ...)
            if len(parts) < 3:
                items.append(CollectedFile(rel, p, "metadata", None))
                continue
            sub = parts[2]
            if len(parts) == 3 and p.suffix == ".jsonl":
                items.append(CollectedFile(rel, p, "session", p.stem))
            elif sub == "memory":
                if not no_memory:
                    items.append(CollectedFile(rel, p, "memory", None))
            elif len(parts) >= 4 and parts[3] == "subagents":
                items.append(CollectedFile(rel, p, "subagent", sub))
            else:
                items.append(CollectedFile(rel, p, "metadata", None))

    transcripts_dir = root / "transcripts"
    if transcripts_dir.is_dir():
        for p in sorted(transcripts_dir.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            items.append(CollectedFile(rel, p, "transcript", p.stem if p.suffix == ".jsonl" else None))
    return items


def parse_claude_session(item: CollectedFile, raw: bytes):
    if item.category not in ("session", "transcript"):
        return None
    session_id = item.session_id or item.abs_path.stem
    cwd: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    title: str | None = None
    msgs: list[tuple[int, str, str | None, str]] = []
    seq = 0

    for line in raw.decode("utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        if isinstance(obj.get("sessionId"), str) and obj["sessionId"]:
            session_id = obj["sessionId"]
        if cwd is None and isinstance(obj.get("cwd"), str) and obj["cwd"]:
            cwd = obj["cwd"]

        ts = obj.get("timestamp")
        if isinstance(ts, str) and ts:
            if created_at is None:
                created_at = ts
            updated_at = ts

        rtype = obj.get("type")
        if rtype in ("user", "assistant"):
            msg_obj = obj.get("message")
            content = msg_obj.get("content") if isinstance(msg_obj, dict) else obj.get("content")
            text = _extract_text_blocks(content)
            if text.strip():
                if rtype == "user" and title is None:
                    title = _make_title(text)
                msgs.append((seq, rtype, ts if isinstance(ts, str) else None, text))
                seq += 1

    extra = {"source": "transcripts"} if item.category == "transcript" else None
    return (session_id, cwd, title, created_at, updated_at, msgs, extra)


def _index_claude_history_fallback(conn: sqlite3.Connection, history_bytes: bytes, no_fts: bool) -> int:
    """Index purged sessions from history.jsonl that lack a full transcript in sessions."""
    by_session: dict[str, list[dict[str, Any]]] = {}
    for line in history_bytes.decode("utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        sid = obj.get("sessionId")
        display = obj.get("display")
        if not isinstance(sid, str) or not sid or not isinstance(display, str) or not display.strip():
            continue
        by_session.setdefault(sid, []).append(obj)

    full_sessions = {
        r[0] for r in conn.execute("SELECT session_id FROM sessions WHERE rel_path != 'history.jsonl'")
    }
    indexed = 0
    for sid, entries in by_session.items():
        if sid in full_sessions:
            continue
        entries.sort(key=lambda e: e.get("timestamp") or 0)
        cwd = next((e["project"] for e in entries if isinstance(e.get("project"), str) and e["project"]), None)
        title = _make_title(entries[0]["display"])
        msgs: list[tuple[int, str, str | None, str]] = []
        created_at: str | None = None
        updated_at: str | None = None
        for seq, e in enumerate(entries):
            ts_ms = e.get("timestamp")
            iso_ts: str | None = None
            if isinstance(ts_ms, (int, float)) and ts_ms > 0:
                iso_ts = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if created_at is None:
                    created_at = iso_ts
                updated_at = iso_ts
            msgs.append((seq, "user", iso_ts, e["display"]))

        upsert_session_and_messages(
            conn,
            sid,
            "history.jsonl",
            cwd,
            title,
            created_at,
            updated_at,
            msgs,
            {"source": "history.jsonl"},
            no_fts,
        )
        indexed += 1
    return indexed


def pack_claude(root: Path, db_path: Path, full: bool, prune: bool, no_fts: bool, no_memory: bool) -> PackStats:
    stats = PackStats("claude")
    conn = open_archive_db(db_path, "claude")
    try:
        items = collect_claude_files(root, no_memory=no_memory)
        read_cache = _pack_collected_files(conn, items, parse_claude_session, full, prune, no_fts, stats)

        hist_bytes = read_cache.get("history.jsonl")
        if hist_bytes is None:
            row = conn.execute("SELECT content FROM files WHERE rel_path='history.jsonl'").fetchone()
            if row:
                hist_bytes = zlib.decompress(row["content"])
        if hist_bytes is not None:
            stats.sessions_indexed += _index_claude_history_fallback(conn, hist_bytes, no_fts)

        set_meta(conn, "claude", root)
    finally:
        finalize_archive_db(conn)
    return stats


def _build_claude_slug_mapper(conn: sqlite3.Connection, cwd_maps: list[tuple[str, str]]) -> Callable[[str], str]:
    if not cwd_maps:
        return lambda slug: slug

    # Map known session cwds directly for exact accuracy
    known_slug_map: dict[str, str] = {}
    for row in conn.execute("SELECT DISTINCT cwd FROM sessions WHERE cwd IS NOT NULL"):
        old_cwd = row["cwd"]
        new_cwd = remap_path(old_cwd, cwd_maps)
        if new_cwd != old_cwd:
            known_slug_map[encode_claude_slug(old_cwd)] = encode_claude_slug(new_cwd)

    encoded_prefixes = sorted(
        [(encode_claude_slug(o.rstrip("/") or "/"), encode_claude_slug(n.rstrip("/") or "/")) for o, n in cwd_maps],
        key=lambda p: len(p[0]),
        reverse=True,
    )

    def _map_slug(slug: str) -> str:
        if slug in known_slug_map:
            return known_slug_map[slug]
        for old_s, new_s in encoded_prefixes:
            if slug == old_s:
                return new_s
            if old_s != "-" and slug.startswith(old_s + "-"):
                return new_s + slug[len(old_s):]
        return slug

    return _map_slug


def _rewrite_claude_jsonl_cwds(raw: bytes, cwd_maps: list[tuple[str, str]]) -> bytes:
    if not cwd_maps:
        return raw
    out: list[str] = []
    changed = False
    for line in raw.decode("utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            out.append(line)
            continue
        if isinstance(obj, dict) and isinstance(obj.get("cwd"), str):
            new_cwd = remap_path(obj["cwd"], cwd_maps)
            if new_cwd != obj["cwd"]:
                obj["cwd"] = new_cwd
                changed = True
                out.append(json.dumps(obj, ensure_ascii=False))
                continue
        out.append(line)
    if not changed:
        return raw
    return ("\n".join(out) + ("\n" if out else "")).encode("utf-8")


# ---------------------------------------------------------------------------
# Codex pack & unpack
# ---------------------------------------------------------------------------


def _find_highest_codex_state_db(root: Path) -> tuple[int, Path] | None:
    best: tuple[int, Path] | None = None
    if not root.is_dir():
        return None
    for p in root.iterdir():
        m = re.fullmatch(r"state_(\d+)\.sqlite", p.name)
        if m and p.is_file():
            num = int(m.group(1))
            if best is None or num > best[0]:
                best = (num, p)
    return best


def collect_codex_files(root: Path) -> list[CollectedFile]:
    items: list[CollectedFile] = []
    if not root.exists():
        return items

    hist = root / "history.jsonl"
    if hist.is_file():
        items.append(CollectedFile("history.jsonl", hist, "history", None))

    for folder, cat in (("sessions", "session"), ("archived_sessions", "archived_session")):
        sub = root / folder
        if sub.is_dir():
            for p in sorted(sub.rglob("*.jsonl")):
                if p.is_file():
                    rel = p.relative_to(root).as_posix()
                    items.append(CollectedFile(rel, p, cat, p.stem))

    state_info = _find_highest_codex_state_db(root)
    if state_info is not None:
        _, state_path = state_info
        items.append(CollectedFile(state_path.name, state_path, "sqlite_snapshot", None, is_sqlite_snapshot=True))

    return items


def parse_codex_session(item: CollectedFile, raw: bytes):
    if item.category not in ("session", "archived_session"):
        return None
    session_id = item.session_id or item.abs_path.stem
    cwd: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    title: str | None = None
    msgs: list[tuple[int, str, str | None, str]] = []
    seq = 0

    for line in raw.decode("utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        ts = obj.get("timestamp")
        if isinstance(ts, str) and ts:
            if created_at is None:
                created_at = ts
            updated_at = ts

        rtype = obj.get("type")
        pl = obj.get("payload")
        if not isinstance(pl, dict):
            continue

        if rtype == "session_meta":
            sid = pl.get("id") or pl.get("session_id")
            if isinstance(sid, str) and sid:
                session_id = sid
            if cwd is None and isinstance(pl.get("cwd"), str) and pl["cwd"]:
                cwd = pl["cwd"]
            pts = pl.get("timestamp")
            if isinstance(pts, str) and pts and created_at is None:
                created_at = pts
        elif rtype == "turn_context":
            if cwd is None and isinstance(pl.get("cwd"), str) and pl["cwd"]:
                cwd = pl["cwd"]
        elif rtype == "response_item":
            role = pl.get("role")
            if role in ("user", "assistant"):
                text = _extract_text_blocks(pl.get("content"))
                if text.strip():
                    if role == "user" and title is None:
                        title = _make_title(text)
                    msgs.append((seq, role, ts if isinstance(ts, str) else None, text))
                    seq += 1
        elif rtype == "event_msg":
            ev_type = pl.get("type")
            if ev_type in ("user_message", "agent_message"):
                role = "user" if ev_type == "user_message" else "assistant"
                msg_text = pl.get("message")
                if isinstance(msg_text, str) and msg_text.strip():
                    if role == "user" and title is None:
                        title = _make_title(msg_text)
                    msgs.append((seq, role, ts if isinstance(ts, str) else None, msg_text))
                    seq += 1

    return (session_id, cwd, title, created_at, updated_at, msgs, None)


def _extract_rollout_rel_path(rollout_path: str, source_root: Path) -> str:
    root_prefix = str(source_root).rstrip("/") + "/"
    if rollout_path.startswith(root_prefix):
        return rollout_path[len(root_prefix):]
    m = re.search(r"((?:archived_)?sessions/.*)$", rollout_path)
    if m:
        return m.group(1)
    return rollout_path


def _sync_codex_threads_table(conn: sqlite3.Connection, state_bytes: bytes, source_root: Path) -> None:
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        tmp_path.write_bytes(state_bytes)
        sconn = sqlite3.connect(str(tmp_path))
        sconn.row_factory = sqlite3.Row
        try:
            has_threads = sconn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads'"
            ).fetchone()
            if not has_threads:
                return
            rows = sconn.execute("SELECT * FROM threads").fetchall()
            for r in rows:
                d = dict(r)
                tid = d.get("id")
                if not tid:
                    continue
                rel = _extract_rollout_rel_path(str(d.get("rollout_path") or ""), source_root)
                cwd = d.get("cwd")
                updated_at = d.get("updated_at")
                conn.execute(
                    """
                    INSERT INTO codex_threads(id, updated_at, rollout_rel_path, cwd, row_json)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        updated_at=excluded.updated_at,
                        rollout_rel_path=excluded.rollout_rel_path,
                        cwd=excluded.cwd,
                        row_json=excluded.row_json
                    """,
                    (tid, updated_at, rel, cwd, json.dumps(d, ensure_ascii=False)),
                )
                # Prefer Codex thread title if session row exists
                if d.get("title"):
                    conn.execute(
                        "UPDATE sessions SET title=? WHERE session_id=?",
                        (d["title"], tid),
                    )
        finally:
            sconn.close()
    finally:
        tmp_path.unlink(missing_ok=True)


def pack_codex(root: Path, db_path: Path, full: bool, prune: bool, no_fts: bool) -> PackStats:
    stats = PackStats("codex")
    conn = open_archive_db(db_path, "codex")
    try:
        items = collect_codex_files(root)
        read_cache = _pack_collected_files(conn, items, parse_codex_session, full, prune, no_fts, stats)

        state_info = _find_highest_codex_state_db(root)
        if state_info is not None:
            _, state_path = state_info
            state_bytes = read_cache.get(state_path.name)
            if state_bytes is None:
                row = conn.execute("SELECT content FROM files WHERE rel_path=?", (state_path.name,)).fetchone()
                if row:
                    state_bytes = zlib.decompress(row["content"])
            if state_bytes is not None:
                _sync_codex_threads_table(conn, state_bytes, root)

        set_meta(conn, "codex", root)
    finally:
        finalize_archive_db(conn)
    return stats


def _rewrite_codex_jsonl_cwds(raw: bytes, cwd_maps: list[tuple[str, str]]) -> bytes:
    if not cwd_maps:
        return raw
    out: list[str] = []
    changed = False
    for line in raw.decode("utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            out.append(line)
            continue
        if (
            isinstance(obj, dict)
            and obj.get("type") in ("session_meta", "turn_context")
            and isinstance(obj.get("payload"), dict)
            and isinstance(obj["payload"].get("cwd"), str)
        ):
            old_cwd = obj["payload"]["cwd"]
            new_cwd = remap_path(old_cwd, cwd_maps)
            if new_cwd != old_cwd:
                obj["payload"]["cwd"] = new_cwd
                changed = True
                out.append(json.dumps(obj, ensure_ascii=False))
                continue
        out.append(line)
    if not changed:
        return raw
    return ("\n".join(out) + ("\n" if out else "")).encode("utf-8")


# ---------------------------------------------------------------------------
# Antigravity (agy) pack & unpack
# ---------------------------------------------------------------------------

AGY_EXCLUDE_DIRS = {"bin", "builtin", "daemon", "persistent_terminals", "mcp"}
AGY_EXCLUDE_SUFFIXES = ("-wal", "-shm", "-journal", ".sock", ".lock", ".pid")


def collect_agy_files(root: Path) -> list[CollectedFile]:
    items: list[CollectedFile] = []
    if not root.exists():
        return items

    for folder, cat in (("brain", "brain"), ("conversations", "conversation"), ("annotations", "metadata"), ("implicit", "metadata")):
        sub = root / folder
        if not sub.is_dir():
            continue
        for p in sorted(sub.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            parts = Path(rel).parts
            if any(part in AGY_EXCLUDE_DIRS for part in parts):
                continue
            low = p.name.lower()
            if low.endswith(AGY_EXCLUDE_SUFFIXES) or low.startswith(("oauth", "credentials")):
                continue
            is_sqlite = p.suffix.lower() in (".db", ".sqlite")
            sid = parts[1] if (folder == "brain" and len(parts) >= 2) else (p.stem if folder == "conversations" else None)
            items.append(
                CollectedFile(
                    rel,
                    p,
                    "sqlite_snapshot" if is_sqlite else cat,
                    sid,
                    is_sqlite_snapshot=is_sqlite,
                )
            )

    # Also check top-level .db / .sqlite files under root
    for p in sorted(root.iterdir()):
        if not p.is_file():
            continue
        low = p.name.lower()
        if low.endswith(AGY_EXCLUDE_SUFFIXES) or low.startswith(("oauth", "credentials")):
            continue
        if p.suffix.lower() in (".db", ".sqlite"):
            items.append(CollectedFile(p.name, p, "sqlite_snapshot", None, is_sqlite_snapshot=True))

    return items


def _strip_user_request_wrapper(text: str) -> str:
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.DOTALL)
    return m.group(1).strip() if m else text.strip()


def parse_agy_session(item: CollectedFile, raw: bytes):
    if item.category != "brain":
        return None
    rel_parts = Path(item.rel_path).parts
    # Index from transcript.jsonl (or transcript_full.jsonl if transcript.jsonl doesn't exist on disk)
    if len(rel_parts) < 5 or rel_parts[2] != ".system_generated" or rel_parts[3] != "logs":
        return None
    fname = rel_parts[4]
    if fname == "transcript_full.jsonl":
        sibling = item.abs_path.parent / "transcript.jsonl"
        if sibling.exists():
            return None
    elif fname != "transcript.jsonl":
        return None

    session_id = item.session_id or rel_parts[1]
    created_at: str | None = None
    updated_at: str | None = None
    title: str | None = None
    msgs: list[tuple[int, str, str | None, str]] = []
    seq = 0

    for line in raw.decode("utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        ts = obj.get("created_at")
        if isinstance(ts, str) and ts:
            if created_at is None:
                created_at = ts
            updated_at = ts

        rtype = obj.get("type")
        if rtype == "USER_INPUT":
            content = obj.get("content")
            if isinstance(content, str) and content.strip():
                clean = _strip_user_request_wrapper(content)
                if title is None and clean:
                    title = _make_title(clean)
                msgs.append((seq, "user", ts if isinstance(ts, str) else None, clean))
                seq += 1
        elif rtype == "PLANNER_RESPONSE":
            text = obj.get("response") or obj.get("content") or obj.get("thinking")
            if isinstance(text, str) and text.strip():
                msgs.append((seq, "assistant", ts if isinstance(ts, str) else None, text))
                seq += 1

    return (session_id, None, title, created_at, updated_at, msgs, None)


def pack_agy(root: Path, db_path: Path, full: bool, prune: bool, no_fts: bool) -> PackStats:
    stats = PackStats("agy")
    conn = open_archive_db(db_path, "agy")
    try:
        items = collect_agy_files(root)
        _pack_collected_files(conn, items, parse_agy_session, full, prune, no_fts, stats)
        set_meta(conn, "agy", root)
    finally:
        finalize_archive_db(conn)
    return stats


# ---------------------------------------------------------------------------
# Unpack logic
# ---------------------------------------------------------------------------


@dataclass
class UnpackStats:
    tool: str
    written: int = 0
    merged: int = 0
    skipped: int = 0


def _should_write(dest: Path, src_mtime_ns: int, conflict: str) -> bool:
    if not dest.exists():
        return True
    if conflict == "overwrite":
        return True
    if conflict == "skip":
        return False
    # conflict == "newer"
    try:
        return src_mtime_ns > dest.stat().st_mtime_ns
    except OSError:
        return True


def _write_restored_file(dest: Path, data: bytes, mtime_ns: int, dry_run: bool) -> None:
    if dry_run:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    try:
        os.utime(dest, ns=(mtime_ns, mtime_ns))
    except OSError:
        pass


def unpack_claude(
    db_path: Path,
    target_root: Path,
    cwd_maps: list[tuple[str, str]],
    conflict: str,
    dry_run: bool,
) -> UnpackStats:
    stats = UnpackStats("claude")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        slug_mapper = _build_claude_slug_mapper(conn, cwd_maps)
        rows = conn.execute("SELECT rel_path, category, content, mtime_ns FROM files").fetchall()
        for r in rows:
            rel_path = r["rel_path"]
            cat = r["category"]
            mtime_ns = r["mtime_ns"]
            raw = zlib.decompress(r["content"])

            if rel_path == "history.jsonl":
                dest = target_root / "history.jsonl"
                existing = dest.read_bytes() if dest.exists() else None
                merged_bytes = merge_jsonl_lines(
                    existing,
                    raw,
                    key_fn=lambda d: (d.get("sessionId"), d.get("timestamp"), d.get("display")),
                    sort_key_fn=lambda d: d.get("timestamp") or 0,
                    transform_fn=(
                        lambda d: {**d, "project": remap_path(d["project"], cwd_maps)}
                        if isinstance(d.get("project"), str)
                        else d
                    )
                    if cwd_maps
                    else None,
                )
                _write_restored_file(dest, merged_bytes, mtime_ns, dry_run)
                stats.merged += 1
                continue

            parts = list(Path(rel_path).parts)
            if len(parts) >= 2 and parts[0] == "projects":
                parts[1] = slug_mapper(parts[1])
            dest = target_root.joinpath(*parts)

            if not _should_write(dest, mtime_ns, conflict):
                stats.skipped += 1
                continue

            if cwd_maps and dest.suffix == ".jsonl" and cat in ("session", "subagent"):
                raw = _rewrite_claude_jsonl_cwds(raw, cwd_maps)

            _write_restored_file(dest, raw, mtime_ns, dry_run)
            stats.written += 1
    finally:
        conn.close()
    return stats


def _merge_codex_state_db(
    conn: sqlite3.Connection,
    target_root: Path,
    cwd_maps: list[tuple[str, str]],
    conflict: str,
    dry_run: bool,
    backup: bool,
) -> int:
    thread_rows = conn.execute("SELECT * FROM codex_threads").fetchall()
    if not thread_rows:
        return 0

    state_info = _find_highest_codex_state_db(target_root)
    if state_info is None:
        # Restore snapshot from files table first
        snap = conn.execute(
            "SELECT rel_path, content, mtime_ns FROM files WHERE category='sqlite_snapshot' LIMIT 1"
        ).fetchone()
        if snap is None:
            return 0
        dest_state = target_root / snap["rel_path"]
        _write_restored_file(dest_state, zlib.decompress(snap["content"]), snap["mtime_ns"], dry_run)
        if dry_run:
            return len(thread_rows)
    else:
        _, dest_state = state_info

    if dry_run:
        return len(thread_rows)

    if backup and dest_state.exists():
        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        shutil.copy2(dest_state, dest_state.with_name(f"{dest_state.name}.bak.{ts}"))

    tconn = sqlite3.connect(str(dest_state), timeout=10.0)
    tconn.row_factory = sqlite3.Row
    merged_count = 0
    try:
        cols = [r["name"] for r in tconn.execute("PRAGMA table_info(threads)")]
        if not cols or "id" not in cols:
            return 0
        col_set = set(cols)

        for trow in thread_rows:
            d = json.loads(trow["row_json"])
            tid = d.get("id")
            if not tid:
                continue

            rel_rollout = trow["rollout_rel_path"] or ""
            if rel_rollout:
                d["rollout_path"] = str((target_root / rel_rollout).resolve())
            if cwd_maps and isinstance(d.get("cwd"), str):
                d["cwd"] = remap_path(d["cwd"], cwd_maps)

            filtered = {k: v for k, v in d.items() if k in col_set}
            existing = tconn.execute("SELECT updated_at FROM threads WHERE id=?", (tid,)).fetchone()
            if existing is not None:
                if conflict == "skip":
                    continue
                if conflict == "newer":
                    inc_upd = filtered.get("updated_at") or 0
                    ext_upd = existing["updated_at"] or 0
                    if inc_upd <= ext_upd:
                        continue

            col_names = list(filtered.keys())
            placeholders = ", ".join("?" for _ in col_names)
            updates = ", ".join(f"{c}=excluded.{c}" for c in col_names if c != "id")
            sql = (
                f"INSERT INTO threads({', '.join(col_names)}) VALUES ({placeholders}) "
                f"ON CONFLICT(id) DO UPDATE SET {updates}"
            )
            tconn.execute(sql, [filtered[c] for c in col_names])
            merged_count += 1

        tconn.commit()
    finally:
        tconn.close()
    return merged_count


def unpack_codex(
    db_path: Path,
    target_root: Path,
    cwd_maps: list[tuple[str, str]],
    conflict: str,
    dry_run: bool,
    backup: bool,
) -> UnpackStats:
    stats = UnpackStats("codex")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT rel_path, category, content, mtime_ns FROM files").fetchall()
        for r in rows:
            rel_path = r["rel_path"]
            cat = r["category"]
            mtime_ns = r["mtime_ns"]

            if cat == "sqlite_snapshot":
                # Handled via _merge_codex_state_db
                continue

            raw = zlib.decompress(r["content"])
            if rel_path == "history.jsonl":
                dest = target_root / "history.jsonl"
                existing = dest.read_bytes() if dest.exists() else None
                merged_bytes = merge_jsonl_lines(
                    existing,
                    raw,
                    key_fn=lambda d: (d.get("session_id"), d.get("ts"), d.get("text")),
                    sort_key_fn=lambda d: d.get("ts") or 0,
                )
                _write_restored_file(dest, merged_bytes, mtime_ns, dry_run)
                stats.merged += 1
                continue

            dest = target_root / rel_path
            if not _should_write(dest, mtime_ns, conflict):
                stats.skipped += 1
                continue

            if cwd_maps and dest.suffix == ".jsonl":
                raw = _rewrite_codex_jsonl_cwds(raw, cwd_maps)

            _write_restored_file(dest, raw, mtime_ns, dry_run)
            stats.written += 1

        stats.merged += _merge_codex_state_db(conn, target_root, cwd_maps, conflict, dry_run, backup)
    finally:
        conn.close()
    return stats


def unpack_agy(
    db_path: Path,
    target_root: Path,
    conflict: str,
    dry_run: bool,
) -> UnpackStats:
    stats = UnpackStats("agy")
    daemon_dir = target_root / "daemon"
    if daemon_dir.is_dir() and any(daemon_dir.iterdir()):
        print(
            "[agy] Note: ~/.gemini/antigravity-cli/daemon/ is non-empty; "
            "if agy is currently running, stop it before overwriting SQLite files.",
            file=sys.stderr,
        )

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT rel_path, category, content, mtime_ns FROM files").fetchall()
        for r in rows:
            rel_path = r["rel_path"]
            cat = r["category"]
            mtime_ns = r["mtime_ns"]
            dest = target_root / rel_path

            if not _should_write(dest, mtime_ns, conflict):
                stats.skipped += 1
                continue

            raw = zlib.decompress(r["content"])
            _write_restored_file(dest, raw, mtime_ns, dry_run)
            if not dry_run and cat == "sqlite_snapshot":
                for suffix in ("-wal", "-shm", "-journal"):
                    sidecar = Path(str(dest) + suffix)
                    if sidecar.exists():
                        sidecar.unlink(missing_ok=True)
            stats.written += 1
    finally:
        conn.close()
    return stats


# ---------------------------------------------------------------------------
# Status & Search
# ---------------------------------------------------------------------------


def cmd_status(db_dir: Path) -> int:
    for tool in TOOLS:
        db_path = db_dir / f"{tool}.db"
        if not db_path.exists():
            print(f"{tool:7s} | missing ({db_path})")
            continue
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
            files_cnt = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            sess_cnt = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            msg_cnt = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            size_mb = db_path.stat().st_size / (1024 * 1024)
            print(
                f"{tool:7s} | {size_mb:6.2f} MB | files={files_cnt:5d} | "
                f"sessions={sess_cnt:4d} | msgs={msg_cnt:6d} | "
                f"host={meta.get('hostname', '?')} | packed={meta.get('last_packed_at', '?')}"
            )
        finally:
            conn.close()
    return 0


def cmd_search(query: str, tool_filter: str, db_dir: Path, limit: int) -> int:
    targets = TOOLS if tool_filter == "all" else (tool_filter,)
    found = 0
    for tool in targets:
        db_path = db_dir / f"{tool}.db"
        if not db_path.exists():
            continue
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            sql = (
                "SELECT m.session_id, m.role, m.timestamp, s.cwd, s.title, "
                "snippet(messages_fts, 2, '[', ']', '...', 18) AS snip "
                "FROM messages_fts "
                "JOIN messages m ON m.id = messages_fts.rowid "
                "LEFT JOIN sessions s ON s.session_id = m.session_id "
                "WHERE messages_fts MATCH ? "
                "ORDER BY bm25(messages_fts) LIMIT ?"
            )
            try:
                rows = conn.execute(sql, (query, limit)).fetchall()
            except sqlite3.OperationalError:
                safe_q = '"' + query.replace('"', '""') + '"'
                rows = conn.execute(sql, (safe_q, limit)).fetchall()

            for r in rows:
                found += 1
                print(
                    f"[{tool}] {r['session_id']} | {r['timestamp'] or ''} | "
                    f"cwd={r['cwd'] or '-'} | title={r['title'] or '-'}"
                )
                print(f"  ({r['role']}) {r['snip']}")
        finally:
            conn.close()

    if found == 0:
        print("No matches found.")
    return 0


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _parse_cwd_maps(items: list[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for item in items:
        if "=" not in item:
            raise ValueError(f"Invalid --map-cwd '{item}'; expected OLD=NEW")
        old, new = item.split("=", 1)
        out.append((old, new))
    return out


def main(argv: list[str] | None = None) -> int:
    roots = default_tool_roots()

    parser = argparse.ArgumentParser(
        prog="session-sync",
        description="Pack and unpack Claude Code, Codex, and Antigravity sessions via portable SQLite DBs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # pack
    p_pack = sub.add_parser("pack", help="Pack local sessions into SQLite database(s)")
    p_pack.add_argument("target", nargs="?", default="all", choices=("all", *TOOLS))
    p_pack.add_argument("--out-dir", type=Path, default=DEFAULT_DB_DIR)
    p_pack.add_argument("--db", type=Path, default=None, help="Explicit DB path (only for single tool)")
    p_pack.add_argument("--full", action="store_true", help="Force re-reading all files")
    p_pack.add_argument("--prune", action="store_true", help="Remove files from DB that no longer exist on disk")
    p_pack.add_argument("--no-fts", action="store_true", help="Skip indexing message text into FTS5")
    p_pack.add_argument("--no-memory", action="store_true", help="Skip Claude memory files")
    p_pack.add_argument("--claude-dir", type=Path, default=roots["claude"])
    p_pack.add_argument("--codex-dir", type=Path, default=roots["codex"])
    p_pack.add_argument("--agy-dir", type=Path, default=roots["agy"])

    # unpack
    p_unpack = sub.add_parser("unpack", help="Unpack SQLite database(s) to local tool directories")
    p_unpack.add_argument("target", nargs="?", default="all", choices=("all", *TOOLS))
    p_unpack.add_argument("--in-dir", type=Path, default=DEFAULT_DB_DIR)
    p_unpack.add_argument("--db", type=Path, default=None, help="Explicit DB path (only for single tool)")
    p_unpack.add_argument("--map-cwd", action="append", default=[], help="Remap CWD path, format OLD=NEW")
    p_unpack.add_argument("--conflict", default="newer", choices=("newer", "skip", "overwrite"))
    p_unpack.add_argument("--dry-run", action="store_true")
    p_unpack.add_argument("--backup", action="store_true", help="Backup target Codex state_*.sqlite before merging")
    p_unpack.add_argument("--claude-dir", type=Path, default=roots["claude"])
    p_unpack.add_argument("--codex-dir", type=Path, default=roots["codex"])
    p_unpack.add_argument("--agy-dir", type=Path, default=roots["agy"])

    # status
    p_status = sub.add_parser("status", help="Show summary of packed SQLite databases")
    p_status.add_argument("--dir", type=Path, default=DEFAULT_DB_DIR)

    # search
    p_search = sub.add_parser("search", help="Full-text search across packed sessions")
    p_search.add_argument("query")
    p_search.add_argument("--tool", default="all", choices=("all", *TOOLS))
    p_search.add_argument("--dir", type=Path, default=DEFAULT_DB_DIR)
    p_search.add_argument("--limit", type=int, default=20)

    args = parser.parse_args(argv)

    if args.command == "status":
        return cmd_status(args.dir)

    if args.command == "search":
        return cmd_search(args.query, args.tool, args.dir, args.limit)

    if args.command == "pack":
        if args.db is not None and args.target == "all":
            parser.error("--db can only be used with a single tool (claude, codex, or agy)")
        targets = TOOLS if args.target == "all" else (args.target,)
        for tool in targets:
            db_path = args.db if args.db is not None else args.out_dir / f"{tool}.db"
            if tool == "claude":
                st = pack_claude(args.claude_dir, db_path, args.full, args.prune, args.no_fts, args.no_memory)
            elif tool == "codex":
                st = pack_codex(args.codex_dir, db_path, args.full, args.prune, args.no_fts)
            else:
                st = pack_agy(args.agy_dir, db_path, args.full, args.prune, args.no_fts)
            print(
                f"[{st.tool}] packed -> {db_path} | added={st.added} updated={st.updated} "
                f"unchanged={st.unchanged} pruned={st.pruned} sessions={st.sessions_indexed}"
            )
        return 0

    if args.command == "unpack":
        if args.db is not None and args.target == "all":
            parser.error("--db can only be used with a single tool (claude, codex, or agy)")
        cwd_maps = _parse_cwd_maps(args.map_cwd)
        targets = TOOLS if args.target == "all" else (args.target,)
        for tool in targets:
            db_path = args.db if args.db is not None else args.in_dir / f"{tool}.db"
            if not db_path.exists():
                print(f"[{tool}] skipped (missing {db_path})")
                continue
            if tool == "claude":
                st = unpack_claude(db_path, args.claude_dir, cwd_maps, args.conflict, args.dry_run)
            elif tool == "codex":
                st = unpack_codex(db_path, args.codex_dir, cwd_maps, args.conflict, args.dry_run, args.backup)
            else:
                st = unpack_agy(db_path, args.agy_dir, args.conflict, args.dry_run)
            prefix = "[dry-run] " if args.dry_run else ""
            print(f"{prefix}[{st.tool}] unpacked <- {db_path} | written={st.written} merged={st.merged} skipped={st.skipped}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
