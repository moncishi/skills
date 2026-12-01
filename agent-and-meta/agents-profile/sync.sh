#!/usr/bin/env bash
set -euo pipefail

PROFILE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="${PROFILE_DIR}/AGENTS.md"
ENQUEUE_PY="${PROFILE_DIR}/scripts/enqueue.py"
OPENCODE_PLUGIN_SRC="${PROFILE_DIR}/scripts/opencode-plugin.js"
DATE_TAG="$(date +%Y%m%d)"

DO_LINKS=1
DO_HOOKS=1

for arg in "$@"; do
  case "$arg" in
    --links-only)
      DO_HOOKS=0
      ;;
    --hooks-only)
      DO_LINKS=0
      ;;
    -h|--help)
      cat << 'USAGE'
Usage: sync.sh [--links-only | --hooks-only]
  (default)     Sync global instruction symlinks and deploy hooks/plugins for AGY, Claude Code, Codex CLI, and OpenCode.
  --links-only  Only sync global AGENTS.md / CLAUDE.md symlinks.
  --hooks-only  Only deploy hooks and plugins for all 4 tools.
USAGE
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

if [[ ! -f "$SRC" ]]; then
  echo "Error: source file not found: $SRC" >&2
  exit 1
fi

backup_if_regular_file() {
  local target="$1"
  if [[ -e "$target" && ! -L "$target" ]]; then
    local bak="${target}.bak-${DATE_TAG}"
    if [[ -e "$bak" ]]; then
      bak="${target}.bak-${DATE_TAG}-$(date +%H%M%S)"
    fi
    mv -- "$target" "$bak"
    echo "Backed up: $target -> $bak"
  fi
}

if [[ "$DO_LINKS" -eq 1 ]]; then
  echo "=== Syncing global instruction symlinks ==="
  LINK_TARGETS=(
    "${HOME}/.claude/CLAUDE.md"
    "${HOME}/.codex/AGENTS.md"
    "${HOME}/.config/opencode/AGENTS.md"
    "${HOME}/.gemini/config/AGENTS.md"
  )
  for target in "${LINK_TARGETS[@]}"; do
    mkdir -p -- "$(dirname "$target")"
    backup_if_regular_file "$target"
    ln -sfn -- "$SRC" "$target"
    echo "Linked: $target -> $SRC"
  done

fi

if [[ "$DO_HOOKS" -eq 1 ]]; then
  echo "=== Deploying hooks & plugins for 4 tools ==="
  if [[ ! -f "$ENQUEUE_PY" ]]; then
    echo "Error: enqueue script not found: $ENQUEUE_PY" >&2
    exit 1
  fi
  if [[ ! -f "$OPENCODE_PLUGIN_SRC" ]]; then
    echo "Error: opencode plugin not found: $OPENCODE_PLUGIN_SRC" >&2
    exit 1
  fi

  python3 - "$PROFILE_DIR" "$DATE_TAG" << 'PY'
import json
import os
import shutil
import sys
from pathlib import Path

profile_dir = Path(sys.argv[1])
date_tag = sys.argv[2]
home = Path.home()
enqueue_py = str(profile_dir / "scripts" / "enqueue.py")


def backup_once_if_needed(path: Path) -> None:
    if not path.exists():
        return
    bak = path.with_name(f"{path.name}.bak-{date_tag}")
    if not bak.exists():
        shutil.copy2(path, bak)
        print(f"Backed up: {path} -> {bak}")


