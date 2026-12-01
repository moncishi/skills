#!/usr/bin/env python3
"""Background distiller that extracts global lessons and AGENTS.md candidates."""

import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROFILE_DIR = Path(__file__).resolve().parent.parent
AGENTS_MD_PATH = PROFILE_DIR / "AGENTS.md"
LESSONS_MD_PATH = PROFILE_DIR / "LESSONS.md"
SCHEMA_PATH = Path(__file__).resolve().with_name("schema.json")

CACHE_DIR = Path.home() / ".cache" / "agents-profile"
QUEUE_PATH = CACHE_DIR / "queue.jsonl"
LOCK_PATH = CACHE_DIR / "worker.lock"
STATE_PATH = CACHE_DIR / "state.json"
INBOX_PATH = CACHE_DIR / "INBOX.md"
LOG_PATH = CACHE_DIR / "worker.log"
WORKER_CWD = Path("/tmp/agents-profile-worker-cwd")

DEFAULT_MODEL = os.environ.get("AGENTS_PROFILE_MODEL", "gemini-4-hydrogen-low")
MAX_LOG_BYTES = 512 * 1024
KEEP_LOG_BYTES = 256 * 1024
MAX_TRANSCRIPT_CHARS = 16000

ERROR_PATTERNS = re.compile(
    r"(Command exited with code [1-9]\d*|FATA\[|Error:|Traceback \(most recent call last\)|ERROR:)"
)

