import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const ENQUEUE_PATH = path.join(SCRIPT_DIR, "enqueue.py");
const TRANSCRIPTS_DIR = path.join(os.homedir(), ".cache", "agents-profile", "transcripts");

function extractMessageRecord(msg) {
  const info = msg?.info || msg || {};
  const role = String(info.role || msg?.role || "").toLowerCase();
  if (role !== "user" && role !== "assistant") {
    return null;
  }

  const parts = Array.isArray(msg?.parts) ? msg.parts : [];
  const textParts = [];
  const errParts = [];

  for (const part of parts) {
    if (!part || typeof part !== "object") continue;
    if (part.type === "text" && typeof part.text === "string" && part.text.trim()) {
      textParts.push(part.text.trim());
    } else if (part.type === "tool") {
      const state = part.state;
      if (state && state.status === "error" && state.error) {
        errParts.push(String(state.error).trim().slice(0, 300));
      }
    }
  }

  if (textParts.length === 0 && typeof msg?.text === "string" && msg.text.trim()) {
    textParts.push(msg.text.trim());
  }

  const text = textParts.join("\n").trim();
  const error = errParts.join("\n").trim();
  if (!text && !error) {
    return null;
  }
  return { type: "opencode_msg", role, text, error };
}

async function fetchSessionMessages(client, sessionID) {
  const fn = client?.session?.messages;
  if (typeof fn !== "function") {
    return [];
  }
  try {
    const res = await fn.call(client.session, { path: { id: sessionID } });
    const data = res?.data ?? res;
    if (Array.isArray(data)) return data;
  } catch {
    // Fallback signature
  }
  try {
    const res = await fn.call(client.session, { sessionID });
    const data = res?.data ?? res;
    if (Array.isArray(data)) return data;
  } catch {
    // Ignore errors so plugin never disrupts OpenCode
  }
  return [];
}

export const AgentsProfilePlugin = async ({ client, directory }) => {
  return {
    event: async ({ event }) => {
      try {
        if (process.env.AGENTS_PROFILE_WORKER === "1") {
          return;
        }
        const etype = event?.type;
        if (etype !== "session.idle" && etype !== "session.deleted") {
          return;
        }

        const sessionID = event?.properties?.sessionID || event?.properties?.info?.id;
        if (!sessionID || typeof sessionID !== "string") {
          return;
        }

        const messages = await fetchSessionMessages(client, sessionID);
        if (!Array.isArray(messages) || messages.length === 0) {
          return;
        }

        const lines = [];
        for (const msg of messages) {
          const rec = extractMessageRecord(msg);
          if (rec) {
            lines.push(JSON.stringify(rec));
          }
        }
        if (lines.length === 0) {
          return;
        }

        fs.mkdirSync(TRANSCRIPTS_DIR, { recursive: true, mode: 0o700 });
        const safeId = sessionID.replace(/[^A-Za-z0-9._-]/g, "_");
        const outFile = path.join(TRANSCRIPTS_DIR, `opencode-${safeId}.jsonl`);
        fs.writeFileSync(outFile, lines.join("\n") + "\n", { encoding: "utf-8", mode: 0o600 });

        const payload = JSON.stringify({
          hookEventName: etype === "session.deleted" ? "SessionEnd" : "Stop",
          session_id: sessionID,
          transcript_path: outFile,
          cwd: directory || "",
        });

        const child = spawn("python3", [ENQUEUE_PATH, "--tool", "opencode"], {
          stdio: ["pipe", "ignore", "ignore"],
          detached: true,
        });
        child.stdin.end(payload);
        child.unref();
      } catch {
        // Never disrupt OpenCode session flow
      }
    },
  };
};