def write_json_atomic(path: Path, data: dict, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    elif path.exists():
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
    os.replace(tmp, path)


def is_our_enqueue_cmd(cmd: str, tool: str) -> bool:
    return isinstance(cmd, str) and "enqueue.py" in cmd and f"--tool {tool}" in cmd


# 1. AGY (~/.gemini/config/hooks.json)
agy_path = home / ".gemini" / "config" / "hooks.json"
agy_data = json.loads(agy_path.read_text(encoding="utf-8")) if agy_path.exists() else {}
desired_agy = {
    "Stop": [
        {
            "type": "command",
            "command": f"python3 {enqueue_py} --tool agy",
            "timeout": 5,
        }
    ]
}
if agy_data.get("agents-profile-capture") != desired_agy:
    backup_once_if_needed(agy_path)
    agy_data["agents-profile-capture"] = desired_agy
    write_json_atomic(agy_path, agy_data)
    print(f"Updated AGY hook: {agy_path}")
else:
    print(f"AGY hook up-to-date: {agy_path}")


# 2. Claude Code (~/.claude/settings.json)
claude_path = home / ".claude" / "settings.json"
claude_data = json.loads(claude_path.read_text(encoding="utf-8")) if claude_path.exists() else {}
claude_before = json.dumps(claude_data, sort_keys=True)
hooks_c = claude_data.setdefault("hooks", {})
se_c = hooks_c.setdefault("SessionEnd", [])
desired_claude_cmd = f"python3 {enqueue_py} --tool claude"

cleaned_c = []
for entry in se_c:
    if not isinstance(entry, dict):
        cleaned_c.append(entry)
        continue
    inner = [
        h for h in (entry.get("hooks") or [])
        if not (isinstance(h, dict) and is_our_enqueue_cmd(h.get("command", ""), "claude"))
    ]
    if inner:
        new_entry = dict(entry)
        new_entry["hooks"] = inner
        cleaned_c.append(new_entry)

cleaned_c.append(
    {
        "hooks": [
            {
                "type": "command",
                "command": desired_claude_cmd,
                "timeout": 5,
            }
        ]
    }
)
hooks_c["SessionEnd"] = cleaned_c

if json.dumps(claude_data, sort_keys=True) != claude_before or not claude_path.exists():
    backup_once_if_needed(claude_path)
    write_json_atomic(claude_path, claude_data, mode=0o600)
    print(f"Updated Claude SessionEnd hook: {claude_path}")
else:
    print(f"Claude SessionEnd hook up-to-date: {claude_path}")


# 3. Codex CLI (~/.codex/hooks.json)
codex_path = home / ".codex" / "hooks.json"
codex_data = json.loads(codex_path.read_text(encoding="utf-8")) if codex_path.exists() else {"hooks": {}}
codex_before = json.dumps(codex_data, sort_keys=True)
hooks_x = codex_data.setdefault("hooks", {})
se_x = hooks_x.setdefault("SessionEnd", [])
desired_codex_cmd = f"python3 {enqueue_py} --tool codex"

cleaned_x = []
for entry in se_x:
    if not isinstance(entry, dict):
        cleaned_x.append(entry)
        continue
    inner = [
        h for h in (entry.get("hooks") or [])
        if not (isinstance(h, dict) and is_our_enqueue_cmd(h.get("command", ""), "codex"))
    ]
    if inner:
        new_entry = dict(entry)
        new_entry["hooks"] = inner
        cleaned_x.append(new_entry)

cleaned_x.append(
    {
        "matcher": "*",
        "hooks": [
            {
                "type": "command",
                "command": desired_codex_cmd,
                "timeout": 3,
            }
        ],
    }
)
hooks_x["SessionEnd"] = cleaned_x

if json.dumps(codex_data, sort_keys=True) != codex_before or not codex_path.exists():
    backup_once_if_needed(codex_path)
    write_json_atomic(codex_path, codex_data, mode=0o600)
    print(f"Updated Codex SessionEnd hook: {codex_path}")
else:
    print(f"Codex SessionEnd hook up-to-date: {codex_path}")
PY

  # 4. OpenCode (~/.config/opencode/plugins/agents-profile.js)
  OPENCODE_PLUGIN_DST="${HOME}/.config/opencode/plugins/agents-profile.js"
  mkdir -p -- "$(dirname "$OPENCODE_PLUGIN_DST")"
  backup_if_regular_file "$OPENCODE_PLUGIN_DST"
  ln -sfn -- "$OPENCODE_PLUGIN_SRC" "$OPENCODE_PLUGIN_DST"
  echo "Linked OpenCode plugin: $OPENCODE_PLUGIN_DST -> $OPENCODE_PLUGIN_SRC"
fi

echo ""
echo "Deployment complete."
echo "Note: On a new machine, open Codex CLI once and approve the new SessionEnd hook via '/hooks' if prompted."
