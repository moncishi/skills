#!/usr/bin/env python3
"""Fast, non-blocking hook enqueuer for agents-profile."""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

CACHE_DIR = Path.home() / ".cache" / "agents-profile"
QUEUE_PATH = CACHE_DIR / "queue.jsonl"
WORKER_PATH = Path(__file__).resolve().with_name("worker.py")
WORKER_CWD = Path("/tmp/agents-profile-worker-cwd")


def respond_empty() -> None:
    sys.stdout.write("{}\n")
    sys.stdout.flush()


def main() -> int:
    if os.environ.get("AGENTS_PROFILE_WORKER") == "1":
        respond_empty()
        return 0

    parser = argparse.ArgumentParser(description="Enqueue transcript for agents-profile worker")
    parser.add_argument("--tool", default="unknown", help="Calling CLI tool name")
    args = parser.parse_args()

    raw = ""
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
    except Exception:
        respond_empty()
        return 0

    if not raw.strip():
        respond_empty()
        return 0

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        respond_empty()
        return 0

    if not isinstance(payload, dict):
        respond_empty()
        return 0

    if payload.get("continuationActive"):
        respond_empty()
        return 0

    transcript_path = payload.get("transcriptPath") or payload.get("transcript_path") or ""
    session_id = payload.get("conversationId") or payload.get("session_id") or ""
    cwd = payload.get("cwd") or ""
    reason = payload.get("terminationReason") or payload.get("reason") or ""
    event = payload.get("hookEventName") or payload.get("hook_event_name") or ""

    if not transcript_path or not os.path.isfile(transcript_path):
        respond_empty()
        return 0

    try:
        if cwd and os.path.realpath(cwd) == os.path.realpath(str(WORKER_CWD)):
            respond_empty()
            return 0
    except OSError:
        pass

    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(CACHE_DIR, 0o700)
        item = {
            "tool": args.tool,
            "event": event,
            "session_id": session_id,
            "transcript_path": os.path.abspath(transcript_path),
            "cwd": cwd,
            "reason": reason,
            "enqueued_at": time.time(),
        }
        with open(QUEUE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")

        env = os.environ.copy()
        env["AGENTS_PROFILE_WORKER"] = "1"
        subprocess.Popen(
            [sys.executable, str(WORKER_PATH)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
    except Exception:
        # Never block or fail the parent CLI lifecycle.
        pass

    respond_empty()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
