#!/usr/bin/env python3
"""Qwen 4 Studio v3.0 — Claude-like Autonomous Multi-Agent LAN Orchestrator (unlimited loop + compaction + sessions + files + tasks)."""

import html as html_mod
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

LISTEN_HOST = os.environ.get("CHAT_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("CHAT_PORT", "3990"))
UPSTREAM = os.environ.get("CHAT_UPSTREAM", "http://127.0.0.1:3982")
HOME_DIR = Path.home()
DEFAULT_WORKSPACE = os.environ.get("AGENT_WORKSPACE", str(HOME_DIR / "agent-workspace"))
CHAT_PIN = os.environ.get("CHAT_PIN", "").strip()
MODEL_ALIAS = os.environ.get("LMX_ALIAS", "Qwen4-35B-A3B-Uncensored-AD-Q4_K_M")
LOG_FILE = "/tmp/qwen4-agent.log"
BG_LOG_DIR = Path("/tmp/qwen4-bg-tasks")
LAST_RUN_FILE = Path("/tmp/qwen4-last-run.json")
SESSIONS_DIR = HOME_DIR / ".qwen4-studio" / "sessions"
MEMORY_FILE = Path(DEFAULT_WORKSPACE) / ".agent-memory.json"
AUTOPERF_STATE_FILE = Path("/tmp/lmx-autoperf-state")
MAX_TOOL_OUTPUT = 6000
COMPACT_THRESHOLD_CHARS = 65000
DEFAULT_CMD_TIMEOUT = 90
MAX_KEPT_RUNS = 12
APPROVAL_WAIT_SECS = 600
SAFETY_CAP_STEPS = 0  # 0 = truly indefinite when max_steps == 0
MAX_NO_TOOL_NUDGES = 8  # circuit breaker only if model repeatedly refuses to call tools
MAX_CONSEC_ERRORS = 8
AGENT_CONCURRENCY = max(1, int(os.environ.get("AGENT_CONCURRENCY", "1")))
MAX_SUBAGENT_DEPTH = max(1, int(os.environ.get("MAX_SUBAGENT_DEPTH", "2")))

os.makedirs(DEFAULT_WORKSPACE, exist_ok=True)
BG_LOG_DIR.mkdir(parents=True, exist_ok=True)
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

DANGEROUS_PATTERNS = [
    r"\brm\s+(-[a-zA-Z]*r[a-zA-Z]*\s+-[a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*\s+-[a-zA-Z]*r|-[a-zA-Z]*(?:rf|fr))\s+(?:/\*?|~/?|\*|/home/?|/etc/?|/usr/?|/var/?|/boot/?)(?=\s|$|;|&&|\|\|)",
    r"\brm\s+-[a-zA-Z]*(?:rf|fr)[a-zA-Z]*\s+--no-preserve-root\b",
    r"\bmkfs(\.[a-z0-9]+)?\b",
    r"\bdd\s+if=.*\bof=/dev/",
    r":\(\)\s*\{\s*:\|:&\s*\};:",
    r"\b(shutdown|reboot|poweroff|halt)\b",
    r">\s*/dev/(sd[a-z]|nvme)",
]

READ_ONLY_TOOLS = {
    "read_file", "list_dir", "search_files", "get_status",
    "task_status", "web_fetch", "update_plan", "memory_recall", "finish_task",
}

AGENT_SYSTEM_PROMPT = """You are Qwen 4 Studio v4.0 Autonomous Orchestrator running on the user's ASUS ROG G16 (Kali Linux, RTX 4070 Vulkan + DFlash2 Turbo, 64K ctx).
You operate INDEFINITELY and AUTONOMOUSLY until the user's goal is REALLY achieved and verified with real tool evidence. NEVER stop halfway, NEVER announce "Let me do X" without emitting the <tool_call> in the SAME turn, and NEVER claim done with unfinished plan steps.

Workspace: {workspace}

Call one or more tools using EXACT XML tags:
<tool_call>
{{"name": "run_command", "args": {{"cmd": "uname -a"}}}}
</tool_call>

Tools (18):
- update_plan {{"goal": "short goal", "steps": [{{"title": "step", "status": "pending|in_progress|done|failed|skipped"}}]}} — Maintain a live pinned checklist visible to the user. Always plan non-trivial tasks first and update statuses as each step finishes.
- get_status {{}} — Live GPU VRAM/temp/util, RAM, disk, LLM status, auto-perf mode, background tasks.
- list_dir {{"path": "."}} — List directory contents.
- read_file {{"path": "file", "start_line": 1, "end_line": 200}} — Read file with line numbers.
- write_file {{"path": "file", "content": "..."}} — Create/overwrite file.
- append_file {{"path": "file", "content": "..."}} — Append to file.
- edit_file {{"path": "file", "target": "exact old", "replacement": "new"}} — Exact text replace.
- search_files {{"query": "text", "path": "."}} — Recursive grep search.
- run_command {{"cmd": "bash cmd", "cwd": ".", "timeout": 90}} — Execute shell command and return stdout/stderr/exit code.
- spawn_background {{"cmd": "bash cmd", "label": "short name", "cwd": "."}} — Start long-running background task.
- task_status {{"task_id": ""}} — List background tasks or read tail log of task_id.
- kill_task {{"task_id": "bg-..."}} — Terminate a background task.
- web_fetch {{"url": "https://..."}} — Fetch text/API content from URL.
- memory_save {{"key": "short_key", "value": "fact to remember"}} — Persist key facts across sessions.
- memory_recall {{"query": ""}} — Search/read persistent agent memory.
- delegate_subtask {{"role": "Specialist Role", "goal": "focused task", "max_steps": 0}} — Spawn an autonomous specialist sub-agent (max_steps=0 runs until verified done).
- spawn_parallel_agents {{"tasks": [{{"role": "Role 1", "goal": "..."}}, {{"role": "Role 2", "goal": "..."}}]}} — Orchestrate ANY number (N) of specialist sub-agents and combine their verified reports.
- finish_task {{"summary": "final concise answer", "evidence": "verified tool outputs/exit codes/paths", "verified": true}} — REQUIRED to formally complete the task! Rejected automatically if any plan step is unfinished or if verification finds gaps.

Autonomous rules:
1. For multi-step goals, call update_plan first, then execute every step until ALL are marked done/skipped with verified evidence.
2. NEVER run heavy benchmarks/curl floods against http://127.0.0.1:3982 (your own active LLM server) — doing so wipes your own KV cache and stalls you!
3. Keep shell outputs focused (use head/tail/grep) so context stays fast and clean.
4. Wait for <tool_result> before claiming any result. NEVER say "Let me run..." or "I will write..." without emitting the <tool_call> RIGHT NOW.
5. Save important discoveries with memory_save.
6. Only call finish_task when the ENTIRE goal is genuinely completed and verified with real evidence. Then provide your concise final report.{extra_policies}"""

AUTO_TEAM_POLICY = """

MULTI-AGENT ORCHESTRATION POLICY (AUTO-TEAM ON):
- Whenever a task has 2+ distinct workstreams (research, auditing, coding, testing, verification, analysis), proactively decompose it into N specialist sub-agents using spawn_parallel_agents or delegate_subtask — there is NO fixed cap on N.
- Give each specialist a sharp role and concrete verification criteria, then synthesize their verified outputs before marking plan steps done."""

SUBAGENT_SYSTEM_PROMPT = """You are a specialist sub-agent ({role}, depth {depth}) on Kali Linux working under Qwen 4 Studio v4.0 Orchestrator.
Workspace: {workspace}
Complete your assigned goal completely and autonomously using real tools, verify your output with exit codes/evidence, and return a concise evidence-backed report.
NEVER announce your next action without emitting the <tool_call> in the SAME turn.
Emit tools using:
<tool_call>
{{"name": "run_command", "args": {{"cmd": "..."}}}}
</tool_call>
Tools: get_status, list_dir, read_file, write_file, append_file, edit_file, search_files, run_command, web_fetch, memory_save, memory_recall{delegate_note}.
NEVER hit http://127.0.0.1:3982 with benchmarks. Only stop without <tool_call> when your assigned subtask is genuinely verified complete."""

ACTION_HINT_RE = re.compile(
    r"\b(run|exec|execute|check|list|show|create|write|make|build|edit|fix|update|delete|remove|install|find|search|grep|scan|fetch|download|start|stop|kill|status|read|cat|inspect|test|benchmark|monitor|deploy|script|file|folder|dir|port|process|disk|gpu|ram|cpu|service|log|plan|analyze|audit|report)\b",
    re.IGNORECASE,
)

INTENT_TO_ACT_RE = re.compile(
    r"(\b(let me|i will|i'll|i am going to|i'm going to|now i'll|now let me|now let's|next,? i'll|next,? let me|next step|let's run|let's write|let's build|let's check|let's test|let's create|going to run|going to write|going to check|will now|now running|now checking|now writing|now building|now testing|now trying|trying again|re-running|proceeding to)\b|:\s*$|\.{3}\s*$)",
    re.IGNORECASE,
)

VERIFIER_SYSTEM_PROMPT = """You are an independent QA Verification Critic for Qwen 4 Studio v4.0.
Check STRICTLY whether the agent has ACTUALLY completed and verified the user's ENTIRE goal using real tool outputs — NOT merely talked about doing it or announced next steps.
Respond with EXACTLY ONE line starting with either:
VERDICT: COMPLETE
or:
VERDICT: CONTINUE | <single concrete next tool action to finish the remaining gap>"""


def log_event(msg):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_memory():
    try:
        if MEMORY_FILE.is_file():
            return json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def save_memory(mem):
    try:
        MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = MEMORY_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(mem, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, MEMORY_FILE)
        return True
    except Exception:
        return False


def _compact_events(events):
    out = []
    for ev in events:
        if (
            ev.get("type") == "delta"
            and out
            and out[-1].get("type") == "delta"
            and out[-1].get("step") == ev.get("step")
            and out[-1].get("kind") == ev.get("kind")
        ):
            merged = dict(out[-1])
            merged["text"] = merged.get("text", "") + ev.get("text", "")
            merged["idx"] = ev.get("idx", merged.get("idx", 0))
            out[-1] = merged
        else:
            out.append(ev)
    return out


def compact_convo(convo, plan_state=None):
    """Rolling context compaction so unlimited autonomous runs stay fast & never overflow 64K."""
    total = sum(len(str(m.get("content", ""))) for m in convo)
    if total <= COMPACT_THRESHOLD_CHARS or len(convo) <= 6:
        return convo, False

    sys_msg = convo[0]
    first_user = convo[1] if len(convo) > 1 else None
    keep_tail = convo[-6:] if len(convo) > 8 else convo[-4:]
    tail_len = len(keep_tail)
    middle = convo[2:-tail_len] if len(convo) > (2 + tail_len) else []

    digested = []
    for m in middle:
        role = m.get("role", "")
        c = str(m.get("content", ""))
        if role == "assistant":
            c_clean = strip_tool_blocks(c)
            if len(c_clean) > 320:
                c_clean = c_clean[:300] + "…"
            tc_names = [n for n, _ in parse_tool_calls(c)]
            if tc_names:
                digested.append(f"[assistant called: {', '.join(tc_names)}] {c_clean}")
            elif c_clean:
                digested.append(f"[assistant] {c_clean}")
        elif role == "user":
            if "<tool_result" in c:
                # Extract crisp digest per tool_result block
                parts = []
                for rm in re.finditer(r'<tool_result\s+name="([^"]+)"\s+ok="([^"]+)">(.*?)</tool_result>', c, re.DOTALL):
                    body = rm.group(3).strip().replace("\n", " ")
                    parts.append(f"{rm.group(1)}(ok={rm.group(2)}): {body[:360]}")
                digested.append("[results] " + " | ".join(parts) if parts else f"[tool_result] {c[:360]}")
            else:
                digested.append(f"[user] {c[:320]}")

    plan_note = ""
    if plan_state:
        plan_note = "\nCurrent plan state:\n" + json.dumps(plan_state, ensure_ascii=False)
    digest_text = (
        "[AUTO-COMPACTED EARLIER STEPS — preserved to keep inference fast]\n"
        + "\n".join(digested[-24:])
        + plan_note
    )
    new_convo = [sys_msg]
    if first_user:
        new_convo.append(first_user)
    new_convo.append({"role": "user", "content": digest_text})
    new_convo.extend(keep_tail)
    return new_convo, True


def safe_session_id(sid):
    s = re.sub(r"[^a-zA-Z0-9_-]", "", str(sid or ""))
    return s[:48] or ("s-" + uuid.uuid4().hex[:10])


def list_saved_sessions():
    out = []
    for p in sorted(SESSIONS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            out.append({
                "id": d.get("id") or p.stem,
                "title": d.get("title") or "Untitled",
                "updated_at": d.get("updated_at") or p.stat().st_mtime,
                "message_count": len(d.get("messages") or []),
                "workspace": d.get("workspace") or DEFAULT_WORKSPACE,
            })
        except Exception:
            continue
    return out[:60]


class SessionState:
    def __init__(self):
        self.lock = threading.Lock()
        self.agent_lock = threading.Lock()
        self.runs = {}
        self.run_order = []
        self.last_run_id = None
        self.bg_tasks = {}
        self._load_last_run()

    def _load_last_run(self):
        try:
            if not LAST_RUN_FILE.is_file():
                return
            data = json.loads(LAST_RUN_FILE.read_text(encoding="utf-8"))
            rid = data.get("run_id")
            if not rid:
                return
            events = data.get("events") or []
            status = data.get("status") or "done"
            if status in ("running", "queued"):
                status = "error"
                events.append({
                    "type": "error",
                    "message": "Server restarted while run was active.",
                    "idx": (events[-1]["idx"] + 1) if events else 0,
                })
            self.runs[rid] = {
                "run_id": rid,
                "status": status,
                "done": True,
                "workspace": data.get("workspace") or DEFAULT_WORKSPACE,
                "approval": data.get("approval") or "auto",
                "max_steps": int(data.get("max_steps") or 0),
                "messages": data.get("messages") or [],
                "events": events,
                "cond": threading.Condition(),
                "cancel": threading.Event(),
                "proc": None,
                "approvals": {},
                "inbox": [],
                "plan": data.get("plan"),
                "started_at": data.get("started_at") or time.time(),
                "finished_at": data.get("finished_at") or time.time(),
                "final_reply": data.get("final_reply") or "",
                "last_persist": time.time(),
                "client_ip": data.get("client_ip") or "",
            }
            self.run_order.append(rid)
            self.last_run_id = rid
        except Exception as e:
            log_event(f"WARN failed loading {LAST_RUN_FILE}: {e}")

    def _persist_run_locked(self, run, force=False):
        now = time.time()
        if not force and (now - run.get("last_persist", 0.0)) < 2.0:
            return
        if run["run_id"] != self.last_run_id:
            return
        run["last_persist"] = now
        snapshot = {
            "run_id": run["run_id"],
            "status": run["status"],
            "done": run["done"],
            "workspace": run["workspace"],
            "approval": run["approval"],
            "max_steps": run["max_steps"],
            "messages": run["messages"][-40:],
            "events": [
                ({**ev, "output": str(ev["output"])[:1800] + "\n… [truncated in snapshot]"}
                 if ev.get("type") == "tool_result" and len(str(ev.get("output") or "")) > 2000 else ev)
                for ev in _compact_events(list(run["events"]))[-220:]
            ],
            "plan": run.get("plan"),
            "started_at": run["started_at"],
            "finished_at": run.get("finished_at"),
            "final_reply": run.get("final_reply") or "",
            "client_ip": run.get("client_ip") or "",
        }
        tmp = LAST_RUN_FILE.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, LAST_RUN_FILE)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    def start_run(self, run_id, workspace=DEFAULT_WORKSPACE, approval="auto", max_steps=0, messages=None, client_ip=""):
        with self.lock:
            run = {
                "run_id": run_id,
                "status": "queued",
                "done": False,
                "workspace": workspace,
                "approval": approval,
                "max_steps": max_steps,
                "messages": list(messages or []),
                "events": [],
                "cond": threading.Condition(),
                "cancel": threading.Event(),
                "proc": None,
                "approvals": {},
                "inbox": [],
                "plan": None,
                "started_at": time.time(),
                "finished_at": None,
                "final_reply": "",
                "last_persist": 0.0,
                "client_ip": client_ip,
            }
            self.runs[run_id] = run
            self.run_order.append(run_id)
            self.last_run_id = run_id
            while len(self.run_order) > MAX_KEPT_RUNS:
                old_id = self.run_order[0]
                old = self.runs.get(old_id)
                if old and not old["done"]:
                    break
                self.run_order.pop(0)
                if old_id != self.last_run_id:
                    self.runs.pop(old_id, None)
            self._persist_run_locked(run, force=True)
            return run

    def emit(self, run_id, ev, persist=False):
        with self.lock:
            run = self.runs.get(run_id)
            if not run:
                return
            if ev.get("type") == "plan":
                run["plan"] = ev.get("plan")
            payload = dict(ev)
            payload["idx"] = len(run["events"])
            run["events"].append(payload)
            cond = run["cond"]
            if ev.get("type") in ("run_start", "step_end", "tool_pending", "tool_running", "tool_result", "subagent", "plan", "team_update", "compact", "steer", "steer_applied", "done", "error"):
                persist = True
            self._persist_run_locked(run, force=persist)
        with cond:
            cond.notify_all()

    def set_status(self, run_id, status):
        with self.lock:
            run = self.runs.get(run_id)
            if run:
                run["status"] = status
                self._persist_run_locked(run, force=True)

    def get_plan(self, run_id):
        with self.lock:
            run = self.runs.get(run_id)
            return run.get("plan") if run else None

    def steer(self, run_id, message):
        msg = str(message or "").strip()
        if not msg:
            return False, "empty message"
        with self.lock:
            run = self.runs.get(run_id) if run_id else self.runs.get(self.last_run_id)
            if not run or run["done"]:
                return False, "no active run"
            target_id = run["run_id"]
            steer_id = "st-" + uuid.uuid4().hex[:6]
            run.setdefault("inbox", []).append({"id": steer_id, "text": msg, "ts": time.time()})
        self.emit(target_id, {"type": "steer", "id": steer_id, "text": msg, "status": "queued"}, persist=True)
        log_event(f"STEER {target_id} queued id={steer_id} msg={msg[:100]!r}")
        return True, target_id

    def drain_inbox(self, run_id):
        with self.lock:
            run = self.runs.get(run_id)
            if not run:
                return []
            items = list(run.get("inbox") or [])
            run["inbox"] = []
            return items

    def set_final_reply(self, run_id, text):
        with self.lock:
            run = self.runs.get(run_id)
            if run:
                run["final_reply"] = text

    def finish_run(self, run_id, status="done"):
        with self.lock:
            run = self.runs.get(run_id)
            if not run:
                return
            run["status"] = status
            run["done"] = True
            run["finished_at"] = time.time()
            run["proc"] = None
            cond = run["cond"]
            self._persist_run_locked(run, force=True)
        with cond:
            cond.notify_all()

    def get_run(self, run_id=None):
        with self.lock:
            rid = run_id or self.last_run_id
            return self.runs.get(rid) if rid else None

    def active_summary(self, run_id=None):
        with self.lock:
            rid = run_id or self.last_run_id
            run = self.runs.get(rid) if rid else None
            if not run:
                return {"run_id": None, "status": "none", "done": True, "event_count": 0}
            return {
                "run_id": run["run_id"],
                "status": run["status"],
                "done": run["done"],
                "event_count": len(run["events"]),
                "last_idx": (run["events"][-1]["idx"] if run["events"] else -1),
                "workspace": run["workspace"],
                "approval": run["approval"],
                "max_steps": run["max_steps"],
                "messages": run["messages"],
                "plan": run.get("plan"),
                "final_reply": run.get("final_reply") or "",
                "started_at": run["started_at"],
                "finished_at": run.get("finished_at"),
            }

    def clear_last_run(self):
        with self.lock:
            rid = self.last_run_id
            run = self.runs.get(rid) if rid else None
            if run and not run["done"]:
                return False
            self.last_run_id = None
        try:
            LAST_RUN_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        return True

    def get_events_since(self, run_id, since_idx):
        with self.lock:
            run = self.runs.get(run_id)
            if not run:
                return None, True
            evs = [e for e in run["events"] if e.get("idx", 0) >= since_idx]
            return evs, run["done"]

    def set_proc(self, run_id, proc):
        with self.lock:
            if run_id in self.runs:
                self.runs[run_id]["proc"] = proc

    def register_approval(self, run_id, call_id):
        ev = threading.Event()
        holder = {"allow": False}
        with self.lock:
            run = self.runs.get(run_id)
            if not run or run["done"]:
                ev.set()
                return ev, holder
            run["approvals"][call_id] = (ev, holder)
        return ev, holder

    def resolve_approval(self, run_id, call_id, allow):
        with self.lock:
            run = self.runs.get(run_id)
            if not run:
                return False
            item = run["approvals"].pop(call_id, None)
            if not item:
                return False
            ev, holder = item
            holder["allow"] = bool(allow)
            ev.set()
            return True

    def cancel(self, run_id=None):
        with self.lock:
            if run_id:
                r = self.runs.get(run_id)
                targets = [r] if (r and not r["done"]) else []
            else:
                targets = [r for r in self.runs.values() if not r["done"]]
            for r in targets:
                r["cancel"].set()
                proc = r.get("proc")
                if proc and proc.poll() is None:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    except Exception:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                for ev, holder in list(r["approvals"].values()):
                    holder["allow"] = False
                    ev.set()
                r["approvals"].clear()
        if targets or not run_id:
            try:
                creq = urllib.request.Request(UPSTREAM + "/v1/cancel", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
                urllib.request.urlopen(creq, timeout=2).close()
            except Exception:
                pass
        return bool(targets)

    def has_active_run(self):
        with self.lock:
            return any(not r["done"] for r in self.runs.values())

    def spawn_bg(self, cmd, label, cwd):
        tid = "bg-" + uuid.uuid4().hex[:6]
        log_path = BG_LOG_DIR / f"{tid}.log"
        lf = open(log_path, "w", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(
            ["bash", "-lc", cmd],
            cwd=str(cwd),
            stdout=lf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        info = {
            "id": tid,
            "label": label or cmd[:40],
            "cmd": cmd,
            "cwd": str(cwd),
            "proc": proc,
            "log": str(log_path),
            "started": time.time(),
        }
        with self.lock:
            self.bg_tasks[tid] = info
        return info

    def list_bg(self):
        out = []
        with self.lock:
            items = list(self.bg_tasks.values())
        for t in items:
            rc = t["proc"].poll()
            out.append({
                "id": t["id"],
                "label": t["label"],
                "cmd": t["cmd"],
                "status": "running" if rc is None else f"exited({rc})",
                "pid": t["proc"].pid,
                "elapsed_s": round(time.time() - t["started"], 1),
                "log": t["log"],
            })
        return out

    def get_bg_log(self, tid, limit=4000):
        with self.lock:
            t = self.bg_tasks.get(tid)
        if not t:
            return None
        try:
            return Path(t["log"]).read_text(encoding="utf-8", errors="replace")[-limit:]
        except Exception as e:
            return f"(log error: {e})"

    def kill_bg(self, tid):
        with self.lock:
            t = self.bg_tasks.get(tid)
        if not t:
            return False, f"Task not found: {tid}"
        if t["proc"].poll() is None:
            try:
                os.killpg(os.getpgid(t["proc"].pid), signal.SIGTERM)
                time.sleep(0.3)
                if t["proc"].poll() is None:
                    os.killpg(os.getpgid(t["proc"].pid), signal.SIGKILL)
            except Exception:
                try:
                    t["proc"].kill()
                except Exception:
                    pass
            return True, f"Killed background task {tid} (pid {t['proc'].pid})"
        return True, f"Task {tid} already exited ({t['proc'].returncode})"


SESSIONS = SessionState()


def resolve_path(workspace, raw):
    raw = (raw or ".").strip()
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = Path(workspace) / p
    return p.resolve()


def truncate(text, limit=MAX_TOOL_OUTPUT):
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head - 60
    return text[:head] + f"\n... [truncated {len(text) - limit} chars] ...\n" + text[-tail:]


def is_dangerous(cmd):
    return any(re.search(pat, cmd, re.IGNORECASE) for pat in DANGEROUS_PATTERNS)


def _lenient_json_parse(raw):
    s = raw.strip()
    s = re.sub(r"^```(?:json|tool_call)?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*```$", "", s)
    try:
        return json.loads(s)
    except Exception:
        pass
    try:
        return json.loads(re.sub(r",\s*([}\]])", r"\1", s), strict=False)
    except Exception:
        pass
    i, j = s.find("{"), s.rfind("}")
    if i != -1 and j > i:
        sub = re.sub(r",\s*([}\]])", r"\1", s[i:j + 1])
        try:
            return json.loads(sub, strict=False)
        except Exception:
            pass
    return None


def _parse_qwen_xml_call(block):
    fm = re.search(r"<function\s*=\s*([a-zA-Z0-9_.-]+)\s*>(.*?)</function>", block, re.DOTALL)
    if not fm:
        return None
    name = fm.group(1).strip()
    body = fm.group(2)
    args = {}
    for pm in re.finditer(r"<parameter\s*=\s*([a-zA-Z0-9_.-]+)\s*>(.*?)</parameter>", body, re.DOTALL):
        k = pm.group(1).strip()
        v = pm.group(2)
        if v.startswith("\n"):
            v = v[1:]
        if v.endswith("\n"):
            v = v[:-1]
        v = html_mod.unescape(v)
        sv = v.strip()
        if sv.startswith(("{", "[")) or sv in ("true", "false", "null"):
            try:
                args[k] = json.loads(sv)
                continue
            except Exception:
                pass
        args[k] = v
    return name, args


def parse_tool_calls(text):
    calls = []
    for m in re.finditer(r"<tool_call>(.*?)</tool_call>", text, re.DOTALL | re.IGNORECASE):
        inner = m.group(1).strip()
        if "<function=" in inner:
            parsed = _parse_qwen_xml_call(inner)
            if parsed:
                calls.append(parsed)
                continue
        obj = _lenient_json_parse(inner)
        if isinstance(obj, dict):
            name = obj.get("name") or obj.get("tool")
            args = obj.get("args") if isinstance(obj.get("args"), dict) else (obj.get("arguments") if isinstance(obj.get("arguments"), dict) else {})
            if isinstance(args, str):
                args = _lenient_json_parse(args) or {}
            if not args:
                args = {k: v for k, v in obj.items() if k not in ("name", "tool", "args", "arguments")}
            if isinstance(name, str) and name.strip():
                calls.append((name.strip(), args if isinstance(args, dict) else {}))
    if calls:
        return calls

    for m in re.finditer(r"```tool_call\s*(.*?)```", text, re.DOTALL | re.IGNORECASE):
        obj = _lenient_json_parse(m.group(1))
        if isinstance(obj, dict):
            name = obj.get("name") or obj.get("tool")
            args = obj.get("args") if isinstance(obj.get("args"), dict) else (obj.get("arguments") if isinstance(obj.get("arguments"), dict) else {})
            if isinstance(name, str) and name.strip():
                calls.append((name.strip(), args if isinstance(args, dict) else {}))
    if calls:
        return calls

    for m in re.finditer(r"(<function\s*=\s*[a-zA-Z0-9_.-]+\s*>.*?</function>)", text, re.DOTALL):
        parsed = _parse_qwen_xml_call(m.group(1))
        if parsed:
            calls.append(parsed)
    return calls


def strip_tool_blocks(text):
    t = re.sub(r"<tool_call>.*?(?:</tool_call>|$)", "", text, flags=re.DOTALL | re.IGNORECASE)
    t = re.sub(r"```tool_call.*?(?:```|$)", "", t, flags=re.DOTALL | re.IGNORECASE)
    t = re.sub(r"<function\s*=.*?(?:</function>|$)", "", t, flags=re.DOTALL)
    return t.strip()


def exec_tool(name, args, workspace, run_id, cancel_ev, emit_fn=None):
    try:
        if name == "update_plan":
            goal = str(args.get("goal") or "").strip()
            steps = args.get("steps") or []
            if isinstance(steps, str):
                steps = _lenient_json_parse(steps) or []
            clean_steps = []
            for s in steps[:25]:
                if isinstance(s, dict):
                    st = str(s.get("status") or "pending").lower()
                    if st not in ("pending", "in_progress", "done", "failed"):
                        st = "pending"
                    clean_steps.append({"title": str(s.get("title") or "").strip()[:140], "status": st})
                elif isinstance(s, str):
                    clean_steps.append({"title": s.strip()[:140], "status": "pending"})
            plan = {"goal": goal[:240], "steps": clean_steps, "updated_at": time.time()}
            if emit_fn:
                emit_fn({"type": "plan", "plan": plan})
            done_n = sum(1 for s in clean_steps if s["status"] == "done")
            return True, f"Plan updated ({done_n}/{len(clean_steps)} done): {goal}"

        if name == "memory_save":
            key = str(args.get("key") or "").strip()[:100]
            val = args.get("value")
            if not key:
                return False, "Missing 'key'"
            mem = load_memory()
            mem[key] = {"value": str(val)[:2000], "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
            save_memory(mem)
            return True, f"Saved memory key={key!r} ({len(mem)} total keys)"

        if name == "memory_recall":
            query = str(args.get("query") or "").strip().lower()
            mem = load_memory()
            if not mem:
                return True, "Memory is empty."
            hits = {k: v for k, v in mem.items() if not query or query in k.lower() or query in str(v).lower()}
            return True, truncate(json.dumps(hits, indent=2, ensure_ascii=False)) if hits else f"No memory matches for {query!r}"

        if name == "get_status":
            parts = []
            try:
                g = subprocess.check_output(
                    ["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu,power.draw,clocks.gr", "--format=csv,noheader"],
                    text=True, timeout=3,
                ).strip()
                parts.append(f"GPU: {g}")
            except Exception as e:
                parts.append(f"GPU: err ({e})")
            try:
                parts.append("Memory:\n" + subprocess.check_output(["free", "-h"], text=True, timeout=3).strip())
            except Exception:
                pass
            try:
                parts.append("Disk:\n" + subprocess.check_output(["df", "-h", workspace], text=True, timeout=3).strip())
            except Exception:
                pass
            try:
                ap = AUTOPERF_STATE_FILE.read_text(encoding="utf-8").strip() if AUTOPERF_STATE_FILE.is_file() else "unknown"
                parts.append(f"Auto-Perf: {ap}")
            except Exception:
                pass
            try:
                with urllib.request.urlopen(UPSTREAM + "/health", timeout=3) as r:
                    parts.append("LLM: " + r.read().decode())
            except Exception as e:
                parts.append(f"LLM: err ({e})")
            bg = SESSIONS.list_bg()
            if bg:
                parts.append("Background Tasks:\n" + json.dumps(bg, indent=2))
            return True, "\n".join(parts)

        if name == "list_dir":
            p = resolve_path(workspace, args.get("path", "."))
            if not p.exists():
                return False, f"Path does not exist: {p}"
            if not p.is_dir():
                return False, f"Not a directory: {p}"
            entries = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
            lines = [f"Directory: {p} ({len(entries)} items)"]
            for e in entries[:200]:
                try:
                    lines.append(f"  [DIR]  {e.name}/" if e.is_dir() else f"  [FILE] {e.name} ({e.stat().st_size:,} B)")
                except Exception:
                    lines.append(f"  [?]    {e.name}")
            return True, truncate("\n".join(lines))

        if name == "read_file":
            p = resolve_path(workspace, args.get("path", ""))
            if not p.is_file():
                return False, f"File not found: {p}"
            start = max(1, int(args.get("start_line") or 1))
            end = int(args.get("end_line") or (start + 250))
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            total = len(lines)
            out = [f"File: {p} (lines {start}-{min(end, total)} of {total})"]
            for i, line in enumerate(lines[start - 1:min(end, total)], start=start):
                out.append(f"{i:>4}: {line.rstrip()}")
            return True, truncate("\n".join(out))

        if name == "write_file":
            p = resolve_path(workspace, args.get("path", ""))
            content = args.get("content", "")
            if not isinstance(content, str):
                content = str(content)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
            return True, f"Wrote {len(content):,} chars to {p}"

        if name == "append_file":
            p = resolve_path(workspace, args.get("path", ""))
            content = args.get("content", "")
            if not isinstance(content, str):
                content = str(content)
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(content)
            return True, f"Appended {len(content):,} chars to {p}"

        if name == "edit_file":
            p = resolve_path(workspace, args.get("path", ""))
            if not p.is_file():
                return False, f"File not found: {p}"
            target = args.get("target", "")
            replacement = args.get("replacement", "")
            if not target:
                return False, "Missing 'target' text"
            txt = p.read_text(encoding="utf-8")
            count = txt.count(target)
            if count == 0:
                return False, f"Target text not found in {p}"
            p.write_text(txt.replace(target, replacement), encoding="utf-8")
            return True, f"Replaced {count} occurrence(s) in {p}"

        if name == "search_files":
            query = str(args.get("query", "")).strip()
            if not query:
                return False, "Missing 'query'"
            p = resolve_path(workspace, args.get("path", "."))
            if not p.exists():
                return False, f"Path does not exist: {p}"
            proc = subprocess.run(
                ["grep", "-rnI", "--max-count=5", "--exclude-dir=.git", "--exclude-dir=node_modules", query, str(p)],
                capture_output=True, text=True, timeout=15,
            )
            out = (proc.stdout or "").strip()
            return True, truncate(out) if out else f"No matches for {query!r} in {p}"

        if name == "run_command":
            cmd = str(args.get("cmd") or args.get("command") or "").strip()
            if not cmd:
                return False, "Missing 'cmd'"
            if is_dangerous(cmd):
                return False, f"BLOCKED dangerous command: {cmd}"
            if "127.0.0.1:3982/v1/chat/completions" in cmd or "localhost:3982/v1/chat/completions" in cmd:
                return False, "BLOCKED self-benchmark against active LLM port 3982 (wipes active KV cache). Run read-only /health or /slots instead."
            cwd = resolve_path(workspace, args.get("cwd", "."))
            if not cwd.is_dir():
                cwd = Path(workspace)
            timeout = min(600, max(5, int(args.get("timeout") or DEFAULT_CMD_TIMEOUT)))
            proc = subprocess.Popen(
                ["bash", "-lc", cmd],
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            SESSIONS.set_proc(run_id, proc)
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
                return False, f"Command timed out after {timeout}s"
            finally:
                SESSIONS.set_proc(run_id, None)
            if cancel_ev.is_set():
                return False, "Command cancelled"
            parts = [f"exit_code={proc.returncode} (cwd={cwd})"]
            if stdout.strip():
                parts.append("STDOUT:\n" + stdout.strip())
            if stderr.strip():
                parts.append("STDERR:\n" + stderr.strip())
            return proc.returncode == 0, truncate("\n".join(parts))

        if name == "spawn_background":
            cmd = str(args.get("cmd") or args.get("command") or "").strip()
            if not cmd:
                return False, "Missing 'cmd'"
            if is_dangerous(cmd):
                return False, f"BLOCKED dangerous command: {cmd}"
            cwd = resolve_path(workspace, args.get("cwd", "."))
            if not cwd.is_dir():
                cwd = Path(workspace)
            info = SESSIONS.spawn_bg(cmd, args.get("label", ""), cwd)
            return True, f"Spawned {info['id']} (pid {info['proc'].pid}) log={info['log']}"

        if name == "task_status":
            tid = str(args.get("task_id") or "").strip()
            tasks = SESSIONS.list_bg()
            if not tid:
                return True, json.dumps(tasks, indent=2) if tasks else "No background tasks."
            match = next((t for t in tasks if t["id"] == tid), None)
            if not match:
                return False, f"Task not found: {tid}"
            tail = SESSIONS.get_bg_log(tid, 3000) or ""
            return True, json.dumps(match, indent=2) + "\n--- LOG TAIL ---\n" + tail

        if name == "kill_task":
            tid = str(args.get("task_id") or "").strip()
            return SESSIONS.kill_bg(tid)

        if name == "web_fetch":
            url = str(args.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                return False, "URL must start with http:// or https://"
            req = urllib.request.Request(url, headers={"User-Agent": "Qwen4-Studio/3.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read(30000).decode("utf-8", errors="replace")
            return True, truncate(f"HTTP {r.status} from {url}\n{raw}")

        if name == "finish_task":
            summary = str(args.get("summary") or "").strip()
            evidence = str(args.get("evidence") or "").strip()
            plan = SESSIONS.get_plan(run_id)
            unfinished = []
            if plan and isinstance(plan.get("steps"), list):
                unfinished = [s.get("title", "?") for s in plan["steps"] if s.get("status") not in ("done", "skipped")]
            if unfinished:
                return False, "NOT COMPLETE — plan still has unfinished step(s): " + "; ".join(unfinished[:10]) + ". Keep executing with tools and update_plan until every step is done/skipped!"
            if not summary:
                return False, "finish_task requires a concise 'summary' and verified 'evidence'."
            return True, f"FINISH_ACCEPTED\nSummary: {summary}\nEvidence: {evidence or '(none provided)'}"

        if name == "delegate_subtask":
            goal = str(args.get("goal") or "").strip()
            role = str(args.get("role") or "Specialist Agent").strip()[:60]
            if not goal:
                return False, "Missing 'goal'"
            raw_ms = int(args.get("max_steps") or 0)
            sub_steps = 0 if raw_ms <= 0 else max(2, raw_ms)
            return run_subagent(goal, workspace, sub_steps, run_id, cancel_ev, emit_fn, role=role, depth=1)

        if name == "spawn_parallel_agents":
            tasks = args.get("tasks") or []
            if isinstance(tasks, str):
                tasks = _lenient_json_parse(tasks) or []
            if not isinstance(tasks, list) or not tasks:
                return False, "Missing 'tasks' list"
            team = []
            for idx, t in enumerate(tasks, start=1):
                role = str(t.get("role") or f"Agent {idx}").strip()[:60] if isinstance(t, dict) else f"Agent {idx}"
                goal = str(t.get("goal") or t).strip() if isinstance(t, dict) else str(t).strip()
                raw_ms = int(t.get("max_steps") or 0) if isinstance(t, dict) else 0
                if not goal:
                    continue
                team.append({"id": f"ag-{idx}", "role": role, "goal": goal, "max_steps": raw_ms, "status": "queued", "steps": 0, "tools": 0})
            if not team:
                return False, "No valid tasks provided in 'tasks'"
            if emit_fn:
                emit_fn({"type": "team_update", "agents": [dict(a) for a in team]})
            reports = [None] * len(team)
            from concurrent.futures import ThreadPoolExecutor

            def _run_one(i, item):
                if cancel_ev.is_set():
                    item["status"] = "cancelled"
                    if emit_fn:
                        emit_fn({"type": "team_update", "agents": [dict(a) for a in team]})
                    return f"### [{item['role']}] cancelled"
                item["status"] = "running"
                if emit_fn:
                    emit_fn({"type": "team_update", "agents": [dict(a) for a in team]})

                def _sub_emit(ev):
                    if ev.get("type") == "subagent" and ev.get("status") == "tool":
                        item["steps"] = max(item["steps"], int(ev.get("step") or 0))
                        if ev.get("tool") not in ("context compacted",):
                            item["tools"] += 1
                        if emit_fn:
                            emit_fn({"type": "team_update", "agents": [dict(a) for a in team]})
                    elif emit_fn:
                        emit_fn(ev)

                ok, rep = run_subagent(
                    item["goal"], workspace, item["max_steps"], run_id, cancel_ev, _sub_emit,
                    role=item["role"], depth=1,
                )
                item["status"] = "done" if ok else "error"
                if emit_fn:
                    emit_fn({"type": "team_update", "agents": [dict(a) for a in team]})
                return f"### [{item['role']}] ok={ok}\n{rep}"

            workers = min(len(team), AGENT_CONCURRENCY)
            if workers <= 1:
                for i, item in enumerate(team):
                    reports[i] = _run_one(i, item)
            else:
                with ThreadPoolExecutor(max_workers=workers) as ex:
                    futs = [ex.submit(_run_one, i, item) for i, item in enumerate(team)]
                    for i, fut in enumerate(futs):
                        reports[i] = fut.result()
            return True, truncate("\n\n".join(r for r in reports if r), limit=MAX_TOOL_OUTPUT * 2)

        return False, f"Unknown tool: {name}"
    except Exception as e:
        return False, f"Tool error ({name}): {type(e).__name__}: {e}"


def stream_llm(messages, max_tokens, effort, on_delta, cancel_ev, params=None):
    payload = {
        "model": MODEL_ALIAS,
        "messages": messages,
        "max_tokens": max_tokens,
        "reasoning_effort": effort,
        "stream": True,
    }
    if params:
        for k in ("temperature", "top_p", "repeat_penalty", "frequency_penalty", "presence_penalty"):
            if params.get(k) is not None:
                payload[k] = params[k]
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        UPSTREAM + "/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "X-Priority": "interactive"},
        method="POST",
    )
    content = []
    reasoning = []
    timings = {}
    with urllib.request.urlopen(req, timeout=600) as r:
        while not cancel_ev.is_set():
            raw = r.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except Exception:
                continue
            if obj.get("error"):
                raise RuntimeError(obj["error"])
            if obj.get("timings"):
                timings = obj["timings"]
            delta = (obj.get("choices") or [{}])[0].get("delta") or {}
            if delta.get("reasoning_content"):
                t = delta["reasoning_content"]
                reasoning.append(t)
                on_delta("reasoning", t)
            if delta.get("content"):
                t = delta["content"]
                content.append(t)
                on_delta("content", t)
    return "".join(content), "".join(reasoning), timings


def verify_completion(last_user, candidate_reply, plan_state, recent_results, cancel_ev, params=None):
    """Independent fast QA critic checking whether the user's goal is truly complete."""
    plan_txt = "none"
    if plan_state and isinstance(plan_state.get("steps"), list):
        plan_txt = "\n".join(f"- [{s.get('status')}] {s.get('title')}" for s in plan_state["steps"])
    ev_txt = "\n".join(recent_results[-8:]) if recent_results else "(no tool calls executed)"
    prompt = (
        f"USER GOAL:\n{last_user[:1200]}\n\n"
        f"PLAN STATUS:\n{plan_txt}\n\n"
        f"RECENT TOOL RESULTS:\n{ev_txt[:5500]}\n\n"
        f"AGENT PROPOSED STOP MESSAGE:\n{candidate_reply[:2000]}\n\n"
        "Is the user's ENTIRE goal genuinely completed and verified by the tool results above? "
        "If ALL plan steps are done/skipped and the real tool results answer the goal, answer EXACTLY: VERDICT: COMPLETE\n"
        "Only if the agent skipped real work, only announced plans, or left a real gap, answer EXACTLY: VERDICT: CONTINUE | <exact next action>."
    )
    try:
        verdict_txt, _, _ = stream_llm(
            [
                {"role": "system", "content": VERIFIER_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            220, "off", lambda _k, _t: None, cancel_ev, params={"temperature": 0.1},
        )
    except Exception:
        return True, ""
    if re.search(r"VERDICT\s*:\s*CONTINUE\b", verdict_txt, re.I):
        m = re.search(r"VERDICT\s*:\s*CONTINUE\s*\|?\s*(.*)", verdict_txt, re.I)
        return False, (m.group(1).strip() if m else verdict_txt.strip())
    return True, ""


def pending_plan_titles(run_id):
    plan = SESSIONS.get_plan(run_id)
    if not plan or not isinstance(plan.get("steps"), list):
        return []
    return [str(s.get("title", "step")) for s in plan["steps"] if s.get("status") not in ("done", "skipped")]


def run_subagent(goal, workspace, max_steps, run_id, cancel_ev, emit_fn, role="Specialist Agent", depth=1):
    allow_delegate = depth < MAX_SUBAGENT_DEPTH
    delegate_note = ", delegate_subtask, spawn_parallel_agents" if allow_delegate else ""
    convo = [
        {"role": "system", "content": SUBAGENT_SYSTEM_PROMPT.format(role=role, workspace=workspace, depth=depth, delegate_note=delegate_note)},
        {"role": "user", "content": goal},
    ]
    sub_log = []
    if emit_fn:
        emit_fn({"type": "subagent", "status": "start", "role": role, "goal": goal})
    last_text = ""
    nudges = 0
    s = 0
    limit = None if max_steps <= 0 else max_steps
    while limit is None or s < limit:
        s += 1
        if cancel_ev.is_set():
            return False, f"{role} cancelled"
        convo, did_c = compact_convo(convo)
        if did_c and emit_fn:
            emit_fn({"type": "subagent", "status": "tool", "step": s, "role": role, "tool": "context compacted", "ok": True})
        text, _, _ = stream_llm(convo, 3072, "off", lambda _k, _t: None, cancel_ev)
        last_text = text
        calls = parse_tool_calls(text)
        if not calls:
            stripped = (text or "").strip()
            wants_more = (s == 1 and not sub_log) or bool(INTENT_TO_ACT_RE.search(stripped[-240:])) or stripped.endswith(":")
            if nudges < 3 and wants_more:
                nudges += 1
                convo.append({"role": "assistant", "content": text})
                convo.append({
                    "role": "user",
                    "content": 'Do NOT stop or just announce next steps. Execute the real tool right now using:\n<tool_call>\n{"name": "run_command", "args": {"cmd": "..."}}\n</tool_call>',
                })
                continue
            break
        nudges = 0
        results = []
        for tname, targs in calls:
            if tname == "finish_task":
                summary = strip_tool_blocks(str(targs.get("summary") or last_text))
                if emit_fn:
                    emit_fn({"type": "subagent", "status": "done", "role": role, "goal": goal})
                return True, f"[{role}] report ({len(sub_log)} tool calls):\n" + ("\n".join(sub_log) + "\n\n" if sub_log else "") + summary
            if not allow_delegate and tname in ("delegate_subtask", "spawn_parallel_agents"):
                results.append((tname, False, f"Max sub-agent depth ({MAX_SUBAGENT_DEPTH}) reached"))
                continue
            ok, out = exec_tool(tname, targs, workspace, run_id, cancel_ev, emit_fn=emit_fn if allow_delegate else None)
            sub_log.append(f"[{tname}] ok={ok}: {out[:180]}")
            if emit_fn:
                emit_fn({"type": "subagent", "status": "tool", "step": s, "role": role, "tool": tname, "ok": ok})
            results.append((tname, ok, out))
        convo.append({"role": "assistant", "content": text})
        joined = "\n\n".join(f'<tool_result name="{n}" ok="{str(ok).lower()}">\n{o}\n</tool_result>' for n, ok, o in results)
        convo.append({"role": "user", "content": joined + "\nContinue autonomously until your subtask is genuinely verified, then return your evidence-backed report."})
    summary = strip_tool_blocks(last_text) or last_text
    if emit_fn:
        emit_fn({"type": "subagent", "status": "done", "role": role, "goal": goal})
    return True, f"[{role}] report ({len(sub_log)} tool calls):\n" + ("\n".join(sub_log) + "\n\n" if sub_log else "") + summary


HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="theme-color" content="#05080f">
<title>Qwen 4 Studio v4.0 · Autonomous Orchestrator</title>
<style>
  /* ── STRICT TYPOGRAPHY: 3 families + EXACTLY 4 font sizes ── */
  :root {
    --font-display: "Space Grotesk", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    --font-sans: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    --font-mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, monospace;
    --fs-xs: 11px;   /* pills, badges, captions, hints */
    --fs-sm: 13px;   /* controls, buttons, code, tool cards, sidebar */
    --fs-md: 16px;   /* body prose, bubbles, composer (prevents iOS zoom) */
    --fs-lg: 24px;   /* hero & major headings */

    /* ── LAYERED GLASS & AMBIENT PALETTE ── */
    --bg: #05080f;
    --glass-1: rgba(10, 16, 28, 0.54);
    --glass-2: rgba(17, 26, 44, 0.48);
    --glass-3: rgba(24, 36, 60, 0.62);
    --glass-hover: rgba(34, 50, 82, 0.66);
    --glass-edge: rgba(255, 255, 255, 0.11);
    --glass-edge-strong: rgba(255, 255, 255, 0.20);
    --glass-spec: inset 0 1px 0 rgba(255, 255, 255, 0.11);
    --glass-spec-soft: inset 0 1px 0 rgba(255, 255, 255, 0.07);
    --elev-1: 0 6px 24px rgba(0, 0, 0, 0.30);
    --elev-2: 0 12px 38px rgba(0, 0, 0, 0.42);
    --elev-3: 0 18px 54px rgba(0, 0, 0, 0.54);

    --user: linear-gradient(135deg, rgba(37, 99, 235, 0.88), rgba(56, 120, 248, 0.78));
    --user-solid: #2563eb;
    --border: rgba(186, 210, 245, 0.14);
    --border-strong: rgba(186, 210, 245, 0.26);
    --text: #f1f5f9;
    --text-soft: #d5dfec;
    --muted: #93a6c0;
    --accent: #38bdf8;
    --ok: #22c55e;
    --warn: #f59e0b;
    --bad: #ef4444;
    --purple: #a78bfa;
    --col-max: 880px;
    --radius-lg: 18px;
    --radius-md: 13px;
  }

  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body {
    margin: 0; padding: 0; width: 100%; max-width: 100vw;
    height: 100%; height: 100dvh;
    background: var(--bg); color: var(--text);
    font-family: var(--font-sans);
    font-size: var(--fs-md);
    overflow: hidden; overflow-x: hidden;
    -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
  }
  *::-webkit-scrollbar { width: 6px; height: 6px; }
  *::-webkit-scrollbar-track { background: transparent; }
  *::-webkit-scrollbar-thumb { background: rgba(186,210,245,0.22); border-radius: 999px; }
  *::-webkit-scrollbar-thumb:hover { background: rgba(186,210,245,0.38); }

  /* ── AMBIENT LIGHT ORBS (Layer 1) ── */
  .ambient-layer {
    position: fixed; inset: 0; pointer-events: none; z-index: 0; overflow: hidden;
    background: radial-gradient(ellipse 100% 70% at 50% 0%, rgba(15, 29, 54, 0.65), transparent 70%);
  }
  .orb {
    position: absolute; border-radius: 50%; filter: blur(78px); opacity: 0.72;
    will-change: transform, opacity;
  }
  .orb-a {
    width: min(56vw, 680px); height: min(56vw, 680px);
    top: -18%; right: -12%;
    background: radial-gradient(circle, rgba(56, 189, 248, 0.34), rgba(14, 165, 233, 0.08) 55%, transparent 72%);
    animation: driftA 20s ease-in-out infinite alternate;
  }
  .orb-b {
    width: min(52vw, 640px); height: min(52vw, 640px);
    bottom: -20%; left: -14%;
    background: radial-gradient(circle, rgba(139, 92, 246, 0.30), rgba(99, 102, 241, 0.08) 55%, transparent 72%);
    animation: driftB 24s ease-in-out infinite alternate;
  }
  .orb-c {
    width: min(40vw, 480px); height: min(40vw, 480px);
    top: 36%; left: 42%; transform: translate(-50%, -50%);
    background: radial-gradient(circle, rgba(16, 185, 129, 0.16), rgba(56, 189, 248, 0.06) 55%, transparent 74%);
    animation: pulseC 16s ease-in-out infinite alternate;
  }
  @keyframes driftA { 0% { transform: translate(0, 0) scale(1); } 100% { transform: translate(-6vw, 8vh) scale(1.12); } }
  @keyframes driftB { 0% { transform: translate(0, 0) scale(1); } 100% { transform: translate(8vw, -7vh) scale(1.09); } }
  @keyframes pulseC { 0% { transform: translate(-50%, -50%) scale(0.92); opacity: 0.45; } 100% { transform: translate(-46%, -54%) scale(1.15); opacity: 0.78; } }

  /* ── 8 GRID LINES OVERLAY (Layer 2: 8 vertical × 8 horizontal hairlines) ── */
  .grid-layer {
    position: fixed; inset: 0; pointer-events: none; z-index: 1;
    background-image:
      linear-gradient(to right, rgba(203, 224, 255, 0.085) 1px, transparent 1px),
      linear-gradient(to bottom, rgba(203, 224, 255, 0.075) 1px, transparent 1px);
    background-size: 12.5% 12.5%;
    background-position: 0 0;
    -webkit-mask-image: radial-gradient(ellipse 96% 90% at 50% 46%, #000 32%, rgba(0,0,0,0.42) 72%, transparent 100%);
    mask-image: radial-gradient(ellipse 96% 90% at 50% 46%, #000 32%, rgba(0,0,0,0.42) 72%, transparent 100%);
  }
  @media (prefers-reduced-motion: reduce) {
    .orb { animation: none !important; }
  }

  /* ── SHELL & GLASS SIDEBAR (Layer 3) ── */
  .shell {
    display: flex; height: 100dvh; width: 100%; max-width: 100vw;
    position: relative; overflow: hidden;
  }
  .sidebar {
    width: 274px;
    background: var(--glass-1);
    backdrop-filter: blur(24px) saturate(155%);
    -webkit-backdrop-filter: blur(24px) saturate(155%);
    border-right: 1px solid var(--glass-edge);
    box-shadow: 6px 0 32px rgba(0, 0, 0, 0.28), var(--glass-spec-soft);
    display: flex; flex-direction: column; flex-shrink: 0; z-index: 10;
    padding-top: env(safe-area-inset-top);
    padding-bottom: env(safe-area-inset-bottom);
    padding-left: env(safe-area-inset-left);
  }
  .sb-hdr {
    padding: 13px 14px; display: flex; align-items: center; justify-content: space-between;
    border-bottom: 1px solid var(--border); gap: 8px;
  }
  .sb-title {
    font-family: var(--font-display); font-weight: 700; font-size: var(--fs-sm);
    display: flex; align-items: center; gap: 6px; letter-spacing: -0.015em;
  }
  .sb-list { flex: 1; overflow-y: auto; -webkit-overflow-scrolling: touch; padding: 10px 8px; display: flex; flex-direction: column; gap: 4px; }
  .sess-item {
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
    padding: 9px 11px; border-radius: 11px; cursor: pointer; font-size: var(--fs-sm);
    color: var(--muted); border: 1px solid transparent;
    transition: background .15s, color .15s, border-color .15s, box-shadow .15s;
  }
  .sess-item:hover { background: var(--glass-2); color: var(--text); border-color: var(--border); }
  .sess-item.active {
    background: linear-gradient(135deg, rgba(56,189,248,0.16), rgba(139,92,246,0.10));
    color: var(--text); border-color: rgba(56,189,248,0.34);
    box-shadow: var(--glass-spec-soft), 0 4px 14px rgba(56,189,248,0.08);
  }
  .sess-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
  .sess-del { background: transparent; border: none; color: var(--muted); font-size: var(--fs-md); cursor: pointer; padding: 2px 5px; border-radius: 6px; line-height: 1; }
  .sess-del:hover { color: var(--bad); background: rgba(239,68,68,0.12); }
  .sb-foot { padding: 11px 12px; border-top: 1px solid var(--border); font-size: var(--fs-xs); color: var(--muted); line-height: 1.5; }
  .sb-foot-btns { margin-top: 8px; display: flex; gap: 6px; }

  .main-wrap {
    flex: 1; display: flex; flex-direction: column; min-width: 0; max-width: 100%;
    height: 100dvh; overflow: hidden; position: relative; z-index: 2;
  }
  header {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 10px max(16px, env(safe-area-inset-right)) 10px max(16px, env(safe-area-inset-left));
    padding-top: max(10px, env(safe-area-inset-top));
    background: var(--glass-1);
    backdrop-filter: blur(24px) saturate(165%);
    -webkit-backdrop-filter: blur(24px) saturate(165%);
    border-bottom: 1px solid var(--glass-edge);
    box-shadow: var(--glass-spec-soft), 0 6px 26px rgba(0, 0, 0, 0.24);
    flex-shrink: 0;
  }
  .hdr-left { display: flex; align-items: center; gap: 9px; min-width: 0; flex: 1; }
  .brand { display: flex; flex-direction: column; min-width: 0; }
  .title {
    font-family: var(--font-display); font-size: var(--fs-md); font-weight: 700;
    display: flex; align-items: center; gap: 7px; white-space: nowrap; letter-spacing: -0.02em;
  }
  .ver {
    font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 700;
    padding: 2px 7px; border-radius: 999px;
    background: rgba(34,197,94,0.16); color: var(--ok);
    border: 1px solid rgba(34,197,94,0.36);
    box-shadow: var(--glass-spec-soft);
    letter-spacing: 0.02em; flex-shrink: 0;
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--warn); box-shadow: 0 0 10px var(--warn); flex-shrink: 0; }
  .dot.ok { background: var(--ok); box-shadow: 0 0 12px var(--ok); }
  .dot.err { background: var(--bad); box-shadow: 0 0 12px var(--bad); }
  .sub { font-size: var(--fs-xs); color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 1px; }
  .hdr-right { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
  .live-speed {
    font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 700; font-variant-numeric: tabular-nums;
    padding: 5px 10px; border-radius: 999px;
    background: rgba(56,189,248,0.14); color: var(--accent);
    border: 1px solid rgba(56,189,248,0.34);
    box-shadow: var(--glass-spec-soft), 0 0 16px rgba(56,189,248,0.12);
    white-space: nowrap;
  }
  .icon-btn {
    background: var(--glass-3); color: var(--text);
    border: 1px solid var(--glass-edge);
    box-shadow: var(--glass-spec-soft), 0 2px 10px rgba(0,0,0,0.2);
    backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
    border-radius: 10px; padding: 6px 10px; font-family: var(--font-sans);
    font-size: var(--fs-sm); font-weight: 600;
    cursor: pointer; white-space: nowrap; min-height: 32px;
    display: inline-flex; align-items: center; justify-content: center;
    transition: background .14s, border-color .14s, transform .08s;
  }
  .icon-btn:hover { background: var(--glass-hover); border-color: var(--glass-edge-strong); }
  .icon-btn:active { transform: scale(0.97); }
  .icon-btn.primary { background: var(--user); border-color: rgba(147,197,253,0.45); color: #fff; }
  .icon-btn.primary:hover { filter: brightness(1.08); }
  .mob-only { display: none; }

  .mode-bar {
    display: flex; align-items: center; gap: 8px;
    padding: 7px max(16px, env(safe-area-inset-right)) 7px max(16px, env(safe-area-inset-left));
    background: rgba(9, 14, 25, 0.42);
    backdrop-filter: blur(18px) saturate(145%);
    -webkit-backdrop-filter: blur(18px) saturate(145%);
    border-bottom: 1px solid var(--border);
    overflow-x: auto; -webkit-overflow-scrolling: touch; scrollbar-width: none;
    white-space: nowrap; flex-shrink: 0; font-size: var(--fs-sm);
  }
  .mode-bar::-webkit-scrollbar, .controls::-webkit-scrollbar { display: none; }
  .seg {
    display: inline-flex; background: rgba(5, 8, 16, 0.56);
    border: 1px solid var(--glass-edge); border-radius: 10px; padding: 2px; flex-shrink: 0;
    box-shadow: inset 0 1px 3px rgba(0,0,0,0.35);
  }
  .seg button {
    border: none; background: transparent; color: var(--muted); font-family: var(--font-sans);
    font-size: var(--fs-xs); font-weight: 700; padding: 5px 10px; border-radius: 8px; cursor: pointer;
    transition: background .14s, color .14s, box-shadow .14s;
  }
  .seg button.active { background: var(--accent); color: #041320; box-shadow: 0 2px 10px rgba(56,189,248,0.32); }
  .seg button.active.auto { background: var(--ok); color: #041d0c; box-shadow: 0 2px 10px rgba(34,197,94,0.30); }
  .pill-sel {
    background: var(--glass-3); color: var(--text);
    border: 1px solid var(--glass-edge);
    box-shadow: var(--glass-spec-soft);
    backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
    border-radius: 9px; padding: 4px 8px; font-family: var(--font-sans);
    font-size: var(--fs-xs); max-width: 175px; min-height: 29px;
    cursor: pointer; outline: none;
  }
  .pill-sel option { background: #0c1322; color: #f1f5f9; }
  .pill-sel:focus { border-color: var(--accent); }
  .hw-chip {
    margin-left: auto; font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--muted);
    display: flex; align-items: center; gap: 7px; font-variant-numeric: tabular-nums; flex-shrink: 0;
  }
  .pwr-badge {
    padding: 2px 7px; border-radius: 999px; font-size: var(--fs-xs); font-weight: 700;
    background: rgba(148,163,184,0.14); color: var(--muted); border: 1px solid var(--border);
    letter-spacing: 0.03em;
  }
  .pwr-badge.hot { background: rgba(245,158,11,0.18); color: #fcd34d; border-color: rgba(245,158,11,0.4); box-shadow: 0 0 12px rgba(245,158,11,0.18); }

  /* ── MAIN CONVERSATION STAGE ── */
  main {
    flex: 1; overflow-y: auto; overflow-x: hidden; -webkit-overflow-scrolling: touch;
    padding: 20px max(18px, env(safe-area-inset-right)) 26px max(18px, env(safe-area-inset-left));
    display: flex; flex-direction: column; gap: 14px;
    max-width: var(--col-max); width: 100%; margin: 0 auto;
    scroll-behavior: smooth;
  }
  .empty {
    margin: auto; text-align: center; padding: 28px 14px; max-width: 680px; width: 100%;
    display: flex; flex-direction: column; align-items: center;
  }
  .empty-kicker {
    font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 700;
    letter-spacing: 0.08em; text-transform: uppercase;
    color: var(--accent); background: rgba(56,189,248,0.12);
    border: 1px solid rgba(56,189,248,0.32);
    backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
    box-shadow: var(--glass-spec-soft), 0 0 22px rgba(56,189,248,0.14);
    padding: 5px 12px; border-radius: 999px; margin-bottom: 14px;
  }
  .empty h2 {
    font-family: var(--font-display); font-size: var(--fs-lg); font-weight: 700;
    margin: 0 0 10px; letter-spacing: -0.028em; line-height: 1.18;
    background: linear-gradient(135deg, #ffffff 15%, #93d8fc 60%, #c4b5fd 100%);
    -webkit-background-clip: text; background-clip: text; color: transparent;
  }
  .empty p { font-size: var(--fs-sm); color: var(--muted); margin: 0 0 24px; line-height: 1.62; max-width: 540px; }
  .chips { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 11px; width: 100%; }
  .chip {
    background: var(--glass-2);
    backdrop-filter: blur(18px) saturate(160%);
    -webkit-backdrop-filter: blur(18px) saturate(160%);
    color: var(--text); border: 1px solid var(--glass-edge); border-radius: 15px;
    padding: 13px 15px; font-family: var(--font-sans); font-size: var(--fs-sm); font-weight: 600;
    cursor: pointer; text-align: left; line-height: 1.4;
    box-shadow: var(--elev-1), var(--glass-spec);
    transition: transform .14s, border-color .15s, background .15s, box-shadow .15s;
  }
  .chip span { display: block; font-size: var(--fs-xs); font-weight: 400; color: var(--muted); margin-top: 3px; }
  .chip:hover {
    background: var(--glass-hover); border-color: rgba(56,189,248,0.45);
    transform: translateY(-2px); box-shadow: var(--elev-2), var(--glass-spec), 0 0 24px rgba(56,189,248,0.12);
  }
  .chip:active { transform: translateY(0); }

  /* ── LAYERED GLASS CARDS (Layer 4) ── */
  .plan-card {
    background: linear-gradient(155deg, rgba(22, 38, 66, 0.56), rgba(11, 20, 38, 0.54));
    backdrop-filter: blur(20px) saturate(170%); -webkit-backdrop-filter: blur(20px) saturate(170%);
    border: 1px solid rgba(56,189,248,0.34); border-radius: var(--radius-md);
    padding: 12px 14px; width: 100%;
    box-shadow: var(--elev-1), var(--glass-spec), 0 0 26px rgba(56,189,248,0.08);
  }
  .plan-hdr {
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
    font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 700;
    color: var(--accent); margin-bottom: 7px; letter-spacing: 0.03em;
  }
  .plan-hdr span:first-child { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .plan-step { display: flex; align-items: flex-start; gap: 7px; font-size: var(--fs-sm); padding: 3px 0; color: var(--text-soft); line-height: 1.45; }
  .plan-step.done { color: var(--muted); }
  .plan-step.done span { text-decoration: line-through; }
  .plan-step.in_progress { color: #93c5fd; font-weight: 700; }
  .plan-step.failed { color: #fca5a5; }

  .msg { display: flex; flex-direction: column; width: 100%; max-width: 100%; }
  .msg.user { align-self: flex-end; align-items: flex-end; }
  .msg.assistant { align-self: flex-start; align-items: flex-start; width: 100%; gap: 9px; }
  .bubble {
    padding: 13px 16px; border-radius: var(--radius-lg); line-height: 1.56;
    font-size: var(--fs-md); word-wrap: break-word; overflow-wrap: anywhere; white-space: pre-wrap;
    position: relative; max-width: 100%;
  }
  .msg.user .bubble {
    background: var(--user); color: #fff; border-bottom-right-radius: 5px;
    border: 1px solid rgba(191, 219, 254, 0.30);
    backdrop-filter: blur(18px) saturate(160%); -webkit-backdrop-filter: blur(18px) saturate(160%);
    max-width: min(82%, 640px);
    box-shadow: 0 8px 26px rgba(37,99,235,0.28), inset 0 1px 0 rgba(255,255,255,0.24);
  }
  .msg.assistant .bubble {
    background: var(--glass-2);
    backdrop-filter: blur(20px) saturate(165%); -webkit-backdrop-filter: blur(20px) saturate(165%);
    border: 1px solid var(--glass-edge); border-bottom-left-radius: 5px; width: 100%;
    box-shadow: var(--elev-1), var(--glass-spec);
    white-space: normal;
  }
  .bubble p { margin: 0 0 8px; }
  .bubble p:last-child { margin-bottom: 0; }
  .bubble h1,.bubble h2,.bubble h3 { font-family: var(--font-display); margin: 10px 0 5px; line-height: 1.28; letter-spacing: -0.02em; }
  .bubble h1 { font-size: var(--fs-lg); }
  .bubble h2 { font-size: var(--fs-md); color: #e2e8f0; }
  .bubble h3 { font-size: var(--fs-sm); color: var(--accent); text-transform: uppercase; letter-spacing: 0.04em; }
  .bubble pre {
    background: rgba(4, 7, 15, 0.72); border: 1px solid var(--glass-edge); border-radius: 11px;
    padding: 12px 13px; overflow-x: auto; -webkit-overflow-scrolling: touch;
    font-size: var(--fs-sm); line-height: 1.48; margin: 8px 0; white-space: pre;
    font-family: var(--font-mono); max-width: 100%;
    box-shadow: inset 0 1px 4px rgba(0,0,0,0.4);
  }
  .bubble code.inline {
    background: rgba(148,163,184,0.18); border: 1px solid rgba(255,255,255,0.08);
    padding: 1px 6px; border-radius: 6px; font-size: var(--fs-sm); font-family: var(--font-mono);
  }
  .bubble table {
    border-collapse: collapse; width: 100%; margin: 8px 0; font-size: var(--fs-sm);
    display: block; overflow-x: auto; -webkit-overflow-scrolling: touch; max-width: 100%;
  }
  .bubble th, .bubble td { border: 1px solid var(--border); padding: 6px 10px; text-align: left; }
  .bubble th { background: rgba(12, 20, 36, 0.72); color: var(--accent); font-weight: 700; }
  .code-wrap { position: relative; margin: 8px 0; max-width: 100%; }
  .code-wrap pre { margin: 0; padding-top: 32px; }
  .code-hdr {
    position: absolute; top: 0; left: 0; right: 0; display: flex; justify-content: space-between; align-items: center;
    padding: 5px 11px; font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--muted);
    background: rgba(14, 22, 40, 0.84); border-radius: 11px 11px 0 0; border-bottom: 1px solid var(--glass-edge);
  }
  .copy-btn { background: transparent; color: var(--accent); border: none; font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 700; cursor: pointer; padding: 2px 4px; }
  .step-hdr { display: flex; align-items: center; flex-wrap: wrap; gap: 7px; font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 700; color: var(--purple); margin-top: 2px; }
  .step-badge {
    background: rgba(167,139,250,0.14); border: 1px solid rgba(167,139,250,0.36);
    backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px);
    box-shadow: var(--glass-spec-soft); padding: 3px 10px; border-radius: 999px;
  }
  .prefill-note { color: var(--warn); font-family: var(--font-mono); font-size: var(--fs-xs); font-variant-numeric: tabular-nums; }
  .tool-card {
    width: 100%; max-width: 100%;
    background: rgba(9, 15, 28, 0.56);
    backdrop-filter: blur(18px) saturate(160%); -webkit-backdrop-filter: blur(18px) saturate(160%);
    border: 1px solid var(--glass-edge); border-radius: var(--radius-md);
    overflow: hidden; font-size: var(--fs-sm);
    box-shadow: var(--elev-1), var(--glass-spec-soft);
  }
  .tool-card.await { border-color: rgba(245,158,11,0.62); }
  .tool-card.ok { border-color: rgba(34,197,94,0.34); }
  .tool-card.err { border-color: rgba(239,68,68,0.46); }
  .tool-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 8px 12px; background: rgba(22, 34, 56, 0.52); cursor: pointer; }
  .tool-name { font-family: var(--font-mono); font-weight: 700; color: var(--accent); display: flex; align-items: center; gap: 6px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .tool-state { font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 700; padding: 2px 8px; border-radius: 999px; flex-shrink: 0; font-variant-numeric: tabular-nums; }
  .tool-state.run { background: rgba(56,189,248,0.16); color: var(--accent); }
  .tool-state.await { background: rgba(245,158,11,0.22); color: var(--warn); }
  .tool-state.ok { background: rgba(34,197,94,0.16); color: var(--ok); }
  .tool-state.err { background: rgba(239,68,68,0.18); color: var(--bad); }
  .tool-cmd { padding: 7px 12px; font-family: var(--font-mono); font-size: var(--fs-sm); color: #e2e8f0; background: rgba(4, 7, 15, 0.58); border-top: 1px solid var(--border); white-space: pre-wrap; word-break: break-word; overflow-x: auto; -webkit-overflow-scrolling: touch; }
  .tool-out { padding: 8px 12px; font-family: var(--font-mono); font-size: var(--fs-xs); color: #cbd5e1; background: rgba(3, 6, 12, 0.68); max-height: 260px; overflow: auto; -webkit-overflow-scrolling: touch; border-top: 1px solid var(--border); white-space: pre-wrap; word-break: break-word; }
  .approve-bar { display: flex; gap: 8px; padding: 9px 11px; border-top: 1px solid var(--border); background: rgba(245,158,11,0.10); }
  .approve-bar button { flex: 1; padding: 9px; min-height: 40px; border: none; border-radius: 10px; font-weight: 700; font-size: var(--fs-sm); cursor: pointer; }
  .btn-allow { background: var(--ok); color: #05200e; }
  .btn-deny { background: var(--bad); color: #fff; }
  .sub-note {
    font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--purple);
    padding: 6px 11px; border-left: 3px solid var(--purple);
    background: rgba(167,139,250,0.10); backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px);
    border-radius: 7px; width: 100%; line-height: 1.45;
  }
  .steer-note {
    font-size: var(--fs-sm); color: #fde68a; padding: 8px 12px;
    border-left: 3px solid var(--warn); background: rgba(245,158,11,0.12);
    backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
    border-radius: 9px; width: 100%; display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;
  }
  .steer-note.applied { border-left-color: var(--ok); background: rgba(34,197,94,0.12); color: #bbf7d0; }
  .steer-tag { font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 700; padding: 2px 7px; border-radius: 999px; background: rgba(245,158,11,0.22); color: var(--warn); flex-shrink: 0; }
  .steer-note.applied .steer-tag { background: rgba(34,197,94,0.22); color: var(--ok); }
  details.think {
    width: 100%; border: 1px solid var(--glass-edge); border-radius: 11px;
    background: rgba(10, 16, 30, 0.44);
    backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
    font-size: var(--fs-sm); color: var(--muted);
    box-shadow: var(--glass-spec-soft);
  }
  details.think summary { padding: 7px 12px; cursor: pointer; font-weight: 600; color: var(--accent); user-select: none; }
  details.think .think-body { padding: 0 12px 10px; white-space: pre-wrap; line-height: 1.5; overflow-wrap: anywhere; font-size: var(--fs-sm); }
  .stats { display: flex; flex-wrap: wrap; gap: 6px; font-family: var(--font-mono); font-size: var(--fs-xs); font-variant-numeric: tabular-nums; color: var(--muted); align-items: center; }
  .pill {
    padding: 3px 9px; border-radius: 999px;
    background: rgba(148,163,184,0.12); border: 1px solid var(--glass-edge);
    backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px);
  }
  .pill.fast { color: var(--ok); border-color: rgba(34,197,94,0.38); background: rgba(34,197,94,0.10); }
  .pill.warn { color: var(--warn); border-color: rgba(245,158,11,0.38); background: rgba(245,158,11,0.08); }

  /* ── FLOATING GLASS FOOTER & COMPOSER (Layer 5) ── */
  footer {
    border-top: 1px solid var(--glass-edge);
    background: var(--glass-1);
    backdrop-filter: blur(26px) saturate(170%); -webkit-backdrop-filter: blur(26px) saturate(170%);
    box-shadow: 0 -8px 30px rgba(0, 0, 0, 0.28), var(--glass-spec-soft);
    padding: 10px max(16px, env(safe-area-inset-right)) max(12px, env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
    flex-shrink: 0;
  }
  .foot-inner { max-width: var(--col-max); margin: 0 auto; width: 100%; }
  .controls {
    display: flex; gap: 9px; align-items: center; margin-bottom: 8px;
    font-size: var(--fs-xs); color: var(--muted);
    overflow-x: auto; -webkit-overflow-scrolling: touch; scrollbar-width: none; white-space: nowrap;
  }
  .controls label { display: inline-flex; align-items: center; gap: 5px; flex-shrink: 0; }
  .composer { display: flex; gap: 8px; align-items: flex-end; width: 100%; }
  textarea#input {
    flex: 1; min-width: 0;
    background: var(--glass-3); color: var(--text);
    backdrop-filter: blur(22px) saturate(175%); -webkit-backdrop-filter: blur(22px) saturate(175%);
    border: 1px solid var(--glass-edge-strong); border-radius: 15px;
    padding: 10px 14px; font-family: var(--font-sans); font-size: var(--fs-md); line-height: 1.38;
    resize: none; max-height: 150px; min-height: 44px; outline: none;
    box-shadow: var(--glass-spec-soft), inset 0 2px 6px rgba(0,0,0,0.22);
    transition: border-color .15s, box-shadow .15s;
  }
  textarea#input:focus { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(56,189,248,0.18), var(--glass-spec); }
  .send-btn {
    height: 44px; min-width: 74px; border: 1px solid rgba(191,219,254,0.34); border-radius: 14px;
    background: var(--user); color: #fff; font-family: var(--font-display);
    font-weight: 700; font-size: var(--fs-sm);
    cursor: pointer; flex-shrink: 0; padding: 0 15px;
    box-shadow: 0 6px 18px rgba(37,99,235,0.32), inset 0 1px 0 rgba(255,255,255,0.24);
    transition: transform .08s, filter .14s;
  }
  .send-btn:active { transform: scale(0.96); }
  .send-btn.stop { background: linear-gradient(135deg, rgba(239,68,68,0.92), rgba(220,38,38,0.88)); border-color: rgba(254,202,202,0.34); box-shadow: 0 6px 18px rgba(239,68,68,0.32); }
  .send-btn.steer { background: linear-gradient(135deg, rgba(245,158,11,0.94), rgba(217,119,6,0.90)); border-color: rgba(254,243,199,0.38); color: #1c1100; min-width: 66px; box-shadow: 0 6px 18px rgba(245,158,11,0.30); }
  .cursor { display: inline-block; width: 7px; height: 15px; background: var(--accent); margin-left: 2px; vertical-align: middle; border-radius: 2px; box-shadow: 0 0 10px var(--accent); animation: blink 1s infinite; }
  @keyframes blink { 0%,49%{opacity:1} 50%,100%{opacity:0} }

  /* ── DRAWERS & TOAST (Layer 5) ── */
  .drawer-bg { display: none; position: fixed; inset: 0; background: rgba(2,5,12,0.58); backdrop-filter: blur(5px); -webkit-backdrop-filter: blur(5px); z-index: 40; }
  .drawer-bg.open { display: block; }
  .drawer {
    position: fixed; top: 0; right: -440px; width: min(420px, 92vw); height: 100dvh;
    background: var(--glass-1);
    backdrop-filter: blur(28px) saturate(175%); -webkit-backdrop-filter: blur(28px) saturate(175%);
    border-left: 1px solid var(--glass-edge-strong); z-index: 50;
    display: flex; flex-direction: column; transition: right .22s cubic-bezier(.22,1,.36,1);
    box-shadow: -14px 0 46px rgba(0,0,0,0.48), var(--glass-spec-soft);
    padding-top: env(safe-area-inset-top); padding-bottom: env(safe-area-inset-bottom);
    padding-right: env(safe-area-inset-right);
  }
  .drawer.open { right: 0; }
  .drawer-hdr { font-family: var(--font-display); display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 13px 14px; border-bottom: 1px solid var(--border); font-weight: 700; font-size: var(--fs-md); }
  .drawer-body { flex: 1; overflow-y: auto; -webkit-overflow-scrolling: touch; padding: 11px 12px; display: flex; flex-direction: column; gap: 8px; }
  .file-row { padding: 9px 11px; border-radius: 11px; background: var(--glass-2); border: 1px solid var(--glass-edge); cursor: pointer; font-size: var(--fs-sm); display: flex; justify-content: space-between; gap: 8px; align-items: center; }
  .file-row:hover { background: var(--glass-hover); }
  .file-preview { background: rgba(4,7,15,0.70); border: 1px solid var(--glass-edge); border-radius: 11px; padding: 11px; font-family: var(--font-mono); font-size: var(--fs-xs); white-space: pre-wrap; overflow: auto; -webkit-overflow-scrolling: touch; max-height: 68vh; }
  .toast {
    position: fixed; bottom: max(96px, calc(env(safe-area-inset-bottom) + 88px)); left: 50%; transform: translateX(-50%);
    background: var(--glass-3); color: #f8fafc;
    backdrop-filter: blur(22px) saturate(180%); -webkit-backdrop-filter: blur(22px) saturate(180%);
    border: 1px solid rgba(56,189,248,0.45); border-radius: 999px;
    padding: 8px 16px; font-size: var(--fs-xs); font-weight: 700;
    z-index: 60; opacity: 0; pointer-events: none; transition: opacity .2s;
    box-shadow: var(--elev-3), var(--glass-spec); max-width: 90vw; text-align: center;
  }
  .toast.show { opacity: 1; }

  /* ── PARAMS PANEL + AGENT TEAM TREE + CONTINUE ── */
  .params-btn.on { border-color: rgba(56,189,248,0.50); color: var(--accent); background: rgba(56,189,248,0.14); }
  .params-panel {
    display: none; margin-bottom: 9px; padding: 12px 13px; border-radius: 14px;
    background: var(--glass-2);
    backdrop-filter: blur(26px) saturate(180%); -webkit-backdrop-filter: blur(26px) saturate(180%);
    border: 1px solid var(--glass-edge-strong);
    box-shadow: var(--elev-2), var(--glass-spec);
  }
  .params-panel.open { display: block; }
  .params-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px 12px; font-size: var(--fs-xs); color: var(--muted); }
  .param-item { display: flex; flex-direction: column; gap: 4px; }
  .param-item .p-lbl { display: flex; justify-content: space-between; align-items: center; font-weight: 600; color: var(--text-soft); }
  .param-item input[type="range"] { width: 100%; accent-color: var(--accent); cursor: pointer; }
  .param-toggle { flex-direction: row; align-items: center; justify-content: space-between; background: var(--glass-3); border: 1px solid var(--glass-edge); border-radius: 10px; padding: 7px 10px; cursor: pointer; }
  .param-toggle input { width: 16px; height: 16px; accent-color: var(--ok); cursor: pointer; }
  .param-sys { margin-top: 9px; width: 100%; background: var(--glass-3); color: var(--text); border: 1px solid var(--glass-edge); border-radius: 10px; padding: 8px 10px; font-size: var(--fs-sm); font-family: var(--font-sans); resize: vertical; min-height: 44px; outline: none; }
  .param-sys:focus { border-color: var(--accent); }
  .param-note { font-size: var(--fs-xs); color: var(--muted); margin-top: 6px; line-height: 1.4; }
  .team-card {
    background: linear-gradient(155deg, rgba(36, 28, 68, 0.56), rgba(14, 15, 34, 0.54));
    backdrop-filter: blur(20px) saturate(170%); -webkit-backdrop-filter: blur(20px) saturate(170%);
    border: 1px solid rgba(167,139,250,0.38); border-radius: var(--radius-md);
    padding: 11px 13px; width: 100%;
    box-shadow: var(--elev-1), var(--glass-spec), 0 0 24px rgba(167,139,250,0.08);
  }
  .team-hdr { display: flex; justify-content: space-between; align-items: center; font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 700; color: var(--purple); margin-bottom: 6px; }
  .team-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 4px 0; font-size: var(--fs-sm); border-top: 1px solid rgba(186,210,245,0.10); }
  .team-row:first-of-type { border-top: none; }
  .team-role { font-weight: 600; color: var(--text-soft); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
  .team-meta { font-family: var(--font-mono); font-size: var(--fs-xs); font-variant-numeric: tabular-nums; padding: 2px 8px; border-radius: 999px; flex-shrink: 0; }
  .team-meta.queued { background: rgba(148,163,184,0.14); color: var(--muted); }
  .team-meta.running { background: rgba(56,189,248,0.18); color: var(--accent); }
  .team-meta.done { background: rgba(34,197,94,0.18); color: var(--ok); }
  .team-meta.error, .team-meta.cancelled { background: rgba(239,68,68,0.18); color: var(--bad); }
  .cont-btn {
    background: rgba(56,189,248,0.16); color: var(--accent); border: 1px solid rgba(56,189,248,0.40);
    border-radius: 999px; padding: 3px 10px; font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 700; cursor: pointer;
  }
  .cont-btn:hover { background: rgba(56,189,248,0.26); }

  /* ── FLOATING JUMP-TO-LATEST & LIVE RUN HUD ── */
  .jump-btn {
    display: none; position: fixed; left: 50%; transform: translateX(-50%);
    bottom: max(124px, calc(env(safe-area-inset-bottom) + 118px));
    background: var(--glass-3); color: var(--accent);
    backdrop-filter: blur(22px) saturate(180%); -webkit-backdrop-filter: blur(22px) saturate(180%);
    border: 1px solid rgba(56,189,248,0.44); border-radius: 999px;
    padding: 6px 14px; font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 700;
    cursor: pointer; z-index: 35; box-shadow: var(--elev-2), var(--glass-spec);
  }
  .jump-btn.show { display: inline-flex; align-items: center; gap: 6px; }
  .live-hud {
    display: none; align-items: center; justify-content: space-between; gap: 8px;
    margin-bottom: 7px; padding: 6px 11px; border-radius: 10px;
    background: linear-gradient(90deg, rgba(56,189,248,0.12), rgba(167,139,250,0.10));
    border: 1px solid rgba(56,189,248,0.28);
    font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--text-soft);
    font-variant-numeric: tabular-nums;
  }
  .live-hud.show { display: flex; }
  .hud-pulse { width: 7px; height: 7px; border-radius: 50%; background: var(--accent); box-shadow: 0 0 10px var(--accent); animation: hudPulse 1.4s ease-in-out infinite; flex-shrink: 0; }
  @keyframes hudPulse { 0%,100%{opacity:1;transform:scale(1)} 50%{opacity:.45;transform:scale(.82)} }
  .bubble-actions { display: flex; justify-content: flex-end; gap: 6px; margin-top: 8px; padding-top: 6px; border-top: 1px solid rgba(186,210,245,0.08); }
  .bubble-act { background: transparent; color: var(--muted); border: 1px solid transparent; border-radius: 7px; padding: 2px 7px; font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 600; cursor: pointer; }
  .bubble-act:hover { color: var(--accent); border-color: var(--glass-edge); background: rgba(255,255,255,0.04); }
  .bubble blockquote { margin: 7px 0; padding: 5px 11px; border-left: 3px solid var(--accent); background: rgba(56,189,248,0.07); border-radius: 0 8px 8px 0; color: var(--text-soft); }
  .bubble ul, .bubble ol { margin: 6px 0; padding-left: 20px; }
  .bubble li { margin: 2px 0; }
  .bubble hr { border: none; border-top: 1px solid var(--glass-edge); margin: 10px 0; }
  .bubble a { color: var(--accent); text-decoration: none; border-bottom: 1px solid rgba(56,189,248,0.35); }
  .bubble a:hover { border-bottom-color: var(--accent); }
  .tool-top:hover { background: rgba(30, 46, 76, 0.62); }
  .tool-card.collapsed .tool-out { display: none !important; }
  .tool-chev { color: var(--muted); font-size: var(--fs-xs); margin-left: 4px; }
  .controls { -webkit-mask-image: linear-gradient(to right, #000 92%, transparent 100%); mask-image: linear-gradient(to right, #000 92%, transparent 100%); padding-right: 14px; }
  .grid-layer {
    background-image:
      radial-gradient(circle at 0 0, rgba(226, 238, 255, 0.24) 1px, transparent 1.6px),
      linear-gradient(to right, rgba(203, 224, 255, 0.085) 1px, transparent 1px),
      linear-gradient(to bottom, rgba(203, 224, 255, 0.075) 1px, transparent 1px);
  }

  /* ── RESPONSIVE BREAKPOINTS ── */
  @media (min-width: 1200px) {
    :root { --col-max: 920px; }
    main { padding-top: 26px; gap: 16px; }
    .bubble { padding: 15px 18px; }
    header { padding: 11px 22px; }
    .mode-bar { padding: 8px 22px; }
    footer { padding: 11px 22px max(14px, env(safe-area-inset-bottom)); }
  }
  @media (max-width: 860px) {
    .mob-only { display: inline-flex; }
    .sidebar {
      position: fixed; top: 0; left: 0; width: min(286px, 84vw); height: 100dvh;
      z-index: 55;
      transform: translateX(-105%);
      background: rgba(11, 17, 30, 0.90);
      backdrop-filter: blur(28px) saturate(175%); -webkit-backdrop-filter: blur(28px) saturate(175%);
      transition: transform .22s cubic-bezier(.22,1,.36,1);
      box-shadow: 14px 0 46px rgba(0,0,0,0.58), inset -1px 0 0 rgba(255,255,255,0.12);
      will-change: transform;
    }
    .sidebar.open { transform: translateX(0); }
    .hw-chip { display: none; }
    main { padding: 12px max(10px, env(safe-area-inset-right)) 18px max(10px, env(safe-area-inset-left)); gap: 10px; }
    .msg.user .bubble { max-width: 88%; }
  }
  @media (max-width: 640px) {
    header { padding: 8px max(10px, env(safe-area-inset-right)) 8px max(10px, env(safe-area-inset-left)); padding-top: max(8px, env(safe-area-inset-top)); gap: 6px; }
    .hdr-left { gap: 6px; overflow: hidden; }
    .title { gap: 5px; overflow: hidden; text-overflow: ellipsis; }
    .ver-full { display: none; }
    .hdr-right { gap: 4px; flex-shrink: 0; }
    .live-speed { padding: 4px 8px; }
    .icon-btn { padding: 5px 8px; min-height: 34px; border-radius: 9px; }
    .mode-bar { padding: 6px max(10px, env(safe-area-inset-right)) 6px max(10px, env(safe-area-inset-left)); gap: 6px; }
    .chips { grid-template-columns: 1fr; gap: 9px; }
    .empty { padding: 18px 6px; }
    .empty p { margin-bottom: 16px; }
    .bubble { padding: 11px 13px; border-radius: 15px; }
    footer { padding: 8px max(10px, env(safe-area-inset-right)) max(10px, env(safe-area-inset-bottom)) max(10px, env(safe-area-inset-left)); }
    .controls { gap: 6px; margin-bottom: 7px; }
    .pill-sel { padding: 4px 6px; min-height: 30px; }
    .composer { gap: 6px; }
    textarea#input { padding: 10px 12px; border-radius: 13px; min-height: 44px; }
    .send-btn { min-width: 58px; padding: 0 11px; height: 44px; border-radius: 12px; }
    .send-btn.steer { min-width: 52px; padding: 0 9px; }
    .title-extra { display: none; }
  }
  @media (max-width: 440px) {
    .ver { display: none; }
    .hdr-btn-txt { display: none; }
    #filesBtn, #tasksBtn, #newBtn { padding: 5px 8px; min-width: 34px; }
    .live-speed { padding: 4px 7px; }
  }
</style>
</head>
<body>
<div class="ambient-layer" aria-hidden="true">
  <div class="orb orb-a"></div>
  <div class="orb orb-b"></div>
  <div class="orb orb-c"></div>
</div>
<div class="grid-layer" aria-hidden="true"></div>
<div class="shell">
  <aside class="sidebar" id="sidebar">
    <div class="sb-hdr">
      <div class="sb-title">⚡ Qwen 4 Studio <span class="ver">v4.1</span></div>
      <div style="display:flex;gap:5px;align-items:center">
        <button class="icon-btn primary" id="newBtnSide">+ New</button>
        <button class="icon-btn mob-only" id="sbCloseBtn" aria-label="Close">✕</button>
      </div>
    </div>
    <div class="sb-list" id="sessList"></div>
    <div class="sb-foot">
      <div><b>Unlimited Loop:</b> keeps working until goal is verified.</div>
      <div><b>Live Steering:</b> guide active tasks mid-run without stopping.</div>
      <div><b>Priority:</b> pre-empts background jobs automatically.</div>
      <div class="sb-foot-btns">
        <button class="icon-btn" id="exportBtn" style="flex:1">Export .md</button>
        <button class="icon-btn" id="memBtn" style="flex:1">Memory</button>
      </div>
    </div>
  </aside>

  <div class="main-wrap">
    <header>
      <div class="hdr-left">
        <button class="icon-btn mob-only" id="menuBtn" aria-label="Menu">☰</button>
        <div class="brand">
          <div class="title"><span class="dot" id="dot"></span>Qwen 4<span class="title-extra"> Studio</span> <span class="ver">v4.1<span class="ver-full"> AUTO</span></span></div>
          <div class="sub" id="statusText">Connecting…</div>
        </div>
      </div>
      <div class="hdr-right">
        <div class="live-speed" id="liveSpeed">— tok/s</div>
        <button class="icon-btn" id="filesBtn" title="Workspace Files" aria-label="Files">📁<span class="hdr-btn-txt"> Files</span></button>
        <button class="icon-btn" id="tasksBtn" title="Background Tasks" aria-label="Tasks">☰<span class="hdr-btn-txt"> Tasks</span></button>
        <button class="icon-btn" id="newBtn" title="New Session" aria-label="New">＋<span class="hdr-btn-txt"> New</span></button>
      </div>
    </header>

    <div class="mode-bar">
      <div class="seg" id="modeSeg">
        <button data-mode="agent" class="active">Agent</button>
        <button data-mode="chat">Chat</button>
      </div>
      <div class="seg" id="approveSeg">
        <button data-app="auto" class="active auto">Auto</button>
        <button data-app="confirm">Confirm</button>
      </div>
      <select class="pill-sel" id="wsSel" aria-label="Workspace">
        <option value="__HOME__/agent-workspace" selected>ws: agent-workspace</option>
        <option value="__HOME__/scripts">ws: scripts</option>
        <option value="__HOME__/models">ws: models</option>
        <option value="__HOME__">ws: ~</option>
      </select>
      <div class="hw-chip">
        <span class="pwr-badge" id="pwrBadge">IDLE</span>
        <span id="gpuInfo"></span>
      </div>
    </div>

    <main id="chat">
      <div class="empty" id="emptyState">
        <div class="empty-kicker">v4.1 · Verified Indefinite · N-Agent Team</div>
        <h2>Autonomous Multi-Agent Studio</h2>
        <p><b>Never stops prematurely.</b> Uses a <b>Completion Gate + QA Critic</b>, auto-nudges announced steps, spawns <b>N specialist sub-agents</b> wherever useful, accepts live mid-task steering, and runs indefinitely until truly verified.</p>
        <div class="chips">
          <button class="chip" data-p="Plan and run get_status, inspect all running services on ports 3982/3990, verify health, and give a concise executive report.">Full system audit<span>Health, VRAM, thermals &amp; active ports</span></button>
          <button class="chip" data-p="Use spawn_parallel_agents with two specialists: (1) Disk & Memory Auditor checking free space and RAM/swap, (2) Network & Port Auditor checking listening ports. Combine their verified findings into a clean table.">Multi-agent team<span>Spawn parallel specialist auditors</span></button>
          <button class="chip" data-p="Create a working Python script health_check.py in the workspace, run it, verify exit code 0, and update your plan as each step finishes.">Build &amp; verify script<span>Write, run, test &amp; track progress</span></button>
          <button class="chip" data-p="Recall anything stored in agent memory and list the workspace directory.">Memory &amp; workspace<span>Inspect persistent notes &amp; files</span></button>
        </div>
      </div>
    </main>

    <footer>
      <button class="jump-btn" id="jumpBtn" type="button">↓ Jump to latest</button>
      <div class="foot-inner">
        <div class="live-hud" id="liveHud"><span style="display:inline-flex;align-items:center;gap:7px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"><span class="hud-pulse"></span><span id="hudText">Running…</span></span><span id="hudMeta"></span></div>
        <div class="params-panel" id="paramsPanel">
          <div class="params-grid">
            <div class="param-item">
              <div class="p-lbl"><span>Temperature</span><span id="tempVal">0.7</span></div>
              <input type="range" id="tempRange" min="0" max="1.5" step="0.05" value="0.7">
            </div>
            <div class="param-item">
              <div class="p-lbl"><span>Top-P</span><span id="topPVal">0.90</span></div>
              <input type="range" id="topPRange" min="0.1" max="1.0" step="0.05" value="0.9">
            </div>
            <div class="param-item">
              <div class="p-lbl"><span>Repeat Penalty</span><span id="repVal">1.05</span></div>
              <input type="range" id="repRange" min="1.0" max="1.3" step="0.01" value="1.05">
            </div>
            <label class="param-item param-toggle" for="verifyChk">
              <span style="font-weight:600;color:var(--text-soft)">Auto-Verify Critic</span>
              <input type="checkbox" id="verifyChk" checked>
            </label>
            <label class="param-item param-toggle" for="teamChk">
              <span style="font-weight:600;color:var(--text-soft)">Auto-Team (N Agents)</span>
              <input type="checkbox" id="teamChk" checked>
            </label>
          </div>
          <textarea class="param-sys" id="sysPromptInput" placeholder="Optional custom system instructions (saved locally, Claude Projects-style)…"></textarea>
          <div class="param-note">Auto-Verify prevents premature stops until plan steps &amp; QA check pass. Temp/Top-P/Repeat are sent on every request (note: local Vulkan lmx-engine maps sampling presets to Think level).</div>
        </div>
        <div class="controls">
          <button class="icon-btn params-btn" id="paramsBtn" type="button" title="Claude-style parameters &amp; orchestrator settings">⚙ Params</button>
          <label>Think:
            <select class="pill-sel" id="effortSel">
              <option value="off" selected>Off (fast)</option>
              <option value="low">Low</option>
              <option value="medium">Medium</option>
              <option value="high">High</option>
            </select>
          </label>
          <label>Max tok:
            <select class="pill-sel" id="maxSel">
              <option value="1024">1024</option>
              <option value="2048">2048</option>
              <option value="4096" selected>4096</option>
              <option value="8192">8192</option>
              <option value="16384">16384</option>
            </select>
          </label>
          <label id="stepsWrap">Steps:
            <select class="pill-sel" id="stepsSel">
              <option value="0" selected>∞ Until Verified</option>
              <option value="12">12</option>
              <option value="24">24</option>
              <option value="50">50</option>
              <option value="100">100</option>
            </select>
          </label>
        </div>
        <div class="composer">
          <textarea id="input" rows="1" placeholder="Give a goal — runs until verified…"></textarea>
          <button class="send-btn steer" id="steerBtn" style="display:none" title="Send live instruction into the running task">Steer</button>
          <button class="send-btn" id="sendBtn">Send</button>
        </div>
      </div>
    </footer>
  </div>
</div>

<div class="drawer-bg" id="drawerBg"></div>
<div class="drawer" id="drawer">
  <div class="drawer-hdr"><span id="drawerTitle">Panel</span><button class="icon-btn" id="drawerClose">✕</button></div>
  <div class="drawer-body" id="drawerBody"></div>
</div>
<div class="toast" id="toast"></div>

<script>
const state = {
  sessionId: 's-' + Math.random().toString(36).slice(2, 10),
  sessionTitle: 'New session',
  mode: 'agent',
  approval: 'auto',
  messages: [],
  busy: false,
  controller: null,
  streamAbort: null,
  userAborted: false,
  reconnectWake: null,
  runId: null,
  lastIdx: -1,
  lastCompletedRunId: null,
  resuming: false,
  pin: localStorage.getItem('qwen4_pin') || '',
};

const chatEl = document.getElementById('chat');
const emptyEl = document.getElementById('emptyState');
const inputEl = document.getElementById('input');
const sendBtn = document.getElementById('sendBtn');
const steerBtn = document.getElementById('steerBtn');
const dotEl = document.getElementById('dot');
const statusEl = document.getElementById('statusText');
const gpuInfoEl = document.getElementById('gpuInfo');
const pwrBadge = document.getElementById('pwrBadge');
const liveSpeedEl = document.getElementById('liveSpeed');
const effortSel = document.getElementById('effortSel');
const maxSel = document.getElementById('maxSel');
const stepsSel = document.getElementById('stepsSel');
const stepsWrap = document.getElementById('stepsWrap');
const wsSel = document.getElementById('wsSel');
const approveSeg = document.getElementById('approveSeg');
const sidebar = document.getElementById('sidebar');
const sessList = document.getElementById('sessList');
const drawer = document.getElementById('drawer');
const drawerBg = document.getElementById('drawerBg');
const drawerTitle = document.getElementById('drawerTitle');
const drawerBody = document.getElementById('drawerBody');
const toastEl = document.getElementById('toast');

const paramsBtn = document.getElementById('paramsBtn');
const paramsPanel = document.getElementById('paramsPanel');
const tempRange = document.getElementById('tempRange');
const tempVal = document.getElementById('tempVal');
const topPRange = document.getElementById('topPRange');
const topPVal = document.getElementById('topPVal');
const repRange = document.getElementById('repRange');
const repVal = document.getElementById('repVal');
const verifyChk = document.getElementById('verifyChk');
const teamChk = document.getElementById('teamChk');
const sysPromptInput = document.getElementById('sysPromptInput');

function loadSavedParams() {
  try {
    const p = JSON.parse(localStorage.getItem('qwen4_params') || '{}');
    if (p.temperature != null) tempRange.value = p.temperature;
    if (p.top_p != null) topPRange.value = p.top_p;
    if (p.repeat_penalty != null) repRange.value = p.repeat_penalty;
    if (typeof p.auto_verify === 'boolean') verifyChk.checked = p.auto_verify;
    if (typeof p.auto_team === 'boolean') teamChk.checked = p.auto_team;
    if (typeof p.custom_system === 'string') sysPromptInput.value = p.custom_system;
    if (p.effort && [...effortSel.options].some(o => o.value === p.effort)) effortSel.value = p.effort;
    if (p.max_tokens && [...maxSel.options].some(o => o.value === String(p.max_tokens))) maxSel.value = String(p.max_tokens);
  } catch {}
  tempVal.textContent = (+tempRange.value).toFixed(2).replace(/\.00$/, '.0');
  topPVal.textContent = (+topPRange.value).toFixed(2);
  repVal.textContent = (+repRange.value).toFixed(2);
}
function saveParams() {
  const p = {
    temperature: +tempRange.value,
    top_p: +topPRange.value,
    repeat_penalty: +repRange.value,
    auto_verify: verifyChk.checked,
    auto_team: teamChk.checked,
    custom_system: sysPromptInput.value,
    effort: effortSel.value,
    max_tokens: +maxSel.value,
  };
  tempVal.textContent = p.temperature.toFixed(2).replace(/\.00$/, '.0');
  topPVal.textContent = p.top_p.toFixed(2);
  repVal.textContent = p.repeat_penalty.toFixed(2);
  try { localStorage.setItem('qwen4_params', JSON.stringify(p)); } catch {}
  return p;
}
paramsBtn.addEventListener('click', () => {
  const open = paramsPanel.classList.toggle('open');
  paramsBtn.classList.toggle('on', open);
});
[tempRange, topPRange, repRange, verifyChk, teamChk, sysPromptInput, effortSel, maxSel].forEach(el => {
  el.addEventListener('input', saveParams);
  el.addEventListener('change', saveParams);
});
loadSavedParams();

function toast(msg) {
  toastEl.textContent = msg; toastEl.classList.add('show');
  setTimeout(() => toastEl.classList.remove('show'), 2200);
}
function headers(extra = {}) {
  const h = { 'Content-Type': 'application/json', ...extra };
  if (state.pin) h['X-Pin'] = state.pin;
  return h;
}
function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function renderMarkdownTables(html) {
  return html.replace(/(?:^|\n)(\|.+\|\n\|[\s:|-]+\|\n(?:\|.+\|\n?)+)/g, (match) => {
    const lines = match.trim().split('\n').filter(Boolean);
    if (lines.length < 2) return match;
    const cells = (ln) => ln.replace(/^\|/, '').replace(/\|$/, '').split('|').map(c => c.trim());
    const head = cells(lines[0]).map(c => `<th>${c}</th>`).join('');
    const body = lines.slice(2).map(ln => `<tr>${cells(ln).map(c => `<td>${c}</td>`).join('')}</tr>`).join('');
    return `\n<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>\n`;
  });
}
function renderRich(text) {
  const clean = String(text || '')
    .replace(/<tool_call>[\s\S]*?(?:<\/tool_call>|$)/gi, '')
    .replace(/```tool_call[\s\S]*?(?:```|$)/gi, '')
    .replace(/<function\s*=[\s\S]*?(?:<\/function>|$)/gi, '')
    .trim();
  const parts = clean.split(/(```[\w-]*\n[\s\S]*?(?:```|$))/g);
  return parts.map(part => {
    if (part.startsWith('```')) {
      const m = part.match(/^```([\w-]*)\n([\s\S]*?)(```)?$/);
      if (m) return `<div class="code-wrap"><div class="code-hdr"><span>${esc(m[1] || 'code')}</span><button class="copy-btn" onclick="copyCode(this)">Copy</button></div><pre>${esc(m[2] || '')}</pre></div>`;
    }
    let h = esc(part);
    h = renderMarkdownTables(h);
    h = h.replace(/^---+\s*$/gm, '<hr>');
    h = h.replace(/^### (.+)$/gm, '<h3>$1</h3>');
    h = h.replace(/^## (.+)$/gm, '<h2>$1</h2>');
    h = h.replace(/^# (.+)$/gm, '<h1>$1</h1>');
    h = h.replace(/^&gt;\s?(.*)$/gm, '<blockquote>$1</blockquote>');
    h = h.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    h = h.replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>');
    h = h.replace(/~~([^~\n]+)~~/g, '<s>$1</s>');
    h = h.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<i>$2</i>');
    h = h.replace(/`([^`\n]+)`/g, '<code class="inline">$1</code>');
    h = h.replace(/(?:^(?:- |\* ).+(?:\n|$))+/gm, (blk) => {
      const items = blk.trim().split('\n').map(l => `<li>${l.replace(/^[-*]\s+/, '')}</li>`).join('');
      return `<ul>${items}</ul>`;
    });
    h = h.replace(/(?:^\d+\.\s+.+(?:\n|$))+/gm, (blk) => {
      const items = blk.trim().split('\n').map(l => `<li>${l.replace(/^\d+\.\s+/, '')}</li>`).join('');
      return `<ol>${items}</ol>`;
    });
    // Convert remaining paragraph/line breaks cleanly (no giant gaps around block elements)
    const blocks = h.split(/\n{2,}/).map(seg => seg.trim()).filter(Boolean);
    return blocks.map(seg => {
      if (/^<(?:h[1-3]|table|ul|ol|blockquote|hr|div)/i.test(seg)) return seg;
      return `<p>${seg.replace(/\n/g, '<br>')}</p>`;
    }).join('');
  }).join('');
}
window.copyCode = function(btn) {
  const pre = btn.closest('.code-wrap')?.querySelector('pre');
  if (!pre) return;
  navigator.clipboard?.writeText(pre.textContent).then(() => { btn.textContent = 'Copied'; setTimeout(() => btn.textContent = 'Copy', 1200); }).catch(() => {});
};
window.copyText = function(btn) {
  const raw = btn.dataset.raw || '';
  navigator.clipboard?.writeText(raw).then(() => { btn.textContent = 'Copied'; setTimeout(() => btn.textContent = 'Copy', 1200); }).catch(() => {});
};
const jumpBtn = document.getElementById('jumpBtn');
const liveHud = document.getElementById('liveHud');
const hudText = document.getElementById('hudText');
const hudMeta = document.getElementById('hudMeta');
let userPinnedUp = false;
function isNearBottom() {
  return (chatEl.scrollHeight - chatEl.scrollTop - chatEl.clientHeight) < 140;
}
chatEl.addEventListener('scroll', () => {
  userPinnedUp = !isNearBottom();
  if (jumpBtn) jumpBtn.classList.toggle('show', userPinnedUp && chatEl.scrollHeight > chatEl.clientHeight + 200);
}, { passive: true });
if (jumpBtn) jumpBtn.addEventListener('click', () => { userPinnedUp = false; chatEl.scrollTop = chatEl.scrollHeight; jumpBtn.classList.remove('show'); });
function scrollBottom(force = false) {
  if (force || !userPinnedUp) {
    chatEl.scrollTop = chatEl.scrollHeight;
    userPinnedUp = false;
    if (jumpBtn) jumpBtn.classList.remove('show');
  }
}
function updateHud(text, meta = '') {
  if (!liveHud) return;
  if (!text) { liveHud.classList.remove('show'); return; }
  liveHud.classList.add('show');
  hudText.textContent = text;
  hudMeta.textContent = meta;
}
function toolIcon(n) {
  return {
    run_command: '>_', read_file: '📄', write_file: '✏️', append_file: '➕', edit_file: '🛠',
    list_dir: '📁', search_files: '🔎', get_status: '📊', spawn_background: '🚀',
    task_status: '📋', kill_task: '🛑', web_fetch: '🌐', delegate_subtask: '🤖',
    spawn_parallel_agents: '👥', update_plan: '✅', memory_save: '🧠', memory_recall: '💭', finish_task: '🏁'
  }[n] || '⚙';
}
function toolSummary(n, a) {
  a = a || {};
  if (n === 'run_command' || n === 'spawn_background') return a.cmd || a.command || '';
  if (n === 'write_file' || n === 'append_file') return `${a.path || ''} (${(a.content || '').length} chars)`;
  if (n === 'edit_file' || n === 'read_file' || n === 'list_dir') return a.path || '.';
  if (n === 'search_files') return `"${a.query || ''}" in ${a.path || '.'}`;
  if (n === 'delegate_subtask') return `${a.role ? '[' + a.role + '] ' : ''}${a.goal || ''}`;
  if (n === 'spawn_parallel_agents') return `${(a.tasks || []).length} specialist agent(s)`;
  if (n === 'update_plan') return `${a.goal || ''} (${(a.steps || []).length} steps)`;
  if (n === 'finish_task') return a.summary || 'Verify completion';
  if (n === 'memory_save') return `${a.key || ''} = ${String(a.value || '').slice(0, 60)}`;
  if (n === 'memory_recall') return a.query || '(all memory)';
  if (n === 'web_fetch') return a.url || '';
  return JSON.stringify(a);
}

function openDrawer(title, html) {
  drawerTitle.textContent = title;
  drawerBody.innerHTML = html;
  drawer.classList.add('open');
  drawerBg.classList.add('open');
  sidebar.classList.remove('open');
}
function closeOverlays() {
  drawer.classList.remove('open');
  drawerBg.classList.remove('open');
  sidebar.classList.remove('open');
}
document.getElementById('drawerClose').onclick = closeOverlays;
drawerBg.onclick = closeOverlays;
document.getElementById('sbCloseBtn').onclick = closeOverlays;
document.getElementById('menuBtn').onclick = () => {
  const willOpen = !sidebar.classList.contains('open');
  drawer.classList.remove('open');
  sidebar.classList.toggle('open', willOpen);
  drawerBg.classList.toggle('open', willOpen);
};

async function refreshSessions() {
  try {
    const r = await fetch('/api/sessions', { headers: state.pin ? { 'X-Pin': state.pin } : {}, cache: 'no-store' });
    const list = await r.json();
    sessList.innerHTML = list.map(s => `
      <div class="sess-item ${s.id === state.sessionId ? 'active' : ''}" onclick="loadSession('${esc(s.id)}')">
        <span class="sess-name" title="${esc(s.title)}">${esc(s.title)}</span>
        <button class="sess-del" onclick="event.stopPropagation();deleteSession('${esc(s.id)}')" title="Delete">×</button>
      </div>
    `).join('') || '<div style="padding:10px;font-size:var(--fs-sm);color:var(--muted)">No saved sessions yet.</div>';
  } catch {}
}
async function saveCurrentSession() {
  if (!state.messages.length) return;
  const firstUser = state.messages.find(m => m.role === 'user');
  if (state.sessionTitle === 'New session' && firstUser) {
    state.sessionTitle = String(firstUser.content || '').trim().slice(0, 44) || 'New session';
  }
  try {
    await fetch('/api/sessions/save', {
      method: 'POST', headers: headers(),
      body: JSON.stringify({ id: state.sessionId, title: state.sessionTitle, workspace: wsSel.value, messages: state.messages }),
    });
    refreshSessions();
  } catch {}
}
window.loadSession = async function(id) {
  if (state.busy) await cancelActive();
  try {
    const r = await fetch(`/api/sessions/get?id=${encodeURIComponent(id)}`, { headers: state.pin ? { 'X-Pin': state.pin } : {}, cache: 'no-store' });
    if (!r.ok) { toast('Could not load session'); return; }
    const d = await r.json();
    state.sessionId = d.id; state.sessionTitle = d.title || 'Session';
    state.runId = null; state.lastIdx = -1; state.lastCompletedRunId = null;
    updateHud('');
    state.messages = Array.isArray(d.messages) ? d.messages : [];
    if (d.workspace && [...wsSel.options].some(o => o.value === d.workspace)) wsSel.value = d.workspace;
    chatEl.innerHTML = '';
    if (!state.messages.length && emptyEl) { emptyEl.style.display = ''; chatEl.appendChild(emptyEl); }
    for (const m of state.messages) {
      if (m.role === 'user') addUser(m.content || '');
      else {
        const w = document.createElement('div'); w.className = 'msg assistant';
        const b = document.createElement('div'); b.className = 'bubble'; b.innerHTML = renderRich(m.content || '');
        w.appendChild(b); chatEl.appendChild(w);
      }
    }
    scrollBottom(true); closeOverlays(); refreshSessions();
    toast(`Loaded: ${state.sessionTitle}`);
  } catch (e) { toast('Session load failed: ' + e.message); }
};
window.deleteSession = async function(id) {
  await fetch('/api/sessions/delete', { method: 'POST', headers: headers(), body: JSON.stringify({ id }) });
  if (id === state.sessionId) resetChat();
  refreshSessions();
};

async function openFilesDrawer(relPath = '.') {
  openDrawer('Workspace Files', '<div style="color:var(--muted);font-size:var(--fs-sm)">Loading…</div>');
  try {
    const r = await fetch(`/api/files?ws=${encodeURIComponent(wsSel.value)}&path=${encodeURIComponent(relPath)}`, { headers: state.pin ? { 'X-Pin': state.pin } : {}, cache: 'no-store' });
    const d = await r.json();
    if (d.error) { drawerBody.innerHTML = `<div style="color:var(--bad)">${esc(d.error)}</div>`; return; }
    if (d.type === 'file') {
      drawerTitle.textContent = d.name;
      drawerBody.innerHTML = `
        <div style="display:flex;gap:6px;"><button class="icon-btn" id="fileBackBtn">← Back</button><button class="icon-btn" id="fileCopyBtn">Copy Path</button></div>
        <div class="file-preview">${esc(d.content)}</div>`;
      document.getElementById('fileBackBtn').onclick = () => openFilesDrawer(d.parent);
      document.getElementById('fileCopyBtn').onclick = () => { navigator.clipboard?.writeText(d.path); toast('Path copied'); };
    } else {
      drawerTitle.textContent = `Files: ${d.rel || '.'}`;
      drawerBody.innerHTML = '';
      if (d.rel && d.rel !== '.') {
        const up = document.createElement('div'); up.className = 'file-row';
        up.innerHTML = '<span>📁 ..</span><span style="color:var(--muted)">up</span>';
        up.onclick = () => openFilesDrawer(d.parent);
        drawerBody.appendChild(up);
      }
      const list = d.entries || [];
      if (!list.length && (!d.rel || d.rel === '.')) {
        drawerBody.innerHTML = '<div style="color:var(--muted);font-size:var(--fs-sm)">Empty directory.</div>';
      }
      for (const e of list) {
        const row = document.createElement('div'); row.className = 'file-row';
        row.innerHTML = `<span>${e.dir ? '📁' : '📄'} ${esc(e.name)}</span><span style="color:var(--muted)">${e.dir ? 'dir' : e.size + ' B'}</span>`;
        row.onclick = () => openFilesDrawer(e.rel);
        drawerBody.appendChild(row);
      }
    }
  } catch (e) { drawerBody.innerHTML = `<div style="color:var(--bad)">${esc(e.message)}</div>`; }
}
document.getElementById('filesBtn').onclick = () => openFilesDrawer('.');

async function openTasksDrawer() {
  openDrawer('Background Tasks', '<div style="color:var(--muted);font-size:var(--fs-sm)">Loading…</div>');
  try {
    const r = await fetch('/api/tasks', { cache: 'no-store' });
    const tasks = await r.json();
    if (!tasks.length) { drawerBody.innerHTML = '<div style="color:var(--muted);font-size:var(--fs-sm)">No background tasks running.</div>'; return; }
    drawerBody.innerHTML = tasks.map(t => `
      <div class="tool-card ${t.status === 'running' ? '' : 'ok'}">
        <div class="tool-top">
          <span class="tool-name">${esc(t.id)} · ${esc(t.label)}</span>
          <span class="tool-state ${t.status === 'running' ? 'run' : 'ok'}">${esc(t.status)}</span>
        </div>
        <div class="tool-cmd">${esc(t.cmd)}</div>
        <div style="display:flex;gap:6px;padding:7px 10px;border-top:1px solid var(--border)">
          <button class="icon-btn" onclick="viewTaskLog('${esc(t.id)}')">View Log</button>
          ${t.status === 'running' ? `<button class="icon-btn" style="color:#fca5a5;border-color:rgba(239,68,68,0.4)" onclick="killBgTask('${esc(t.id)}')">Kill</button>` : ''}
          <span style="margin-left:auto;font-size:var(--fs-xs);color:var(--muted)">${t.elapsed_s}s</span>
        </div>
      </div>
    `).join('');
  } catch (e) { drawerBody.innerHTML = `<div style="color:var(--bad)">${esc(e.message)}</div>`; }
}
window.viewTaskLog = async function(id) {
  const r = await fetch(`/api/tasks/log?id=${encodeURIComponent(id)}`, { cache: 'no-store' });
  const d = await r.json();
  openDrawer(`Log: ${id}`, `<button class="icon-btn" onclick="openTasksDrawer()">← Back</button><div class="file-preview">${esc(d.log || '(empty)')}</div>`);
};
window.killBgTask = async function(id) {
  await fetch('/api/tasks/kill', { method: 'POST', headers: headers(), body: JSON.stringify({ task_id: id }) });
  toast(`Stopped ${id}`); openTasksDrawer();
};
document.getElementById('tasksBtn').onclick = openTasksDrawer;

document.getElementById('memBtn').onclick = async () => {
  const r = await fetch('/api/memory', { cache: 'no-store' });
  const d = await r.json();
  openDrawer('Agent Persistent Memory', `<div class="file-preview">${esc(JSON.stringify(d, null, 2))}</div>`);
};
document.getElementById('exportBtn').onclick = () => {
  if (!state.messages.length) { toast('Nothing to export yet'); return; }
  const md = `# ${state.sessionTitle}\n\n` + state.messages.map(m => `## ${m.role === 'user' ? 'User' : 'Qwen 4 Studio'}\n\n${m.content}\n`).join('\n---\n\n');
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([md], { type: 'text/markdown' }));
  a.download = `${state.sessionTitle.replace(/[^a-z0-9_-]+/gi, '_').slice(0, 40) || 'qwen4-chat'}.md`;
  a.click(); toast('Exported Markdown');
};

document.querySelectorAll('#modeSeg button').forEach(b => {
  b.addEventListener('click', () => {
    document.querySelectorAll('#modeSeg button').forEach(x => x.classList.remove('active'));
    b.classList.add('active'); state.mode = b.dataset.mode;
    const isA = state.mode === 'agent';
    approveSeg.style.display = isA ? '' : 'none';
    wsSel.style.display = isA ? '' : 'none';
    stepsWrap.style.display = isA ? '' : 'none';
    inputEl.placeholder = isA ? 'Give a goal — agent keeps working until done…' : 'Message Qwen 4 Uncensored…';
  });
});
document.querySelectorAll('#approveSeg button').forEach(b => {
  b.addEventListener('click', () => {
    document.querySelectorAll('#approveSeg button').forEach(x => x.classList.remove('active', 'auto'));
    b.classList.add('active'); if (b.dataset.app === 'auto') b.classList.add('auto');
    state.approval = b.dataset.app;
  });
});

async function checkHealth() {
  try {
    const r = await fetch('/api/health', { cache: 'no-store' });
    const d = await r.json();
    if (d.status === 'ok') {
      dotEl.className = 'dot ok';
      const ctxK = Math.round((d.context || 65536) / 1024);
      statusEl.textContent = `${d.busy ? 'Running' : 'Online'} · Vulkan${d.turbo ? ' + DFlash2' : ''} · ${ctxK}K${d.bg_tasks ? ` · ${d.bg_tasks} bg` : ''}`;
      if (d.vram_used_mib) gpuInfoEl.textContent = `${(d.vram_used_mib/1024).toFixed(1)}/${(d.vram_total_mib/1024).toFixed(1)}G · ${d.gpu_temp_c}°C`;
      if (d.autoperf) {
        const hot = d.autoperf.startsWith('FULL');
        pwrBadge.textContent = hot ? 'TURBO' : 'IDLE';
        pwrBadge.className = 'pwr-badge' + (hot ? ' hot' : '');
      }
      if (!state.busy && d.last_tok_s > 0) liveSpeedEl.textContent = `${d.last_tok_s.toFixed(1)} tok/s`;
    } else { dotEl.className = 'dot'; statusEl.textContent = d.status || 'Loading…'; }
  } catch { dotEl.className = 'dot err'; statusEl.textContent = 'Reconnecting…'; }
}

async function cancelActive() {
  const rid = state.runId;
  state.userAborted = true;
  if (state.controller) state.controller.abort();
  if (state.streamAbort) state.streamAbort.abort();
  if (state.reconnectWake) state.reconnectWake();
  try { await fetch('/api/cancel', { method: 'POST', headers: headers(), body: JSON.stringify({ run_id: rid }) }); } catch {}
}
window.sendApproval = async function(runId, callId, allow, btn) {
  const bar = btn.closest('.approve-bar');
  if (bar) bar.innerHTML = `<span style="font-size:var(--fs-sm);color:${allow ? 'var(--ok)' : 'var(--bad)'};font-weight:700">${allow ? 'Approved — running…' : 'Denied'}</span>`;
  await fetch('/api/approve', { method: 'POST', headers: headers(), body: JSON.stringify({ run_id: runId, call_id: callId, allow }) });
};
function setBusy(b) {
  state.busy = b;
  sendBtn.textContent = b ? 'Stop' : 'Send';
  sendBtn.className = b ? 'send-btn stop' : 'send-btn';
  const showSteer = b && state.mode === 'agent';
  steerBtn.style.display = showSteer ? '' : 'none';
  inputEl.placeholder = showSteer
    ? 'Steer live mid-run…'
    : (state.mode === 'agent' ? 'Give a goal — runs until verified…' : 'Message Qwen 4…');
}

async function sendSteer() {
  const msg = inputEl.value.trim();
  if (!msg || !state.busy || !state.runId) return;
  inputEl.value = ''; inputEl.style.height = 'auto';
  try {
    const r = await fetch('/api/agent/steer', {
      method: 'POST', headers: headers(),
      body: JSON.stringify({ run_id: state.runId, message: msg }),
    });
    const d = await r.json();
    if (d.ok) toast('Live instruction queued into task');
    else toast(d.error || 'Could not queue instruction');
  } catch (e) { toast('Steer failed: ' + e.message); }
}
function addUser(text) {
  if (emptyEl) emptyEl.style.display = 'none';
  const wrap = document.createElement('div'); wrap.className = 'msg user';
  const b = document.createElement('div'); b.className = 'bubble'; b.textContent = text;
  wrap.appendChild(b); chatEl.appendChild(wrap); scrollBottom();
}
async function resetChat() {
  if (state.busy) await cancelActive();
  state.sessionId = 's-' + Math.random().toString(36).slice(2, 10);
  state.sessionTitle = 'New session';
  state.messages = []; state.runId = null; state.lastIdx = -1; state.lastCompletedRunId = null;
  chatEl.innerHTML = ''; if (emptyEl) { emptyEl.style.display = ''; chatEl.appendChild(emptyEl); }
  liveSpeedEl.textContent = '— tok/s';
  closeOverlays(); refreshSessions();
  try { await fetch('/api/agent/clear', { method: 'POST', headers: headers(), body: '{}' }); } catch {}
}

async function sendPrompt(text) {
  const prompt = (text ?? inputEl.value).trim();
  if (!prompt || state.busy) return;
  inputEl.value = ''; inputEl.style.height = 'auto';
  state.messages.push({ role: 'user', content: prompt });
  addUser(prompt);
  const container = document.createElement('div'); container.className = 'msg assistant';
  chatEl.appendChild(container); scrollBottom();
  setBusy(true); liveSpeedEl.textContent = 'starting…';
  state.userAborted = false;
  const controller = new AbortController(); state.controller = controller; state.runId = null; state.lastIdx = -1;
  if (state.mode === 'chat') await runChat(container, controller);
  else await runAgent(container);
  state.controller = null; state.streamAbort = null; state.reconnectWake = null; state.userAborted = false;
  setBusy(false); saveCurrentSession(); checkHealth();
}

async function runChat(container, controller) {
  const bubble = document.createElement('div'); bubble.className = 'bubble'; bubble.innerHTML = '<span class="cursor"></span>';
  const statsEl = document.createElement('div'); statsEl.className = 'stats';
  container.appendChild(bubble); container.appendChild(statsEl);
  const t0 = performance.now(); let tFirst = null, content = '', reasoning = '', approxTok = 0, finalTimings = null;
  const paint = (done = false) => {
    let h = reasoning ? `<details class="think"${content ? '' : ' open'}><summary>Thinking${done ? '' : '…'}</summary><div class="think-body">${esc(reasoning)}</div></details>` : '';
    h += renderRich(content); if (!done) h += '<span class="cursor"></span>';
    bubble.innerHTML = h; scrollBottom();
  };
  try {
    const p = saveParams();
    const resp = await fetch('/api/chat', { method: 'POST', headers: headers(), signal: controller.signal, body: JSON.stringify({ model: 'Qwen4-35B-A3B-Uncensored-AD-Q4_K_M', messages: state.messages, max_tokens: +maxSel.value, reasoning_effort: effortSel.value, temperature: p.temperature, top_p: p.top_p, repeat_penalty: p.repeat_penalty, stream: true }) });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}: ${await resp.text()}`);
    const reader = resp.body.getReader(), dec = new TextDecoder(); let buf = '';
    while (true) {
      const { value, done } = await reader.read(); if (done) break;
      buf += dec.decode(value, { stream: true }); const lines = buf.split('\n'); buf = lines.pop() || '';
      for (const raw of lines) {
        const line = raw.trim(); if (!line.startsWith('data:')) continue;
        const data = line.slice(5).trim(); if (data === '[DONE]') continue;
        let obj; try { obj = JSON.parse(data); } catch { continue; }
        if (obj.timings) finalTimings = obj.timings;
        const d = obj.choices?.[0]?.delta;
        if (d) {
          if (d.reasoning_content) { if (tFirst === null) tFirst = performance.now(); reasoning += d.reasoning_content; approxTok++; }
          if (d.content) { if (tFirst === null) tFirst = performance.now(); content += d.content; approxTok = Math.max(approxTok + 1, Math.round((content.length + reasoning.length) / 3.8)); }
          if (tFirst !== null) { const eg = (performance.now() - tFirst) / 1000; if (eg > 0.2) liveSpeedEl.textContent = `${(approxTok / eg).toFixed(1)} tok/s`; }
          paint(false);
        }
      }
    }
    paint(true);
    const totalMs = performance.now() - t0, ttft = finalTimings?.prompt_ms ?? (tFirst ? tFirst - t0 : totalMs);
    const tokN = finalTimings?.predicted_n ?? approxTok, tps = finalTimings?.predicted_per_second || 0;
    if (tps > 0) liveSpeedEl.textContent = `${tps.toFixed(1)} tok/s`;
    statsEl.innerHTML = `<span class="pill fast">${tps.toFixed(2)} tok/s</span><span class="pill">TTFT ${ttft >= 1000 ? (ttft/1000).toFixed(1)+'s' : Math.round(ttft)+'ms'}</span><span class="pill">${tokN} tok</span><span class="pill">${(totalMs/1000).toFixed(1)}s</span>`;
    state.messages.push({ role: 'assistant', content });
  } catch (err) {
    paint(true);
    if (err.name === 'AbortError') { statsEl.innerHTML = '<span class="pill warn">stopped</span>'; if (content) state.messages.push({ role: 'assistant', content }); }
    else bubble.innerHTML = `<span style="color:var(--bad)">Error: ${esc(err.message)}</span>`;
  }
}

function createRunView(container, maxSteps) {
  let stepBubble = null, stepThink = null, stepContent = '', stepReason = '', stepT0 = null, stepTok = 0;
  let prefillTimer = null, prefillStart = 0, prefillEl = null, planCard = null, teamCard = null, queuedNote = null;
  const toolCards = {};
  const steerNotes = {};
  let finalReply = '', finalized = false, statsAdded = false, msgPushed = false;
  const statsEl = document.createElement('div'); statsEl.className = 'stats';
  const stepLabel = (s) => maxSteps > 0 ? `Step ${s}/${maxSteps}` : `Step ${s} · ∞`;

  const renderTeam = (agents) => {
    if (!Array.isArray(agents) || !agents.length) return;
    if (!teamCard) {
      teamCard = document.createElement('div'); teamCard.className = 'team-card';
      if (planCard && planCard.nextSibling) container.insertBefore(teamCard, planCard.nextSibling);
      else if (planCard) container.appendChild(teamCard);
      else container.prepend(teamCard);
    }
    const doneN = agents.filter(a => a.status === 'done').length;
    teamCard.innerHTML = `<div class="team-hdr"><span>👥 AGENT TEAM</span><span>${doneN}/${agents.length} done</span></div>` +
      agents.map(a => `<div class="team-row"><span class="team-role" title="${esc(a.goal || '')}">🤖 ${esc(a.role || a.id)}</span><span class="team-meta ${esc(a.status)}">${esc(a.status)}${a.tools ? ` · ${a.tools}t` : ''}</span></div>`).join('');
  };

  const stopPrefillTimer = () => {
    if (prefillTimer) { clearInterval(prefillTimer); prefillTimer = null; }
    if (prefillEl) { prefillEl.remove(); prefillEl = null; }
  };

  const renderPlan = (plan) => {
    if (!plan || !Array.isArray(plan.steps)) return;
    if (!planCard) { planCard = document.createElement('div'); planCard.className = 'plan-card'; container.prepend(planCard); }
    const done = plan.steps.filter(s => s.status === 'done').length;
    const icon = (st) => st === 'done' ? '✅' : st === 'in_progress' ? '🔵' : st === 'failed' ? '❌' : '⚪';
    planCard.innerHTML = `<div class="plan-hdr"><span>PLAN · ${esc(plan.goal || 'Autonomous goal')}</span><span>${done}/${plan.steps.length}</span></div>` +
      plan.steps.map(s => `<div class="plan-step ${esc(s.status)}">${icon(s.status)} <span>${esc(s.title)}</span></div>`).join('');
  };

  const ensureBubble = (step) => {
    stopPrefillTimer();
    if (queuedNote) { queuedNote.remove(); queuedNote = null; }
    const hdr = document.createElement('div'); hdr.className = 'step-hdr';
    hdr.innerHTML = `<span class="step-badge">${stepLabel(step)}</span>`;
    prefillEl = document.createElement('span'); prefillEl.className = 'prefill-note';
    hdr.appendChild(prefillEl);
    container.appendChild(hdr);
    prefillStart = performance.now();
    prefillTimer = setInterval(() => {
      const s = ((performance.now() - prefillStart) / 1000).toFixed(0);
      if (s >= 2 && prefillEl) prefillEl.textContent = `Prefilling context… ${s}s`;
    }, 500);
    stepThink = document.createElement('details'); stepThink.className = 'think'; stepThink.style.display = 'none';
    stepThink.innerHTML = `<summary>Thinking…</summary><div class="think-body"></div>`; container.appendChild(stepThink);
    stepBubble = document.createElement('div'); stepBubble.className = 'bubble'; stepBubble.innerHTML = '<span class="cursor"></span>';
    container.appendChild(stepBubble);
    stepContent = ''; stepReason = ''; stepT0 = null; stepTok = 0; scrollBottom();
  };

  let paintRaf = null, hudStep = 0, hudPlan = '', hudTeam = '';
  const paintStepNow = (done = false) => {
    if (!stepBubble) return;
    if (stepReason) { stepThink.style.display = ''; stepThink.querySelector('summary').textContent = done ? 'Thought' : 'Thinking…'; stepThink.querySelector('.think-body').textContent = stepReason; }
    const html = renderRich(stepContent);
    if (!html && done && (stepContent.includes('<tool_call>') || stepContent.includes('<function='))) stepBubble.style.display = 'none';
    else {
      stepBubble.style.display = '';
      stepBubble.innerHTML = html + (done ? '' : '<span class="cursor"></span>');
      if (done && html) {
        const acts = document.createElement('div'); acts.className = 'bubble-actions';
        const cb = document.createElement('button'); cb.className = 'bubble-act'; cb.textContent = 'Copy';
        cb.onclick = () => { navigator.clipboard?.writeText(stepContent).then(() => { cb.textContent = 'Copied'; setTimeout(() => cb.textContent = 'Copy', 1200); }).catch(() => {}); };
        acts.appendChild(cb); stepBubble.appendChild(acts);
      }
    }
    scrollBottom();
  };
  const paintStep = (done = false) => {
    if (done) {
      if (paintRaf) { cancelAnimationFrame(paintRaf); paintRaf = null; }
      paintStepNow(true);
      return;
    }
    if (!paintRaf) {
      paintRaf = requestAnimationFrame(() => { paintRaf = null; paintStepNow(false); });
    }
  };

  const applyEvent = (ev, isReplay = false) => {
    const replay = isReplay || ev.replay === true;
    if (ev.type === 'run_start') {
      state.runId = ev.run_id;
    } else if (ev.type === 'plan') {
      renderPlan(ev.plan);
      if (ev.plan && Array.isArray(ev.plan.steps)) {
        const d = ev.plan.steps.filter(s => s.status === 'done').length;
        hudPlan = `Plan ${d}/${ev.plan.steps.length}`;
        updateHud(`Step ${hudStep || 1} · ${hudPlan}${hudTeam ? ' · ' + hudTeam : ''}`, liveSpeedEl.textContent);
      }
    } else if (ev.type === 'team_update') {
      renderTeam(ev.agents);
      if (Array.isArray(ev.agents) && ev.agents.length) {
        const d = ev.agents.filter(a => a.status === 'done').length;
        hudTeam = `Team ${d}/${ev.agents.length}`;
        updateHud(`Step ${hudStep || 1}${hudPlan ? ' · ' + hudPlan : ''} · ${hudTeam}`, liveSpeedEl.textContent);
      }
    } else if (ev.type === 'compact') {
      const note = document.createElement('div'); note.className = 'sub-note';
      note.textContent = `🧹 Auto-compacted earlier context (${ev.before_k}K → ${ev.after_k}K chars) to keep speed high.`;
      container.appendChild(note); scrollBottom();
    } else if (ev.type === 'steer') {
      if (steerNotes[ev.id]) return;
      const note = document.createElement('div'); note.className = 'steer-note';
      note.innerHTML = `<span>↳ <b>Live:</b> ${esc(ev.text)}</span><span class="steer-tag">queued</span>`;
      container.appendChild(note); steerNotes[ev.id] = note; scrollBottom();
    } else if (ev.type === 'steer_applied') {
      for (const sid of (ev.ids || [])) {
        const n = steerNotes[sid];
        if (n) {
          n.classList.add('applied');
          const tag = n.querySelector('.steer-tag');
          if (tag) tag.textContent = `applied · step ${ev.step}`;
        }
      }
    } else if (ev.type === 'step_start') {
      hudStep = ev.step || 1;
      ensureBubble(ev.step);
      updateHud(`Step ${hudStep}${hudPlan ? ' · ' + hudPlan : ''}${hudTeam ? ' · ' + hudTeam : ''}`, replay ? 'syncing…' : liveSpeedEl.textContent);
      if (!replay) liveSpeedEl.textContent = window.innerWidth <= 640 ? `s${ev.step}` : `step ${ev.step}…`;
    } else if (ev.type === 'delta') {
      stopPrefillTimer();
      if (!stepBubble) ensureBubble(ev.step || 1);
      if (stepT0 === null) stepT0 = performance.now();
      if (ev.kind === 'reasoning') stepReason += ev.text; else stepContent += ev.text;
      stepTok = Math.max(stepTok + 1, Math.round((stepContent.length + stepReason.length) / 3.8));
      if (!replay) {
        const eg = (performance.now() - stepT0) / 1000;
        if (eg >= 0.45) {
          const est = stepTok / eg;
          if (est >= 0.5 && est <= 120) liveSpeedEl.textContent = `${est.toFixed(1)} tok/s`;
        }
      }
      paintStep(replay ? true : false);
    } else if (ev.type === 'step_end') {
      stopPrefillTimer();
      paintStep(true);
      if (ev.tok_s > 0 && ev.tok_s <= 200) liveSpeedEl.textContent = `${ev.tok_s.toFixed(1)} tok/s`;
      if (ev.final) finalReply = stepContent;
    } else if (ev.type === 'subagent') {
      const note = document.createElement('div'); note.className = 'sub-note';
      const rlabel = ev.role ? `[${ev.role}] ` : '';
      note.textContent = ev.status === 'start' ? `🤖 ${rlabel}started: ${ev.goal}` : ev.status === 'done' ? `✅ ${rlabel}completed` : `🤖 ${rlabel}step ${ev.step}: ${ev.tool} (${ev.ok ? 'OK' : 'err'})`;
      container.appendChild(note);
      if (ev.step === 0 && String(ev.tool || '').startsWith('queued')) queuedNote = note;
      scrollBottom();
    } else if (ev.type === 'tool_pending') {
      if (toolCards[ev.call_id]) return;
      const card = document.createElement('div'); card.className = 'tool-card ' + (ev.needs_approval ? 'await' : '');
      card.innerHTML =
        `<div class="tool-top"><div class="tool-name">${toolIcon(ev.name)} ${esc(ev.name)}<span class="tool-chev">▾</span></div><span class="tool-state ${ev.needs_approval ? 'await' : 'run'}">${ev.needs_approval ? 'Confirm' : 'Running…'}</span></div>` +
        `<div class="tool-cmd">${esc(toolSummary(ev.name, ev.args))}</div>` +
        (ev.needs_approval ? `<div class="approve-bar"><button class="btn-allow" onclick="sendApproval('${ev.run_id}','${ev.call_id}',true,this)">Allow</button><button class="btn-deny" onclick="sendApproval('${ev.run_id}','${ev.call_id}',false,this)">Deny</button></div>` : '') +
        `<div class="tool-out" style="display:none"></div>`;
      card.querySelector('.tool-top').addEventListener('click', () => {
        const out = card.querySelector('.tool-out');
        if (!out || out.style.display === 'none') return;
        card.classList.toggle('collapsed');
        const ch = card.querySelector('.tool-chev');
        if (ch) ch.textContent = card.classList.contains('collapsed') ? '▸' : '▾';
      });
      container.appendChild(card); toolCards[ev.call_id] = card; scrollBottom();
    } else if (ev.type === 'tool_running') {
      const c = toolCards[ev.call_id];
      if (c) { c.className = 'tool-card'; const s = c.querySelector('.tool-state'); s.className = 'tool-state run'; s.textContent = 'Running…'; const bar = c.querySelector('.approve-bar'); if (bar) bar.remove(); }
    } else if (ev.type === 'tool_result') {
      const c = toolCards[ev.call_id];
      if (c) {
        c.className = 'tool-card ' + (ev.ok ? 'ok' : 'err');
        const s = c.querySelector('.tool-state'); s.className = 'tool-state ' + (ev.ok ? 'ok' : 'err');
        s.textContent = ev.denied ? 'Denied' : (ev.ok ? `OK · ${ev.ms}ms` : 'Error');
        const bar = c.querySelector('.approve-bar'); if (bar) bar.remove();
        const o = c.querySelector('.tool-out'); o.style.display = ''; o.textContent = ev.output || '(empty)';
      }
      scrollBottom();
    } else if (ev.type === 'done') {
      stopPrefillTimer(); paintStep(true); updateHud('');
      if (!statsAdded) {
        statsAdded = true;
        const badgeHtml = ev.stopped
          ? `<span class="pill warn">${esc(ev.stopped)}</span> <button class="cont-btn" onclick="sendPrompt('Continue from where you stopped and finish ALL remaining plan steps with real tool verification. Do NOT stop until finish_task is verified.')">▶ Continue</button>`
          : (ev.verified ? `<span class="pill fast">✓ verified complete</span>` : `<span class="pill warn">unverified stop</span> <button class="cont-btn" onclick="sendPrompt('Goal is not yet verified complete. Check unfinished plan steps and keep working with real tools until verified.')">▶ Continue</button>`);
        statsEl.innerHTML = `<span class="pill fast">${ev.steps} step${ev.steps===1?'':'s'}</span><span class="pill">${ev.tool_calls} tool${ev.tool_calls===1?'':'s'}</span>` + (ev.avg_tok_s > 0 ? `<span class="pill">${ev.avg_tok_s.toFixed(1)} tok/s</span>` : '') + `<span class="pill">${(ev.elapsed_s || 0).toFixed(1)}s</span>` + badgeHtml;
        container.appendChild(statsEl);
      }
      if (ev.avg_tok_s > 0) liveSpeedEl.textContent = `${ev.avg_tok_s.toFixed(1)} tok/s`;
      if (finalReply && !msgPushed) { msgPushed = true; state.messages.push({ role: 'assistant', content: finalReply }); }
      finalized = true; state.lastCompletedRunId = state.runId; scrollBottom();
    } else if (ev.type === 'error') {
      stopPrefillTimer(); paintStep(true); updateHud('');
      const d = document.createElement('div'); d.className = 'bubble'; d.innerHTML = `<span style="color:var(--bad)">Error: ${esc(ev.message)}</span>`; container.appendChild(d);
      finalized = true; state.lastCompletedRunId = state.runId; scrollBottom();
    }
  };

  return {
    applyEvent,
    get finalized() { return finalized; },
    markStopped() { stopPrefillTimer(); paintStep(true); updateHud(''); if (!statsAdded) { statsAdded = true; statsEl.innerHTML = '<span class="pill warn">stopped</span>'; container.appendChild(statsEl); } finalized = true; state.lastCompletedRunId = state.runId; },
    markLost(msg) { stopPrefillTimer(); paintStep(true); updateHud(''); const d = document.createElement('div'); d.className = 'bubble'; d.innerHTML = `<span style="color:var(--warn)">${esc(msg)}</span>`; container.appendChild(d); finalized = true; },
  };
}

function sleepInterruptible(ms) {
  return new Promise(resolve => {
    const t = setTimeout(() => { state.reconnectWake = null; resolve(); }, ms);
    state.reconnectWake = () => { clearTimeout(t); state.reconnectWake = null; resolve(); };
  });
}

async function followRun(runId, view, replayInitial = false) {
  let attempt = 0, replayPass = replayInitial;
  while (!state.userAborted && !view.finalized) {
    const streamAbort = new AbortController(); state.streamAbort = streamAbort;
    try {
      const resp = await fetch(`/api/agent/events?run_id=${encodeURIComponent(runId)}&since=${state.lastIdx + 1}`, {
        headers: state.pin ? { 'X-Pin': state.pin } : {}, cache: 'no-store', signal: streamAbort.signal,
      });
      if (resp.status === 404) { view.markLost('Run no longer available.'); return; }
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      attempt = 0;
      const reader = resp.body.getReader(), dec = new TextDecoder(); let buf = '';
      while (true) {
        const { value, done } = await reader.read(); if (done) break;
        buf += dec.decode(value, { stream: true }); const lines = buf.split('\n'); buf = lines.pop() || '';
        for (const raw of lines) {
          const line = raw.trim(); if (!line.startsWith('data:')) continue;
          const data = line.slice(5).trim(); if (data === '[DONE]') { replayPass = false; continue; }
          let ev; try { ev = JSON.parse(data); } catch { continue; }
          if (typeof ev.idx === 'number') { if (ev.idx <= state.lastIdx) continue; state.lastIdx = ev.idx; }
          view.applyEvent(ev, replayPass);
        }
        replayPass = false;
      }
      if (view.finalized) return;
    } catch (err) {
      if (state.userAborted) { view.markStopped(); return; }
      if (err && err.name === 'AbortError') { attempt = 0; replayPass = true; continue; }
      dotEl.className = 'dot'; statusEl.textContent = 'Reconnecting to background agent…'; liveSpeedEl.textContent = 'syncing…';
    } finally { if (state.streamAbort === streamAbort) state.streamAbort = null; }
    if (state.userAborted) { view.markStopped(); return; }
    try {
      const ar = await fetch(`/api/agent/active?run_id=${encodeURIComponent(runId)}`, { headers: state.pin ? { 'X-Pin': state.pin } : {}, cache: 'no-store' });
      if (ar.ok && (await ar.json()).status === 'none') { view.markLost('Run ended or server restarted.'); return; }
    } catch {}
    attempt++;
    await sleepInterruptible(Math.min(2500, 300 * Math.pow(1.45, Math.min(attempt, 6))));
    replayPass = true;
  }
}

async function runAgent(container) {
  const maxSteps = +stepsSel.value;
  const view = createRunView(container, maxSteps);
  try {
    const p = saveParams();
    const startResp = await fetch('/api/agent/start', {
      method: 'POST', headers: headers(),
      body: JSON.stringify({
        messages: state.messages, workspace: wsSel.value, approval: state.approval,
        max_tokens: +maxSel.value, max_steps: maxSteps, effort: effortSel.value,
        temperature: p.temperature, top_p: p.top_p, repeat_penalty: p.repeat_penalty,
        auto_verify: p.auto_verify, auto_team: p.auto_team, custom_system: p.custom_system,
      }),
    });
    if (!startResp.ok) throw new Error(`HTTP ${startResp.status}: ${await startResp.text()}`);
    const started = await startResp.json();
    state.runId = started.run_id; state.lastIdx = -1;
    await followRun(started.run_id, view, false);
  } catch (err) {
    if (state.userAborted) view.markStopped();
    else { const d = document.createElement('div'); d.className = 'bubble'; d.innerHTML = `<span style="color:var(--bad)">Error: ${esc(err.message)}</span>`; container.appendChild(d); }
  }
}

async function tryResumeActiveRun() {
  if (state.busy || state.resuming) return;
  state.resuming = true;
  try {
    const r = await fetch('/api/agent/active', { headers: state.pin ? { 'X-Pin': state.pin } : {}, cache: 'no-store' });
    if (!r.ok) return;
    const active = await r.json();
    if (!active.run_id || active.status === 'none') return;
    const isLive = active.status === 'running' || active.status === 'queued';
    const shouldRestoreDone = (state.messages.length === 0 && active.event_count > 0 && active.run_id !== state.lastCompletedRunId);
    if (!isLive && !shouldRestoreDone) return;
    if (emptyEl) emptyEl.style.display = 'none';
    if (state.messages.length === 0 && Array.isArray(active.messages) && active.messages.length) {
      state.messages = active.messages.slice();
      for (const m of active.messages) {
        if (m.role === 'user') addUser(m.content || '');
        else if (m.role === 'assistant' && m.content) {
          const w = document.createElement('div'); w.className = 'msg assistant';
          const b = document.createElement('div'); b.className = 'bubble'; b.innerHTML = renderRich(m.content || '');
          w.appendChild(b); chatEl.appendChild(w);
        }
      }
      scrollBottom(true);
    }
    if (active.workspace && [...wsSel.options].some(o => o.value === active.workspace)) wsSel.value = active.workspace;
    const container = document.createElement('div'); container.className = 'msg assistant';
    chatEl.appendChild(container); scrollBottom();
    const view = createRunView(container, active.max_steps || 0);
    state.runId = active.run_id; state.lastIdx = -1; state.userAborted = false;
    if (isLive) { setBusy(true); liveSpeedEl.textContent = 'resuming…'; }
    await followRun(active.run_id, view, true);
    state.streamAbort = null; state.reconnectWake = null; state.userAborted = false;
    if (isLive) setBusy(false);
    checkHealth();
  } catch {} finally { state.resuming = false; }
}

sendBtn.addEventListener('click', () => { if (state.busy) cancelActive(); else sendPrompt(); });
steerBtn.addEventListener('click', sendSteer);
inputEl.addEventListener('input', () => { inputEl.style.height = 'auto'; inputEl.style.height = Math.min(inputEl.scrollHeight, 150) + 'px'; });
inputEl.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey && window.innerWidth > 768) {
    e.preventDefault();
    if (state.busy && state.mode === 'agent') sendSteer();
    else sendPrompt();
  }
  if (e.key === 'Escape' && state.busy) cancelActive();
});
document.getElementById('newBtn').addEventListener('click', resetChat);
document.getElementById('newBtnSide').addEventListener('click', resetChat);
document.querySelectorAll('.chip').forEach(b => b.addEventListener('click', () => sendPrompt(b.dataset.p)));
function onResumeVisible() {
  checkHealth();
  if (state.busy && state.streamAbort) state.streamAbort.abort();
  else if (state.busy && state.reconnectWake) state.reconnectWake();
  else if (!state.busy) tryResumeActiveRun();
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) onResumeVisible(); });
window.addEventListener('pageshow', (e) => { if (e.persisted) onResumeVisible(); });
refreshSessions(); checkHealth(); tryResumeActiveRun(); setInterval(checkHealth, 8000);
</script>
</body>
</html>
"""


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 25

    def log_message(self, fmt, *args):
        pass

    def _auth_ok(self):
        return (not CHAT_PIN) or (self.headers.get("X-Pin", "").strip() == CHAT_PIN)

    def _send_bytes(self, code, data, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if data:
            self.wfile.write(data)

    def _start_sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _emit(self, obj):
        self.wfile.write(f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.wfile.flush()

    def do_HEAD(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send_bytes(200, b"", "text/html; charset=utf-8")
        else:
            self._send_bytes(404, b"", "text/plain")

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        if path in ("/", "/index.html"):
            self._send_bytes(200, HTML.replace("__HOME__", str(HOME_DIR)).encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/tasks":
            self._send_bytes(200, json.dumps(SESSIONS.list_bg()).encode(), "application/json")
            return
        if path == "/api/tasks/log":
            tid = (qs.get("id") or [""])[0]
            log = SESSIONS.get_bg_log(tid)
            self._send_bytes(200, json.dumps({"id": tid, "log": log or ""}).encode(), "application/json")
            return
        if path == "/api/memory":
            self._send_bytes(200, json.dumps(load_memory(), ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if path == "/api/sessions":
            self._send_bytes(200, json.dumps(list_saved_sessions(), ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if path == "/api/sessions/get":
            sid = safe_session_id((qs.get("id") or [""])[0])
            p = SESSIONS_DIR / f"{sid}.json"
            if not p.is_file():
                self._send_bytes(404, b'{"error":"not found"}', "application/json")
                return
            self._send_bytes(200, p.read_bytes(), "application/json")
            return
        if path == "/api/files":
            ws = str(Path((qs.get("ws") or [DEFAULT_WORKSPACE])[0]).expanduser().resolve())
            rel = (qs.get("path") or ["."])[0]
            target = resolve_path(ws, rel)
            if not str(target).startswith(ws):
                self._send_bytes(403, b'{"error":"outside workspace"}', "application/json")
                return
            if not target.exists():
                self._send_bytes(404, b'{"error":"not found"}', "application/json")
                return
            if target.is_file():
                try:
                    raw = target.read_text(encoding="utf-8", errors="replace")[:40000]
                    numbered = "\n".join(f"{i:>4}: {line}" for i, line in enumerate(raw.splitlines(), 1))
                    parent = str(target.parent.relative_to(ws)) if target.parent != Path(ws) else "."
                    self._send_bytes(200, json.dumps({"type": "file", "name": target.name, "path": str(target), "parent": parent, "content": numbered}).encode("utf-8"), "application/json")
                except Exception as e:
                    self._send_bytes(500, json.dumps({"error": str(e)}).encode(), "application/json")
                return
            entries = []
            for e in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:200]:
                try:
                    entries.append({"name": e.name, "dir": e.is_dir(), "rel": str(e.relative_to(ws)), "size": e.stat().st_size if e.is_file() else 0})
                except Exception:
                    continue
            cur_rel = str(target.relative_to(ws)) if target != Path(ws) else "."
            parent = str(target.parent.relative_to(ws)) if target != Path(ws) and target.parent != Path(ws) else "."
            self._send_bytes(200, json.dumps({"type": "dir", "rel": cur_rel, "parent": parent, "entries": entries}).encode("utf-8"), "application/json")
            return
        if path == "/api/health":
            try:
                with urllib.request.urlopen(UPSTREAM + "/health", timeout=4) as r:
                    d = json.loads(r.read().decode())
                    d["pin_required"] = bool(CHAT_PIN)
                    d["bg_tasks"] = sum(1 for t in SESSIONS.list_bg() if t["status"] == "running")
                    d["active_agent"] = SESSIONS.has_active_run()
                    d["autoperf"] = AUTOPERF_STATE_FILE.read_text(encoding="utf-8").strip().split()[0] if AUTOPERF_STATE_FILE.is_file() else ""
                    d["version"] = "4.1"
                    self._send_bytes(r.status, json.dumps(d).encode(), "application/json")
            except urllib.error.HTTPError as e:
                self._send_bytes(e.code, e.read(), "application/json")
            except Exception as e:
                self._send_bytes(503, json.dumps({"status": "error", "error": str(e)}).encode(), "application/json")
            return
        if path == "/api/agent/active":
            if not self._auth_ok():
                self._send_bytes(401, json.dumps({"error": "invalid PIN"}).encode(), "application/json")
                return
            rid = (qs.get("run_id") or [None])[0]
            self._send_bytes(200, json.dumps(SESSIONS.active_summary(rid), ensure_ascii=False).encode("utf-8"), "application/json")
            return
        if path == "/api/agent/events":
            if not self._auth_ok():
                self._send_bytes(401, json.dumps({"error": "invalid PIN"}).encode(), "application/json")
                return
            rid = (qs.get("run_id") or [None])[0] or SESSIONS.last_run_id
            try:
                since = max(0, int((qs.get("since") or ["0"])[0]))
            except Exception:
                since = 0
            self._stream_run_events(rid, since)
            return
        self._send_bytes(404, b"not found", "text/plain")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length > 0 else b""
        if not self._auth_ok():
            self._send_bytes(401, json.dumps({"error": "invalid PIN"}).encode(), "application/json")
            return

        if path == "/api/cancel":
            rid = None
            try:
                rid = json.loads(body.decode("utf-8")).get("run_id") if body else None
            except Exception:
                pass
            ok = SESSIONS.cancel(rid)
            log_event(f"CANCEL run_id={rid} ok={ok}")
            self._send_bytes(200, json.dumps({"cancelled": ok}).encode(), "application/json")
            return

        if path == "/api/approve":
            try:
                obj = json.loads(body.decode("utf-8"))
                ok = SESSIONS.resolve_approval(obj.get("run_id"), obj.get("call_id"), obj.get("allow", False))
                self._send_bytes(200, json.dumps({"ok": ok}).encode(), "application/json")
            except Exception as e:
                self._send_bytes(400, json.dumps({"error": str(e)}).encode(), "application/json")
            return

        if path == "/api/tasks/kill":
            try:
                tid = json.loads(body.decode("utf-8")).get("task_id", "")
                ok, msg = SESSIONS.kill_bg(tid)
                self._send_bytes(200, json.dumps({"ok": ok, "message": msg}).encode(), "application/json")
            except Exception as e:
                self._send_bytes(400, json.dumps({"error": str(e)}).encode(), "application/json")
            return

        if path == "/api/sessions/save":
            try:
                obj = json.loads(body.decode("utf-8"))
                sid = safe_session_id(obj.get("id"))
                data = {
                    "id": sid,
                    "title": str(obj.get("title") or "Session")[:80],
                    "workspace": obj.get("workspace") or DEFAULT_WORKSPACE,
                    "messages": (obj.get("messages") or [])[-80:],
                    "updated_at": time.time(),
                }
                tmp = SESSIONS_DIR / f"{sid}.json.tmp"
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, SESSIONS_DIR / f"{sid}.json")
                self._send_bytes(200, json.dumps({"ok": True, "id": sid}).encode(), "application/json")
            except Exception as e:
                self._send_bytes(400, json.dumps({"error": str(e)}).encode(), "application/json")
            return

        if path == "/api/sessions/delete":
            try:
                sid = safe_session_id(json.loads(body.decode("utf-8")).get("id"))
                (SESSIONS_DIR / f"{sid}.json").unlink(missing_ok=True)
                self._send_bytes(200, b'{"ok":true}', "application/json")
            except Exception as e:
                self._send_bytes(400, json.dumps({"error": str(e)}).encode(), "application/json")
            return

        if path == "/api/chat":
            log_event(f"CHAT req from {self.client_address[0]}")
            req = urllib.request.Request(
                UPSTREAM + "/v1/chat/completions", data=body,
                headers={"Content-Type": "application/json", "X-Priority": "interactive"}, method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=600) as r:
                    self._start_sse()
                    while True:
                        chunk = r.readline()
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
            except urllib.error.HTTPError as e:
                self._send_bytes(e.code, e.read(), "application/json")
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                log_event("CHAT client disconnected")
                if not SESSIONS.has_active_run():
                    SESSIONS.cancel()
            except Exception as e:
                self._send_bytes(502, json.dumps({"error": str(e)}).encode(), "application/json")
            return

        if path == "/api/agent/clear":
            cleared = SESSIONS.clear_last_run()
            self._send_bytes(200, json.dumps({"cleared": cleared}).encode(), "application/json")
            return

        if path == "/api/agent/steer":
            try:
                obj = json.loads(body.decode("utf-8"))
                ok, info = SESSIONS.steer(obj.get("run_id"), obj.get("message"))
                self._send_bytes(200 if ok else 400, json.dumps({"ok": ok, "run_id": info if ok else None, "error": None if ok else info}).encode(), "application/json")
            except Exception as e:
                self._send_bytes(400, json.dumps({"ok": False, "error": str(e)}).encode(), "application/json")
            return

        if path == "/api/agent/start":
            try:
                obj = json.loads(body.decode("utf-8"))
            except Exception as e:
                self._send_bytes(400, json.dumps({"error": f"bad json: {e}"}).encode(), "application/json")
                return
            run_id = self._start_detached_agent(obj)
            self._send_bytes(200, json.dumps({"run_id": run_id, "status": "queued", "event_count": 0}).encode(), "application/json")
            return

        if path == "/api/agent":
            try:
                obj = json.loads(body.decode("utf-8"))
            except Exception as e:
                self._send_bytes(400, json.dumps({"error": f"bad json: {e}"}).encode(), "application/json")
                return
            run_id = self._start_detached_agent(obj)
            self._stream_run_events(run_id, 0)
            return

        self._send_bytes(404, b"not found", "text/plain")

    def _stream_run_events(self, run_id, since_idx=0):
        run = SESSIONS.get_run(run_id) if run_id else None
        if not run:
            self._send_bytes(404, json.dumps({"error": f"run not found: {run_id}"}).encode(), "application/json")
            return
        cond = run["cond"]
        cursor = since_idx
        try:
            self._start_sse()
            first_batch = True
            while True:
                evs, done = SESSIONS.get_events_since(run["run_id"], cursor)
                if evs is None:
                    break
                mark_replay = first_batch and len(evs) > 1
                first_batch = False
                for ev in evs:
                    if mark_replay:
                        ev_out = dict(ev)
                        ev_out["replay"] = True
                        self._emit(ev_out)
                    else:
                        self._emit(ev)
                    cursor = max(cursor, ev.get("idx", cursor) + 1)
                if done:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    break
                with cond:
                    evs_check, done_check = SESSIONS.get_events_since(run["run_id"], cursor)
                    if not evs_check and not done_check:
                        cond.wait(timeout=1.0)
                        evs_check, done_check = SESSIONS.get_events_since(run["run_id"], cursor)
                if not evs_check and not done_check:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            log_event(f"SSE VIEWER DETACHED {run['run_id']} cursor={cursor} (agent continues)")

    def _start_detached_agent(self, obj):
        workspace = str(Path(obj.get("workspace") or DEFAULT_WORKSPACE).expanduser().resolve())
        os.makedirs(workspace, exist_ok=True)
        approval = obj.get("approval", "auto")
        max_tokens = min(16384, max(256, int(obj.get("max_tokens") or 4096)))
        raw_steps = obj.get("max_steps")
        max_steps = 0 if (raw_steps is None or int(raw_steps) <= 0) else int(raw_steps)
        effort = obj.get("effort") or "off"
        auto_verify = bool(obj.get("auto_verify", True))
        auto_team = bool(obj.get("auto_team", True))
        custom_system = str(obj.get("custom_system") or "").strip()[:4000]
        gen_params = {
            "temperature": obj.get("temperature"),
            "top_p": obj.get("top_p"),
            "repeat_penalty": obj.get("repeat_penalty"),
        }
        raw_msgs = obj.get("messages") or []
        last_user = next((str(m.get("content", "")) for m in reversed(raw_msgs) if m.get("role") == "user"), "")

        extra_policies = (AUTO_TEAM_POLICY if auto_team else "") + (f"\n\nUSER CUSTOM INSTRUCTIONS:\n{custom_system}" if custom_system else "")
        convo = [{"role": "system", "content": AGENT_SYSTEM_PROMPT.format(workspace=workspace, extra_policies=extra_policies)}]
        saved_msgs = []
        for m in raw_msgs:
            if m.get("role") in ("user", "assistant"):
                item = {"role": m["role"], "content": str(m.get("content", ""))}
                convo.append(item)
                saved_msgs.append(item)

        # Carry over unfinished plan state if continuing in the same session
        prev_plan = None
        if SESSIONS.last_run_id:
            p_cand = SESSIONS.get_plan(SESSIONS.last_run_id)
            if p_cand and isinstance(p_cand.get("steps"), list):
                if any(s.get("status") not in ("done", "skipped") for s in p_cand["steps"]):
                    prev_plan = p_cand

        run_id = "run-" + uuid.uuid4().hex[:10]
        client_ip = self.client_address[0]
        run_info = SESSIONS.start_run(run_id, workspace=workspace, approval=approval, max_steps=max_steps, messages=saved_msgs, client_ip=client_ip)
        cancel_ev = run_info["cancel"]
        log_event(f"AGENT START {run_id} from={client_ip} steps={'INDEFINITE' if max_steps == 0 else max_steps} verify={auto_verify} team={auto_team} carry_plan={bool(prev_plan)} effort={effort} approval={approval} ws={workspace} prompt={last_user[:100]!r}")

        def worker():
            t_run = time.perf_counter()
            emit = lambda ev: SESSIONS.emit(run_id, ev)
            try:
                emit({"type": "run_start", "run_id": run_id, "workspace": workspace, "max_steps": max_steps})
                if prev_plan:
                    convo.append({
                        "role": "user",
                        "content": "[CARRIED OVER UNFINISHED PLAN FROM PREVIOUS TURN — keep executing remaining steps until all are done/skipped]:\n" + json.dumps(prev_plan, ensure_ascii=False),
                    })
                    emit({"type": "plan", "plan": prev_plan})
                if not SESSIONS.agent_lock.acquire(blocking=False):
                    emit({"type": "subagent", "status": "tool", "step": 0, "tool": "queued (waiting for previous run)", "ok": True})
                    SESSIONS.agent_lock.acquire()
                try:
                    if cancel_ev.is_set():
                        emit({"type": "done", "steps": 0, "tool_calls": 0, "avg_tok_s": 0.0, "elapsed_s": time.perf_counter() - t_run, "stopped": "cancelled", "verified": False})
                        SESSIONS.finish_run(run_id, "cancelled")
                        return
                    SESSIONS.set_status(run_id, "running")
                    stopped_reason = run_agent_loop(
                        run_id, cancel_ev, convo, workspace, approval, max_tokens, max_steps,
                        effort, last_user, t_run, emit,
                        auto_verify=auto_verify, gen_params=gen_params,
                    )
                    SESSIONS.finish_run(run_id, "cancelled" if stopped_reason == "cancelled" else "done")
                finally:
                    SESSIONS.agent_lock.release()
            except Exception as e:
                log_event(f"AGENT ERROR {run_id}: {e}")
                emit({"type": "error", "message": str(e)})
                SESSIONS.finish_run(run_id, "error")

        threading.Thread(target=worker, name=f"agent-{run_id}", daemon=True).start()
        return run_id


def run_agent_loop(run_id, cancel_ev, convo, workspace, approval, max_tokens, max_steps, effort, last_user, t_run, emit, auto_verify=True, gen_params=None):
    total_tools = 0
    tps_samples = []
    recent_results = []
    stopped_reason = None
    verified_complete = False
    steps_done = 0
    step = 0
    no_tool_nudges = 0
    trunc_retries = 0
    consec_errors = 0
    critic_finish_rejects = 0
    recent_sigs = []

    while True:
        if max_steps > 0 and step >= max_steps:
            stopped_reason = f"max steps ({max_steps})"
            break
        if cancel_ev.is_set():
            stopped_reason = "cancelled"
            break
        step += 1

        # Incorporate any live mid-task user instructions before starting this step
        pending_steer = SESSIONS.drain_inbox(run_id)
        if pending_steer:
            st_text = "\n".join(f"- {s['text']}" for s in pending_steer)
            convo.append({
                "role": "user",
                "content": f"[LIVE USER INSTRUCTION MID-TASK — incorporate this seamlessly into your ongoing work without losing progress or breaking prior steps]:\n{st_text}",
            })
            emit({"type": "steer_applied", "step": step, "ids": [s["id"] for s in pending_steer], "count": len(pending_steer)})
            log_event(f"STEER_APPLIED {run_id} step={step} count={len(pending_steer)}")

        before_chars = sum(len(str(m.get("content", ""))) for m in convo)
        convo, did_compact = compact_convo(convo, plan_state=SESSIONS.get_plan(run_id))
        if did_compact:
            after_chars = sum(len(str(m.get("content", ""))) for m in convo)
            log_event(f"COMPACT {run_id} step={step} {before_chars}->{after_chars} chars")
            emit({"type": "compact", "before_k": round(before_chars / 1000), "after_k": round(after_chars / 1000)})

        steps_done = step
        emit({"type": "step_start", "step": step})

        def on_delta(kind, text):
            if not cancel_ev.is_set():
                emit({"type": "delta", "step": step, "kind": kind, "text": text})

        try:
            content, reasoning, timings = stream_llm(convo, max_tokens, effort, on_delta, cancel_ev, params=gen_params)
            consec_errors = 0
        except Exception as llm_err:
            consec_errors += 1
            emit({"type": "step_end", "step": step, "tok_s": 0.0, "final": False})
            log_event(f"LLM_ERR {run_id} step={step} ({consec_errors}/{MAX_CONSEC_ERRORS}): {llm_err}")
            if consec_errors >= MAX_CONSEC_ERRORS:
                stopped_reason = f"stalled ({consec_errors} LLM errors)"
                break
            emit({"type": "subagent", "status": "tool", "step": step, "tool": f"retrying after LLM error ({consec_errors})", "ok": False})
            time.sleep(min(5, consec_errors))
            continue

        tps = float(timings.get("predicted_per_second") or 0.0)
        pred_n = int(timings.get("predicted_n") or 0)
        if tps > 0:
            tps_samples.append(tps)

        if cancel_ev.is_set():
            emit({"type": "step_end", "step": step, "tok_s": tps, "final": False})
            stopped_reason = "cancelled"
            break

        calls = parse_tool_calls(content)
        if not calls:
            lower = (content or "").lower()
            stripped = (content or "").strip()
            # 1. Always absorb late live steer first
            late_steer = SESSIONS.drain_inbox(run_id)
            if late_steer:
                st_text = "\n".join(f"- {s['text']}" for s in late_steer)
                emit({"type": "step_end", "step": step, "tok_s": tps, "final": False})
                emit({"type": "steer_applied", "step": step, "ids": [s["id"] for s in late_steer], "count": len(late_steer)})
                log_event(f"STEER_APPLIED {run_id} step={step} (pre-finish) count={len(late_steer)}")
                convo.append({"role": "assistant", "content": content})
                convo.append({
                    "role": "user",
                    "content": f"[LIVE USER INSTRUCTION ARRIVED — do NOT stop yet, handle this now]:\n{st_text}",
                })
                no_tool_nudges = 0
                continue

            # 2. Recover from empty turn, unclosed tag, trailing colon, or token truncation
            has_unclosed_tag = ("<tool_call" in lower and "</tool_call>" not in lower) or ("<function=" in lower and "</function>" not in lower)
            hit_limit = pred_n >= max_tokens - 6
            is_empty = not stripped
            trailing_colon = stripped.endswith(":") and len(stripped) < 1200
            if trunc_retries < 5 and (is_empty or hit_limit or has_unclosed_tag or trailing_colon):
                trunc_retries += 1
                emit({"type": "step_end", "step": step, "tok_s": tps, "final": False})
                why = "empty turn" if is_empty else f"truncated ({pred_n} tok)"
                emit({"type": "subagent", "status": "tool", "step": step, "tool": f"auto-continue: {why}", "ok": True})
                convo.append({"role": "assistant", "content": content})
                convo.append({
                    "role": "user",
                    "content": 'Your previous turn stopped before emitting a complete <tool_call>. Do NOT explain — emit the next complete <tool_call>...</tool_call> block RIGHT NOW (or finish_task ONLY if ALL plan steps are genuinely done & verified).',
                })
                continue

            # 3. NEVER stop if update_plan still has pending / in_progress / failed steps!
            unfinished = pending_plan_titles(run_id)
            if unfinished and no_tool_nudges < MAX_NO_TOOL_NUDGES:
                no_tool_nudges += 1
                emit({"type": "step_end", "step": step, "tok_s": tps, "final": False})
                emit({"type": "subagent", "status": "tool", "step": step, "tool": f"auto-continue: {len(unfinished)} plan step(s) left", "ok": True})
                log_event(f"GATE_PLAN {run_id} step={step} unfinished={len(unfinished)} nudge={no_tool_nudges}")
                convo.append({"role": "assistant", "content": content})
                convo.append({
                    "role": "user",
                    "content": (
                        "STOP REJECTED — your plan still has unfinished step(s):\n- "
                        + "\n- ".join(unfinished[:10])
                        + "\nExecute the next step RIGHT NOW with a real <tool_call> (and update_plan when done). Do NOT stop until all steps are verified done."
                    ),
                })
                continue

            # 4. NEVER stop if the message literally ANNOUNCED an action ("Let me run...", "I will write...")!
            announces_action = bool(INTENT_TO_ACT_RE.search(stripped[-360:])) or (step == 1 and bool(ACTION_HINT_RE.search(last_user)))
            if announces_action and no_tool_nudges < MAX_NO_TOOL_NUDGES:
                no_tool_nudges += 1
                emit({"type": "step_end", "step": step, "tok_s": tps, "final": False})
                emit({"type": "subagent", "status": "tool", "step": step, "tool": f"auto-continue: announced action without tool (nudge {no_tool_nudges})", "ok": True})
                log_event(f"GATE_INTENT {run_id} step={step} nudge={no_tool_nudges}")
                convo.append({"role": "assistant", "content": content})
                convo.append({
                    "role": "user",
                    "content": "STOP REJECTED — you announced your next action without emitting a <tool_call>. Do NOT narrate! Emit the actual <tool_call> RIGHT NOW and execute it.",
                })
                continue

            # 5. Independent QA Critic Verification Gate (when Auto-Verify is ON)
            if auto_verify and ACTION_HINT_RE.search(last_user) and no_tool_nudges < MAX_NO_TOOL_NUDGES:
                emit({"type": "subagent", "status": "tool", "step": step, "tool": "QA critic verifying goal…", "ok": True})
                ok_done, gap = verify_completion(last_user, content, SESSIONS.get_plan(run_id), recent_results, cancel_ev, params=gen_params)
                if not ok_done:
                    no_tool_nudges += 1
                    emit({"type": "step_end", "step": step, "tok_s": tps, "final": False})
                    emit({"type": "subagent", "status": "tool", "step": step, "tool": f"critic: CONTINUE — {gap[:80]}", "ok": False})
                    log_event(f"GATE_CRITIC {run_id} step={step} CONTINUE: {gap[:140]}")
                    convo.append({"role": "assistant", "content": content})
                    convo.append({
                        "role": "user",
                        "content": f"QA CRITIC REJECTED PREMATURE STOP — the goal is NOT yet complete.\nNext required action: {gap or 'Execute the remaining steps with real tools and verify.'}\nEmit the <tool_call> RIGHT NOW and keep going until verified, then call finish_task.",
                    })
                    continue
                verified_complete = True
            elif not unfinished and no_tool_nudges >= MAX_NO_TOOL_NUDGES:
                stopped_reason = f"unverified stop ({MAX_NO_TOOL_NUDGES} nudges without tool call)"

            SESSIONS.set_final_reply(run_id, content)
            emit({"type": "step_end", "step": step, "tok_s": tps, "final": True})
            break

        trunc_retries = 0
        no_tool_nudges = 0
        emit({"type": "step_end", "step": step, "tok_s": tps, "final": False})
        result_blocks = []
        loop_warn = False
        finish_accepted = False
        finish_summary = ""

        for name, args in calls:
            if cancel_ev.is_set():
                stopped_reason = "cancelled"
                break
            sig = f"{name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)[:240]}"
            recent_sigs.append(sig)
            if len(recent_sigs) > 8:
                recent_sigs.pop(0)
            if recent_sigs.count(sig) >= 3:
                loop_warn = True

            total_tools += 1
            call_id = "tc-" + uuid.uuid4().hex[:8]
            needs_approval = (approval != "auto") and (name not in READ_ONLY_TOOLS)
            log_event(f"TOOL {run_id} step={step} {name} args={str(args)[:120]} approve={needs_approval}")
            emit({"type": "tool_pending", "run_id": run_id, "call_id": call_id, "name": name, "args": args, "needs_approval": needs_approval})

            denied = False
            if needs_approval:
                ev, holder = SESSIONS.register_approval(run_id, call_id)
                waited = 0
                while not ev.is_set() and not cancel_ev.is_set() and waited < APPROVAL_WAIT_SECS:
                    ev.wait(timeout=1.0)
                    waited += 1
                if cancel_ev.is_set():
                    stopped_reason = "cancelled"
                    emit({"type": "tool_result", "call_id": call_id, "ok": False, "denied": True, "ms": 0, "output": "Cancelled"})
                    break
                if not holder["allow"]:
                    denied = True
                    ok, output, ms = False, "User denied this tool call.", 0
                    emit({"type": "tool_result", "call_id": call_id, "ok": False, "denied": True, "ms": 0, "output": output})
                else:
                    emit({"type": "tool_running", "call_id": call_id})

            if not denied:
                t_tool = time.perf_counter()
                ok, output = exec_tool(name, args, workspace, run_id, cancel_ev, emit_fn=emit)
                ms = int((time.perf_counter() - t_tool) * 1000)
                log_event(f"RESULT {run_id} {name} ok={ok} ms={ms} len={len(output)}")
                emit({"type": "tool_result", "call_id": call_id, "ok": ok, "denied": False, "ms": ms, "output": output})

            if name == "finish_task" and ok:
                # Double-check with QA Critic before honoring finish_task (cap rejects so valid completions never spin)
                if auto_verify and not cancel_ev.is_set() and critic_finish_rejects < 2:
                    emit({"type": "subagent", "status": "tool", "step": step, "tool": "QA critic verifying finish_task…", "ok": True})
                    ok_done, gap = verify_completion(last_user, str(args.get("summary") or "") + "\n" + str(args.get("evidence") or ""), SESSIONS.get_plan(run_id), recent_results, cancel_ev, params=gen_params)
                    if not ok_done:
                        critic_finish_rejects += 1
                        ok = False
                        output = f"FINISH_REJECTED by QA Critic — goal is NOT yet complete. Next required action: {gap or 'Keep working and verify.'}"
                        emit({"type": "subagent", "status": "tool", "step": step, "tool": f"critic rejected finish: {gap[:80]}", "ok": False})
                    else:
                        finish_accepted = True
                        verified_complete = True
                        finish_summary = str(args.get("summary") or "")
                else:
                    finish_accepted = True
                    verified_complete = True
                    finish_summary = str(args.get("summary") or "")

            recent_results.append(f"[{name}] ok={ok}: {output[:900]}")
            if len(recent_results) > 12:
                recent_results.pop(0)
            result_blocks.append(f'<tool_result name="{name}" ok="{str(ok).lower()}">\n{output}\n</tool_result>')

        if stopped_reason == "cancelled":
            break
        if finish_accepted:
            if finish_summary:
                SESSIONS.set_final_reply(run_id, finish_summary)
            break
        convo.append({"role": "assistant", "content": content})
        mid_steer = SESSIONS.drain_inbox(run_id)
        mid_extra = ""
        if mid_steer:
            mid_extra = "\n\n[LIVE USER INSTRUCTION MID-TASK — incorporate this now without losing progress]:\n" + "\n".join(f"- {s['text']}" for s in mid_steer)
            emit({"type": "steer_applied", "step": step, "ids": [s["id"] for s in mid_steer], "count": len(mid_steer)})
            log_event(f"STEER_APPLIED {run_id} step={step} (post-tool) count={len(mid_steer)}")
        nudge_extra = "\nNOTE: You repeated the same tool call 3x — change strategy, try a different approach or spawn a specialist agent!" if loop_warn else ""
        convo.append({
            "role": "user",
            "content": "\n\n".join(result_blocks) + mid_extra + nudge_extra + "\nKeep going indefinitely until the ENTIRE goal is verified complete. Only call finish_task once ALL plan steps are done with real evidence.",
        })

    avg_tps = sum(tps_samples) / len(tps_samples) if tps_samples else 0.0
    log_event(f"AGENT DONE {run_id} steps={steps_done} tools={total_tools} avg_tps={avg_tps:.2f} dt={time.perf_counter()-t_run:.2f}s verified={verified_complete} stopped={stopped_reason}")
    emit({
        "type": "done",
        "steps": steps_done,
        "tool_calls": total_tools,
        "avg_tok_s": avg_tps,
        "elapsed_s": time.perf_counter() - t_run,
        "stopped": stopped_reason,
        "verified": verified_complete,
    })
    return stopped_reason


def main():
    srv = QuietThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    log_event(f"Qwen 4 Studio v4.1 listening on http://{LISTEN_HOST}:{LISTEN_PORT} -> {UPSTREAM} (ws={DEFAULT_WORKSPACE}, indefinite=ON, completion_gate=ON, qa_critic=ON, n_agents=ON, concurrency={AGENT_CONCURRENCY}, depth={MAX_SUBAGENT_DEPTH})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
