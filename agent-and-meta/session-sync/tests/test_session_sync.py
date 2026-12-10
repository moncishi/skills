#!/usr/bin/env python3
"""Unit tests for session_sync.py."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import session_sync as ss


class TestSessionSync(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _assert_single_file_db(self, db_path: Path) -> None:
        self.assertTrue(db_path.exists())
        self.assertFalse(Path(str(db_path) + "-wal").exists())
        self.assertFalse(Path(str(db_path) + "-shm").exists())
        con = sqlite3.connect(str(db_path))
        try:
            res = con.execute("PRAGMA integrity_check").fetchone()[0]
            self.assertEqual(res, "ok")
        finally:
            con.close()

    def test_claude_pack_incremental_and_unpack_map_cwd(self) -> None:
        src = self.root / "src_claude"
        db_dir = self.root / "dbs"
        slug = "-home-olduser-proj-v1"
        proj_dir = src / "projects" / slug
        (proj_dir / "sess-1" / "subagents").mkdir(parents=True)
        (proj_dir / "memory").mkdir(parents=True)

        sess_file = proj_dir / "sess-1.jsonl"
        sess_lines = [
            {"type": "user", "sessionId": "sess-1", "cwd": "/home/olduser/proj.v1", "timestamp": "2026-10-01T00:00:00Z", "message": {"content": "hello claude world"}},
            {"type": "assistant", "sessionId": "sess-1", "cwd": "/home/olduser/proj.v1", "timestamp": "2026-10-01T00:00:05Z", "message": {"content": [{"type": "text", "text": "hi there"}]}},
        ]
        sess_file.write_text("\n".join(json.dumps(x) for x in sess_lines) + "\n")
        (proj_dir / "sess-1" / "subagents" / "agent-1.jsonl").write_text(
            json.dumps({"cwd": "/home/olduser/proj.v1", "msg": "sub"}) + "\n"
        )
        (proj_dir / "memory" / "MEMORY.md").write_text("# Memory\nKeep me\n")
        (src / "history.jsonl").write_text(
            json.dumps({"display": "old cmd", "timestamp": 100, "project": "/home/olduser/proj.v1", "sessionId": "sess-1"}) + "\n"
        )
        # Sensitive file that must NOT be packed
        (src / ".credentials.json").write_text('{"secret":"nope"}')

        st1 = ss.pack_claude(src, db_dir / "claude.db", full=False, prune=False, no_fts=False, no_memory=False)
        self.assertEqual(st1.added, 4)
        self.assertEqual(st1.sessions_indexed, 1)
        self._assert_single_file_db(db_dir / "claude.db")

        # Incremental pack should pack 0 new/updated files
        st2 = ss.pack_claude(src, db_dir / "claude.db", full=False, prune=False, no_fts=False, no_memory=False)
        self.assertEqual(st2.added, 0)
        self.assertEqual(st2.updated, 0)
        self.assertEqual(st2.unchanged, 4)

        # Dry run unpack leaves destination untouched
        dst = self.root / "dst_claude"
        dry_st = ss.unpack_claude(
            db_dir / "claude.db", dst, [("/home/olduser", "/home/newuser")], conflict="newer", dry_run=True
        )
        self.assertEqual(dry_st.written, 3)
        self.assertEqual(dry_st.merged, 1)
        self.assertFalse(dst.exists())

        # Pre-populate target history.jsonl to test merge
        dst.mkdir(parents=True)
        (dst / "history.jsonl").write_text(
            json.dumps({"display": "existing target cmd", "timestamp": 200, "project": "/home/newuser/other", "sessionId": "sess-existing"}) + "\n"
        )

        st_un = ss.unpack_claude(
            db_dir / "claude.db", dst, [("/home/olduser", "/home/newuser")], conflict="newer", dry_run=False
        )
        self.assertEqual(st_un.written, 3)
        self.assertEqual(st_un.merged, 1)

        new_slug = "-home-newuser-proj-v1"
        restored_sess = dst / "projects" / new_slug / "sess-1.jsonl"
        self.assertTrue(restored_sess.exists())
        first_rec = json.loads(restored_sess.read_text().splitlines()[0])
        self.assertEqual(first_rec["cwd"], "/home/newuser/proj.v1")
        self.assertTrue((dst / "projects" / new_slug / "memory" / "MEMORY.md").exists())
        self.assertTrue((dst / "projects" / new_slug / "sess-1" / "subagents" / "agent-1.jsonl").exists())
        self.assertFalse((dst / ".credentials.json").exists())

        hist_lines = [json.loads(l) for l in (dst / "history.jsonl").read_text().splitlines()]
        self.assertEqual(len(hist_lines), 2)
        self.assertEqual(hist_lines[0]["project"], "/home/newuser/proj.v1")
        self.assertEqual(hist_lines[1]["display"], "existing target cmd")

    def test_codex_pack_and_unpack_merge_state(self) -> None:
        src = self.root / "src_codex"
        db_dir = self.root / "dbs"
        roll_rel = "sessions/2026/11/10/rollout-1.jsonl"
        roll_path = src / roll_rel
        roll_path.parent.mkdir(parents=True)

        roll_lines = [
            {"timestamp": "2026-11-10T10:00:00Z", "type": "session_meta", "payload": {"id": "t-1", "cwd": "/old/work/app"}},
            {"timestamp": "2026-11-10T10:00:01Z", "type": "turn_context", "payload": {"cwd": "/old/work/app"}},
            {"timestamp": "2026-11-10T10:00:02Z", "type": "response_item", "payload": {"role": "user", "content": [{"type": "input_text", "text": "fix router bug"}]}},
        ]
        roll_path.write_text("\n".join(json.dumps(x) for x in roll_lines) + "\n")
        (src / "history.jsonl").write_text(json.dumps({"session_id": "t-1", "ts": 100, "text": "fix router bug"}) + "\n")

        # Create source state_5.sqlite in WAL mode
        sconn = sqlite3.connect(str(src / "state_5.sqlite"))
        sconn.execute("PRAGMA journal_mode=WAL;")
        sconn.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, updated_at INTEGER NOT NULL, cwd TEXT NOT NULL, title TEXT NOT NULL, extra_src_col TEXT)"
        )
        sconn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?)",
            ("t-1", str(roll_path), 500, "/old/work/app", "Router Bug", "ignored_on_subset"),
        )
        sconn.commit()
        sconn.close()

        st = ss.pack_codex(src, db_dir / "codex.db", full=False, prune=False, no_fts=False)
        self.assertGreaterEqual(st.added, 3)
        self.assertEqual(st.sessions_indexed, 1)
        self._assert_single_file_db(db_dir / "codex.db")

        # Target machine already has state_5.sqlite with a subset of columns and an existing thread
        dst = self.root / "dst_codex"
        dst.mkdir(parents=True)
        (dst / "history.jsonl").write_text(json.dumps({"session_id": "t-existing", "ts": 200, "text": "target cmd"}) + "\n")
        tconn = sqlite3.connect(str(dst / "state_5.sqlite"))
        tconn.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, updated_at INTEGER NOT NULL, cwd TEXT NOT NULL, title TEXT NOT NULL)"
        )
        tconn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?)",
            ("t-existing", str(dst / "sessions/2026/12/01/r.jsonl"), 600, "/new/work/other", "Existing Thread"),
        )
        tconn.commit()
        tconn.close()

        st_un = ss.unpack_codex(
            db_dir / "codex.db", dst, [("/old/work", "/new/work")], conflict="newer", dry_run=False, backup=True
        )
        self.assertEqual(st_un.written, 1)
        self.assertTrue(any(p.name.startswith("state_5.sqlite.bak.") for p in dst.iterdir()))

        # Check rewritten CWD in rollout jsonl
        restored_roll = dst / roll_rel
        self.assertTrue(restored_roll.exists())
        r0 = json.loads(restored_roll.read_text().splitlines()[0])
        r1 = json.loads(restored_roll.read_text().splitlines()[1])
        self.assertEqual(r0["payload"]["cwd"], "/new/work/app")
        self.assertEqual(r1["payload"]["cwd"], "/new/work/app")

        # Check merged threads table
        tconn = sqlite3.connect(str(dst / "state_5.sqlite"))
        tconn.row_factory = sqlite3.Row
        rows = {r["id"]: dict(r) for r in tconn.execute("SELECT * FROM threads")}
        tconn.close()
        self.assertIn("t-existing", rows)
        self.assertIn("t-1", rows)
        self.assertEqual(rows["t-1"]["cwd"], "/new/work/app")
        self.assertEqual(rows["t-1"]["rollout_path"], str(restored_roll.resolve()))

    def test_agy_pack_unpack_with_live_wal_sqlite(self) -> None:
        src = self.root / "src_agy"
        db_dir = self.root / "dbs"
        logs_dir = src / "brain" / "conv-abc" / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        (logs_dir / "transcript.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"type": "USER_INPUT", "created_at": "2026-12-10T01:00:00Z", "content": "<USER_REQUEST>\ncheck switch config\n</USER_REQUEST>"}),
                    json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-12-10T01:00:05Z", "content": "Checked switch config."}),
                ]
            )
            + "\n"
        )

        # Keep a WAL-mode SQLite DB open while packing to verify live snapshot
        live_db = src / "conversations.db"
        live_conn = sqlite3.connect(str(live_db))
        live_conn.execute("PRAGMA journal_mode=WAL;")
        live_conn.execute("CREATE TABLE convs (id TEXT PRIMARY KEY, title TEXT)")
        live_conn.execute("INSERT INTO convs VALUES ('conv-abc', 'Switch Config')")
        live_conn.commit()

        try:
            st = ss.pack_agy(src, db_dir / "agy.db", full=False, prune=False, no_fts=False)
            self.assertEqual(st.added, 2)
            self.assertEqual(st.sessions_indexed, 1)
            self._assert_single_file_db(db_dir / "agy.db")
        finally:
            live_conn.close()

        # Target has stale WAL sidecar that should be removed on overwrite
        dst = self.root / "dst_agy"
        dst.mkdir(parents=True)
        (dst / "conversations.db").write_bytes(b"stale")
        (dst / "conversations.db-wal").write_bytes(b"stale-wal")

        st_un = ss.unpack_agy(db_dir / "agy.db", dst, conflict="overwrite", dry_run=False)
        self.assertEqual(st_un.written, 2)
        self.assertFalse((dst / "conversations.db-wal").exists())

        rconn = sqlite3.connect(str(dst / "conversations.db"))
        row = rconn.execute("SELECT title FROM convs WHERE id='conv-abc'").fetchone()
        rconn.close()
        self.assertEqual(row[0], "Switch Config")

        # Verify status and FTS5 search (including special chars)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ss.cmd_status(db_dir)
            ss.cmd_search("switch", "agy", db_dir, 10)
            ss.cmd_search("switch-config/test", "agy", db_dir, 10)
        out = buf.getvalue()
        self.assertIn("agy", out)
        self.assertIn("conv-abc", out)

    def test_claude_transcripts_and_history_fallback(self) -> None:
        src = self.root / "src_claude_hist"
        db_dir = self.root / "dbs_hist"
        proj_dir = src / "projects" / "-home-user-app"
        proj_dir.mkdir(parents=True)
        (src / "transcripts").mkdir(parents=True)

        # Full session in projects/
        (proj_dir / "sess-1.jsonl").write_text(
            json.dumps(
                {
                    "type": "user",
                    "sessionId": "sess-1",
                    "cwd": "/home/user/app",
                    "timestamp": "2026-11-25T00:00:00Z",
                    "message": {"content": "active project prompt"},
                }
            )
            + "\n"
        )
        # Transcript in transcripts/
        (src / "transcripts" / "ses_abc.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "user",
                            "timestamp": "2026-08-14T03:30:12.992Z",
                            "content": "legacy transcript token alpha",
                        }
                    ),
                    json.dumps({"type": "tool_use", "timestamp": "2026-08-14T03:30:13Z", "tool_name": "Read"}),
                ]
            )
            + "\n"
        )
        # history.jsonl contains both sess-1 (should not overwrite) and sess-purged (should fallback-index)
        (src / "history.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "display": "active project prompt",
                            "timestamp": 1795564800000,
                            "project": "/home/user/app",
                            "sessionId": "sess-1",
                        }
                    ),
                    json.dumps(
                        {
                            "display": "purged old prompt beta",
                            "timestamp": 1779414360000,
                            "project": "/home/user/legacy",
                            "sessionId": "sess-purged",
                        }
                    ),
                ]
            )
            + "\n"
        )

        st = ss.pack_claude(src, db_dir / "claude.db", full=False, prune=False, no_fts=False, no_memory=False)
        self.assertGreaterEqual(st.added, 3)
        self._assert_single_file_db(db_dir / "claude.db")

        con = sqlite3.connect(str(db_dir / "claude.db"))
        con.row_factory = sqlite3.Row
        try:
            f_row = con.execute(
                "SELECT category FROM files WHERE rel_path='transcripts/ses_abc.jsonl'"
            ).fetchone()
            self.assertEqual(f_row["category"], "transcript")

            s1 = con.execute("SELECT rel_path FROM sessions WHERE session_id='sess-1'").fetchone()
            self.assertEqual(s1["rel_path"], "projects/-home-user-app/sess-1.jsonl")

            s_purged = con.execute("SELECT rel_path, cwd, title FROM sessions WHERE session_id='sess-purged'").fetchone()
            self.assertEqual(s_purged["rel_path"], "history.jsonl")
            self.assertEqual(s_purged["cwd"], "/home/user/legacy")
            self.assertEqual(s_purged["title"], "purged old prompt beta")
        finally:
            con.close()

        # Verify unpack restores transcripts/ses_abc.jsonl
        dst = self.root / "dst_claude_hist"
        ss.unpack_claude(db_dir / "claude.db", dst, [], conflict="newer", dry_run=False)
        self.assertTrue((dst / "transcripts" / "ses_abc.jsonl").exists())

        # Verify FTS5 search hits both transcript and purged history fallback
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ss.cmd_search("alpha", "claude", db_dir, 10)
            ss.cmd_search("beta", "claude", db_dir, 10)
        out = buf.getvalue()
        self.assertIn("ses_abc", out)
        self.assertIn("sess-purged", out)


if __name__ == "__main__":
    unittest.main()