# Pre-model redaction patterns
REDACT_PATTERNS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"(sshpass\s+-p\s+)(\"[^\"]*\"|'[^']*'|\S+)", re.IGNORECASE), r"\1<REDACTED>"),
    (
        re.compile(
            r"\b(password|passwd|pwd|token|secret|api[_-]?key|apikey)\b(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|\S+)",
            re.IGNORECASE,
        ),
        r"\1\2<REDACTED>",
    ),
    (re.compile(r"\b(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.IGNORECASE), r"\1<REDACTED>"),
    (re.compile(r"\b(sk-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_\-]{20,})"), "<REDACTED>"),
    (
        re.compile(r"(https?://[^\s/\"'>]+)/(?:api/subscript/[^\s\"'>]+|[a-f0-9]{16,}[^\s\"'>]*)"),
        r"\1/<REDACTED>",
    ),
]

# Post-model strict rejection patterns (drop candidate if any match)
SECRET_CHECK_PATTERNS: List[re.Pattern] = [
    re.compile(r"sshpass\s+-p", re.IGNORECASE),
    re.compile(r"\b(password|passwd|api[_-]?key|apikey|secret|token)\b\s*[:=]\s*\S+", re.IGNORECASE),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{8,}", re.IGNORECASE),
    re.compile(r"\b(sk-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_\-]{20,})"),
    re.compile(r"https?://[^\s/\"'>]+/(?:api/subscript|[a-f0-9]{16,})"),
    re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
    re.compile(r"\b(?!127\.0\.0\.1\b)(?!0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}\b"),
]


def log_msg(msg: str) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > MAX_LOG_BYTES:
            data = LOG_PATH.read_bytes()[-KEEP_LOG_BYTES:]
            LOG_PATH.write_bytes(b"... [truncated] ...\n" + data)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def redact_text(text: str) -> str:
    out = text
    for pat, repl in REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def contains_secret(text: str) -> bool:
    for pat in SECRET_CHECK_PATTERNS:
        if pat.search(text):
            return True
    return False


def load_state() -> Dict[str, Any]:
    if not STATE_PATH.exists():
        return {}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state: Dict[str, Any]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def extract_user_request(raw: str) -> str:
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", raw, re.DOTALL)
    if m:
        return m.group(1).strip()
    cleaned = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", "", raw, flags=re.DOTALL)
    cleaned = re.sub(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", "", cleaned, flags=re.DOTALL)
    return cleaned.strip()


def extract_claude_content(content: Any) -> Tuple[str, Optional[str]]:
    if isinstance(content, str):
        return content.strip(), None
    if not isinstance(content, list):
        return "", None
    texts: List[str] = []
    err_snippet: Optional[str] = None
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"].strip())
        elif btype == "tool_result" and block.get("is_error"):
            c = block.get("content")
            if isinstance(c, str) and c.strip():
                err_snippet = c.strip()[:300]
            elif isinstance(c, list):
                parts = [x.get("text", "") for x in c if isinstance(x, dict) and isinstance(x.get("text"), str)]
                joined = "\n".join(parts).strip()
                if joined:
                    err_snippet = joined[:300]
    return "\n".join(t for t in texts if t), err_snippet


def extract_codex_text_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: List[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") in ("input_text", "output_text") and isinstance(block.get("text"), str):
            t = block["text"].strip()
            if t:
                parts.append(t)
    return "\n".join(parts)


def parse_transcript(path: Path) -> Tuple[int, str]:
    user_count = 0
    chunks: List[str] = []

    codex_event_user_count = 0
    codex_event_chunks: List[str] = []
    codex_resp_user_count = 0
    codex_resp_chunks: List[str] = []

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue

            rtype = rec.get("type")
            # Antigravity (agy) JSONL format
            if rtype == "USER_INPUT":
                txt = extract_user_request(str(rec.get("content") or ""))
                if txt:
                    user_count += 1
                    chunks.append(f"[USER]\n{txt[:1200]}")
            elif rtype == "PLANNER_RESPONSE":
                txt = str(rec.get("content") or "").strip()
                if txt:
                    chunks.append(f"[ASSISTANT]\n{txt[:1200]}")
            elif rtype == "GENERIC":
                txt = str(rec.get("content") or "")
                if ERROR_PATTERNS.search(txt):
                    chunks.append(f"[TOOL_ERROR]\n{txt.strip()[:300]}")

            # Claude Code JSONL format
            elif rtype in ("user", "assistant"):
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                txt, err_snip = extract_claude_content(msg.get("content"))
                if rtype == "user":
                    if txt:
                        user_count += 1
                        chunks.append(f"[USER]\n{txt[:1200]}")
                    if err_snip:
                        chunks.append(f"[TOOL_ERROR]\n{err_snip}")
                else:
                    if txt:
                        chunks.append(f"[ASSISTANT]\n{txt[:1200]}")

            # OpenCode exported JSONL format
            elif rtype == "opencode_msg":
                role = str(rec.get("role") or "").lower()
                txt = str(rec.get("text") or "").strip()
                err_txt = str(rec.get("error") or "").strip()
                if role == "user" and txt:
                    user_count += 1
                    chunks.append(f"[USER]\n{txt[:1200]}")
                elif role == "assistant" and txt:
                    chunks.append(f"[ASSISTANT]\n{txt[:1200]}")
                if err_txt:
                    chunks.append(f"[TOOL_ERROR]\n{err_txt[:300]}")

            # Codex CLI JSONL format
            elif rtype == "event_msg":
                payload = rec.get("payload")
                if not isinstance(payload, dict):
                    continue
                ptype = payload.get("type")
                if ptype == "user_message":
                    msg_txt = str(payload.get("message") or "").strip()
                    if msg_txt:
                        codex_event_user_count += 1
                        codex_event_chunks.append(f"[USER]\n{msg_txt[:1200]}")
                elif ptype == "agent_message":
                    msg_txt = str(payload.get("message") or "").strip()
                    if msg_txt:
                        codex_event_chunks.append(f"[ASSISTANT]\n{msg_txt[:1200]}")
            elif rtype == "response_item":
                payload = rec.get("payload")
                if not isinstance(payload, dict):
                    continue
                ptype = payload.get("type")
                if ptype == "message":
                    role = str(payload.get("role") or "").lower()
                    if role in ("user", "assistant"):
                        txt = extract_codex_text_blocks(payload.get("content"))
                        if txt:
                            if role == "user":
                                codex_resp_user_count += 1
                                codex_resp_chunks.append(f"[USER]\n{txt[:1200]}")
                            else:
                                codex_resp_chunks.append(f"[ASSISTANT]\n{txt[:1200]}")
                elif ptype == "custom_tool_call_output":
                    out_txt = str(payload.get("output") or "")
                    if ERROR_PATTERNS.search(out_txt):
                        err_chunk = f"[TOOL_ERROR]\n{out_txt.strip()[:300]}"
                        codex_event_chunks.append(err_chunk)
                        codex_resp_chunks.append(err_chunk)

    if not chunks:
        if codex_event_user_count > 0:
            user_count = codex_event_user_count
            chunks = codex_event_chunks
        elif codex_resp_chunks:
            user_count = codex_resp_user_count
            chunks = codex_resp_chunks

    combined = "\n\n".join(chunks)
    if len(combined) > MAX_TRANSCRIPT_CHARS:
        half = MAX_TRANSCRIPT_CHARS // 2 - 40
        combined = combined[:half] + "\n\n... [middle truncated] ...\n\n" + combined[-half:]
    return user_count, redact_text(combined)


def existing_summaries() -> Tuple[str, str]:
    agents_head = ""
    lessons_titles = ""
    if AGENTS_MD_PATH.exists():
        lines = [
            ln.strip()
            for ln in AGENTS_MD_PATH.read_text(encoding="utf-8").splitlines()
            if ln.strip().startswith("#") or ln.strip().startswith("-")
        ]
        agents_head = "\n".join(lines[:40])
    if LESSONS_MD_PATH.exists():
        titles = [
            ln.strip()
            for ln in LESSONS_MD_PATH.read_text(encoding="utf-8").splitlines()
            if ln.strip().startswith("### ")
        ]
        lessons_titles = "\n".join(titles)
    return agents_head, lessons_titles


def build_prompt(transcript_excerpt: str) -> str:
    agents_head, lessons_titles = existing_summaries()
    return f"""你是一个极度严格的全局工程经验提炼器。请分析下面的 AI 编程会话摘要，只提取**跨项目、长期有效、可复用**的全局经验或全局规范候选。

严格过滤规则（违反任意一条必须丢弃）：
1. 任何只适用于单一仓库、单一项目代码结构、特定硬件板卡或特定业务需求的规则 -> **丢弃**。
2. 任何一次性故障、临时状态、当前任务进度 -> **丢弃**。
3. 任何密码、Token、API Key、订阅链接、私密 IP、邮箱、账号凭据 -> **严禁输出**。
4. 与下方已有条目重复或语义高度重叠的 -> **丢弃**。
5. 如果没有值得全局沉淀的内容，直接返回空数组：{{"lessons": [], "agents_md_candidates": []}}。

已有全局 AGENTS.md 摘要：
{agents_head or "(无)"}

已有全局 LESSONS.md 标题：
{lessons_titles or "(无)"}

字段说明：
- lessons: 跨项目可复用的具体踩坑/排障经验（title 为简短中文标题不含编号；symptom 为现象/风险；practice 为可复用做法；confidence 为 high/medium/low）。
- agents_md_candidates: 高频影响跨项目行为的全局环境变更或规则建议（section 为建议归属章节；proposal 为建议新增或合并的 1-2 句规则；reason 为依据；confidence 为 high/medium/low）。

只输出符合 JSON Schema 的纯 JSON，不要附加任何解释。

=== 会话摘要 ===
{transcript_excerpt}
"""


def has_env_proxy() -> bool:
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        if os.environ.get(key, "").strip():
            return True
    return False


def extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```\s*$", "", s).strip()
    decoder = json.JSONDecoder()
    idx = s.find("{")
    while idx != -1:
        try:
            obj, _ = decoder.raw_decode(s[idx:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx = s.find("{", idx + 1)
    return None


def run_agy_model(prompt: str, model: str) -> Optional[Dict[str, Any]]:
    WORKER_CWD.mkdir(parents=True, exist_ok=True)
    agy_bin = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
    gg_bin = shutil.which("gg")

    base_cmd: List[str] = [agy_bin]
    if not has_env_proxy() and gg_bin:
        base_cmd = [gg_bin, agy_bin]

    env = os.environ.copy()
    env["AGENTS_PROFILE_WORKER"] = "1"

    def invoke(use_schema: bool) -> subprocess.CompletedProcess:
        cmd = list(base_cmd) + [
            "--model",
            model,
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--print-timeout",
            "60s",
        ]
        if use_schema and SCHEMA_PATH.exists():
            cmd.extend(["--json-schema", str(SCHEMA_PATH)])
        cmd.extend(["-p", prompt])
        return subprocess.run(
            cmd,
            cwd=str(WORKER_CWD),
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )

    res = invoke(use_schema=True)
    if res.returncode != 0:
        log_msg(f"agy --json-schema failed (rc={res.returncode}), retrying without schema: {res.stderr[:200]}")
        res = invoke(use_schema=False)

    if res.returncode != 0:
        log_msg(f"agy failed (rc={res.returncode}): {res.stderr[:300]}")
        return None

    try:
        outer = json.loads(res.stdout)
        resp_text = outer.get("response", "") if isinstance(outer, dict) else ""
        if not resp_text:
            return None
        parsed = extract_json_object(resp_text)
        if parsed is not None:
            return parsed
    except Exception as exc:
        log_msg(f"failed to parse model JSON output: {exc}; stdout={res.stdout[:300]}")
    return None


def norm_key(s: str) -> str:
    return re.sub(r"[\W_]+", "", s.lower())


def filter_and_sanitize(result: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    lessons: List[Dict[str, Any]] = []
    for item in result.get("lessons") or []:
        if not isinstance(item, dict):
            continue
        if item.get("confidence") != "high":
            continue
        title = str(item.get("title") or "").strip()
        symptom = str(item.get("symptom") or "").strip()
        practice = str(item.get("practice") or "").strip()
        if not (title and symptom and practice):
            continue
        if contains_secret(f"{title}\n{symptom}\n{practice}"):
            log_msg(f"dropped lesson containing potential secret: {title}")
            continue
        lessons.append(
            {"title": title, "symptom": symptom, "practice": practice, "confidence": "high"}
        )

    candidates: List[Dict[str, Any]] = []
    for item in result.get("agents_md_candidates") or []:
        if not isinstance(item, dict):
            continue
        conf = str(item.get("confidence") or "")
        if conf not in ("high", "medium"):
            continue
        section = str(item.get("section") or "").strip()
        proposal = str(item.get("proposal") or "").strip()
        reason = str(item.get("reason") or "").strip()
        if not (section and proposal and reason):
            continue
        if contains_secret(f"{section}\n{proposal}\n{reason}"):
            log_msg(f"dropped agents_md candidate containing potential secret: {section}")
            continue
        candidates.append(
            {"section": section, "proposal": proposal, "reason": reason, "confidence": conf}
        )

    return {"lessons": lessons, "agents_md_candidates": candidates}


def append_lessons(lessons: List[Dict[str, Any]]) -> List[str]:
    if not lessons or not LESSONS_MD_PATH.exists():
        return []
    text = LESSONS_MD_PATH.read_text(encoding="utf-8")
    existing_nums = [int(n) for n in re.findall(r"^###\s+L(\d+)[：:]", text, re.MULTILINE)]
    next_num = max(existing_nums, default=0) + 1
    existing_titles = [
        norm_key(t) for t in re.findall(r"^###\s+L\d+[：:]\s*(.+)$", text, re.MULTILINE)
    ]

    added_blocks: List[str] = []
    added_labels: List[str] = []
    for item in lessons:
        nk = norm_key(item["title"])
        if not nk or any(nk == et or (len(nk) >= 6 and (nk in et or et in nk)) for et in existing_titles):
            continue
        code = f"L{next_num:02d}"
        next_num += 1
        existing_titles.append(nk)
        block = (
            f"### {code}：{item['title']}\n"
            f"- **现象/风险**：{item['symptom']}\n"
            f"- **做法**：{item['practice']}\n"
        )
        added_blocks.append(block)
        added_labels.append(f"{code}：{item['title']}")

    if not added_blocks:
        return []

    insert_text = "\n" + "\n".join(added_blocks)
    anchor = "\n---\n\n## 新增记录模板"
    if anchor in text:
        new_text = text.replace(anchor, insert_text + anchor, 1)
    else:
        new_text = text.rstrip() + "\n" + insert_text
    LESSONS_MD_PATH.write_text(new_text, encoding="utf-8")
    return added_labels


def update_inbox(candidates: List[Dict[str, Any]]) -> int:
    if not candidates:
        return 0
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    header = (
        "# Agents Profile 待审候选队列 (INBOX)\n\n"
        "以下候选规则由后台提炼写入，需人工确认后才能合入 `AGENTS.md`（重复命中 ≥ 2 次标记 `★ 建议晋升`）。\n\n"
    )
    entries: Dict[str, Dict[str, Any]] = {}
    if INBOX_PATH.exists():
        raw = INBOX_PATH.read_text(encoding="utf-8")
        pattern = re.compile(
            r"<!-- key:([^|\n]+)\|hits:(\d+) -->\n(.*?)(?=\n<!-- key:|\Z)",
            re.DOTALL,
        )
        for m in pattern.finditer(raw):
            k = m.group(1).strip()
            hits = int(m.group(2))
            body = m.group(3).strip()
            entries[k] = {"hits": hits, "body": body}

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    updated = 0
    for item in candidates:
        k = norm_key(f"{item['section']}_{item['proposal'][:32]}")
        if not k:
            continue
        hits = entries[k]["hits"] + 1 if k in entries else 1
        star = " ★ 建议晋升" if hits >= 2 else ""
        body = (
            f"### [{item['section']}]{star}\n"
            f"- **建议内容**：{item['proposal']}\n"
            f"- **依据**：{item['reason']}\n"
            f"- **置信度**：{item['confidence']} ｜ **命中次数**：{hits} ｜ **最近更新**：{now_str}"
        )
        entries[k] = {"hits": hits, "body": body}
        updated += 1

    blocks = [f"<!-- key:{k}|hits:{v['hits']} -->\n{v['body']}" for k, v in entries.items()]
    INBOX_PATH.write_text(header + "\n\n".join(blocks) + "\n", encoding="utf-8")
    return updated


def should_process(item: Dict[str, Any], state: Dict[str, Any], cooldown: int) -> Tuple[bool, int]:
    tpath = item.get("transcript_path") or ""
    if not tpath or not os.path.isfile(tpath):
        return False, 0
    size = os.path.getsize(tpath)
    key = item.get("session_id") or tpath
    prev = state.get(key) if isinstance(state.get(key), dict) else {}
    last_ts = float(prev.get("last_ts", 0))
    last_size = int(prev.get("last_size", 0))
    event = (item.get("event") or "").strip()

    if event == "Stop":
        if (time.time() - last_ts) < cooldown:
            return False, size
        if (size - last_size) < 2000:
            return False, size
    else:
        if size <= last_size:
            return False, size
    return True, size


def process_single(
    transcript_path: Path,
    model: str,
    dry_run: bool,
    min_user_msgs: int,
) -> Optional[Dict[str, Any]]:
    user_count, excerpt = parse_transcript(transcript_path)
    if user_count < min_user_msgs or len(excerpt) < 300:
        log_msg(f"skipped low-signal transcript ({user_count} msgs, {len(excerpt)} chars): {transcript_path}")
        return {"lessons": [], "agents_md_candidates": [], "skipped": True}

    prompt = build_prompt(excerpt)
    raw_res = run_agy_model(prompt, model)
    if raw_res is None:
        return None

    clean_res = filter_and_sanitize(raw_res)
    if dry_run:
        return clean_res

    added_lessons = append_lessons(clean_res["lessons"])
    inbox_updates = update_inbox(clean_res["agents_md_candidates"])
    log_msg(
        f"processed {transcript_path.name}: added_lessons={added_lessons}, inbox_updates={inbox_updates}"
    )
    return clean_res


def drain_queue() -> List[Dict[str, Any]]:
    if not QUEUE_PATH.exists():
        return []
    lines = QUEUE_PATH.read_text(encoding="utf-8").splitlines()
    QUEUE_PATH.write_text("", encoding="utf-8")
    items: List[Dict[str, Any]] = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                items.append(obj)
        except json.JSONDecodeError:
            continue

    # Collapse duplicate transcript_path in batch, keeping latest (preferring SessionEnd)
    latest: Dict[str, Dict[str, Any]] = {}
    for item in items:
        tp = item.get("transcript_path") or ""
        if not tp:
            continue
        prev = latest.get(tp)
        if prev and prev.get("event") == "SessionEnd" and item.get("event") != "SessionEnd":
            continue
        latest[tp] = item
    return list(latest.values())


def main() -> int:
    parser = argparse.ArgumentParser(description="Distill global rules/lessons via agy Hydrogen")
    parser.add_argument("--dry-run", action="store_true", help="Print extracted JSON without writing files")
    parser.add_argument("--transcript", help="Process a single transcript file directly")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="agy model id")
    parser.add_argument("--cooldown", type=int, default=180, help="Stop-hook cooldown seconds")
    args = parser.parse_args()

    if args.transcript:
        tpath = Path(args.transcript)
        if not tpath.is_file():
            sys.stderr.write(f"Transcript not found: {tpath}\n")
            return 1
        res = process_single(tpath, args.model, args.dry_run, min_user_msgs=1)
        if res is None:
            return 1
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_PATH, "w", encoding="utf-8") as lockf:
        try:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0

        state = load_state()
        for _ in range(2):
            batch = drain_queue()
            if not batch:
                break
            for item in batch:
                ok, size = should_process(item, state, args.cooldown)
                if not ok:
                    continue
                tpath = Path(item["transcript_path"])
                res = process_single(tpath, args.model, args.dry_run, min_user_msgs=2)
                if res is not None and not args.dry_run:
                    key = item.get("session_id") or str(tpath)
                    state[key] = {"last_ts": time.time(), "last_size": size}
                    save_state(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
