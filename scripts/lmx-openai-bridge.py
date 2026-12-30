#!/usr/bin/env python3
"""Hardened OpenAI-compatible HTTP bridge over LocalMaxxer's lmx-engine serve IPC."""

import html as html_mod
import json
import os
import queue
import re
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = os.environ.get("LMX_HOST", "127.0.0.1")
PORT = int(os.environ.get("LMX_PORT", "3982"))
BIN = os.environ.get("LMX_BIN", str(os.path.expanduser("~/.local/bin/lmx-engine")))
MODELS_DIR = os.environ.get("LMX_MODELS", str(os.path.expanduser("~/models/lmx-root")))
MODEL_ID = os.environ.get("LMX_MODEL_ID", "qwen4-35b-a3b")
ALIAS = os.environ.get("LMX_ALIAS", "Qwen4-35B-A3B-Uncensored-AD-Q4_K_M")
CONTEXT = int(os.environ.get("LMX_CTX", "32768"))
TURBO = os.environ.get("LMX_TURBO_ON", "1") != "0"
BG_COOLDOWN_S = float(os.environ.get("LMX_BG_COOLDOWN_S", "30"))
BG_MAX_TOKENS = int(os.environ.get("LMX_BG_MAX_TOKENS", "1536"))


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class LmxBackend:
    def __init__(self):
        self.write_lock = threading.Lock()
        self.gen_lock = threading.Lock()
        self.pending = {}
        self.pending_lock = threading.Lock()
        self.ready = threading.Event()
        self.loaded = False
        self.turbo_active = False
        self.busy = False
        self.active_gid = None
        self.active_priority = None
        self.preempted_gid = None
        self.last_interactive_ts = 0.0
        self.interactive_waiting = 0
        self.state_lock = threading.Lock()
        self.last_error = None
        self.last_tok_s = 0.0
        self.last_ttft_ms = 0.0
        self.vram_cache = (0.0, 0, 8188, 0)
        self.boot_stats = {}

        env = os.environ.copy()
        env["LMX_MODELS"] = MODELS_DIR
        self.proc = subprocess.Popen(
            [BIN, "serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            bufsize=0,
            env=env,
        )
        threading.Thread(target=self._reader, daemon=True).start()
        self._send({"type": "config", "idle_unload_secs": 0})
        self._send({
            "type": "load",
            "id": "boot",
            "model": MODEL_ID,
            "context": CONTEXT,
            "turbo": TURBO,
        })

    def _send(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        frame = struct.pack("<I", len(body)) + body
        with self.write_lock:
            if self.proc.poll() is not None:
                raise RuntimeError("lmx-engine is not running")
            self.proc.stdin.write(frame)
            self.proc.stdin.flush()

    def _read_exact(self, n):
        chunks = []
        rem = n
        while rem > 0:
            c = self.proc.stdout.read(rem)
            if not c:
                return None
            chunks.append(c)
            rem -= len(c)
        return b"".join(chunks)

    def _reader(self):
        while True:
            hdr = self._read_exact(4)
            if not hdr:
                break
            n = struct.unpack("<I", hdr)[0]
            if n > 16 * 1024 * 1024:
                print(f"[bridge] bad frame size {n}", flush=True)
                break
            body = self._read_exact(n)
            if not body:
                break
            try:
                msg = json.loads(body.decode("utf-8"))
            except Exception:
                continue
            mtype = msg.get("type")
            mid = msg.get("id")
            if mtype == "log":
                print(f"[lmx] {msg.get('level', 'info')}: {msg.get('message', '')}", flush=True)
                continue
            if mid == "boot" and mtype in ("model_state", "error"):
                if mtype == "error":
                    self.last_error = msg.get("message", "load failed")
                    print(f"[bridge] boot error: {self.last_error}", flush=True)
                else:
                    self.loaded = bool(msg.get("loaded", False))
                    self.turbo_active = bool(msg.get("turbo", False))
                    self.boot_stats = msg
                    print(f"[bridge] loaded={self.loaded} turbo={self.turbo_active} ctx={msg.get('context')}", flush=True)
                self.ready.set()
                continue
            if mtype == "model_state" and mid is None:
                self.loaded = bool(msg.get("loaded", self.loaded))
                self.turbo_active = bool(msg.get("turbo", self.turbo_active))
                continue
            if mid is not None:
                with self.pending_lock:
                    q = self.pending.get(mid)
                if q is not None:
                    q.put(msg)
        self.loaded = False
        self.last_error = self.last_error or "lmx-engine exited"
        self.ready.set()
        with self.pending_lock:
            for q in self.pending.values():
                q.put({"type": "error", "message": "lmx-engine exited"})

    def register(self, gid):
        q = queue.Queue()
        with self.pending_lock:
            self.pending[gid] = q
        return q

    def unregister(self, gid):
        with self.pending_lock:
            self.pending.pop(gid, None)

    def start_generate(self, gid, messages, max_tokens, effort):
        self._send({
            "type": "generate",
            "id": gid,
            "model": MODEL_ID,
            "context": CONTEXT,
            "turbo": TURBO,
            "effort": effort,
            "plain": False,
            "max_tokens": max_tokens,
            "messages": messages,
        })

    def cancel(self, gid=None):
        target = gid or self.active_gid
        if not target:
            return False
        try:
            self._send({"type": "cancel", "id": target})
            return True
        except Exception:
            return False

    def drain_after_cancel(self, q, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rem = max(0.05, deadline - time.monotonic())
            try:
                msg = q.get(timeout=rem)
                if msg.get("type") in ("done", "error"):
                    return
            except queue.Empty:
                return

    def gpu_stats(self):
        now = time.monotonic()
        ts, used, total, temp = self.vram_cache
        if now - ts < 2.0:
            return used, total, temp
        try:
            out = subprocess.check_output(
                ["nvidia-smi", "--query-gpu=memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits"],
                text=True,
                timeout=1.5,
            ).strip().split(",")
            used, total, temp = int(out[0].strip()), int(out[1].strip()), int(out[2].strip())
            self.vram_cache = (now, used, total, temp)
        except Exception:
            pass
        return used, total, temp

    def close(self):
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


TOOL_MARKERS = ("<tool_call", "<function=", "```tool_call")


def _lenient_json_parse(raw):
    s = raw.strip()
    s = re.sub(r"^```(?:json|tool_call)?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*```$", "", s)
    try:
        return json.loads(s)
    except Exception:
        pass
    try:
        fixed = re.sub(r",\s*([}\]])", r"\1", s)
        return json.loads(fixed, strict=False)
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
        # Try JSON decoding for non-string parameter values (objects, arrays, numbers, bools)
        sv = v.strip()
        if sv.startswith(("{", "[", "\"")) or sv in ("true", "false", "null") or re.fullmatch(r"-?\d+(\.\d+)?", sv):
            try:
                args[k] = json.loads(sv)
                continue
            except Exception:
                pass
        args[k] = v
    return name, args


def parse_tool_calls(text):
    """Parse XML/JSON/fenced tool calls into list of (name, args_dict)."""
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
            args = obj.get("arguments") if isinstance(obj.get("arguments"), dict) else (obj.get("args") if isinstance(obj.get("args"), dict) else {})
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
            args = obj.get("arguments") if isinstance(obj.get("arguments"), dict) else (obj.get("args") if isinstance(obj.get("args"), dict) else {})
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


def format_tools_prompt(tools, tool_choice=None):
    lines = [
        "# Available Tools",
        "You have access to the following functions. To call a tool, emit one or more EXACT blocks:",
        "<tool_call>",
        '{"name": "tool_name", "arguments": {"param": "value"}}',
        "</tool_call>",
        "Always wait for <tool_result> before claiming results. Only emit valid JSON inside <tool_call>.",
        "",
    ]
    if isinstance(tool_choice, dict) and tool_choice.get("function", {}).get("name"):
        lines.append(f"REQUIRED: call tool `{tool_choice['function']['name']}` now.")
        lines.append("")
    elif tool_choice == "required":
        lines.append("REQUIRED: call at least one tool in this turn.")
        lines.append("")
    for t in tools:
        fn = t.get("function") if t.get("type") == "function" else t
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        name = fn["name"]
        desc = (fn.get("description") or "").strip().replace("\n", " ")
        params = fn.get("parameters") or {"type": "object", "properties": {}}
        pjson = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
        lines.append(f"- {name}: {desc}")
        lines.append(f"  parameters: {pjson}")
    return "\n".join(lines)


def _content_to_text(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict) and p.get("type") == "text":
                parts.append(p.get("text", ""))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def normalize_messages(raw_messages, tools=None, tool_choice=None):
    out = []
    for m in raw_messages or []:
        role = m.get("role", "user")
        if role == "developer":
            role = "system"
        if role == "tool":
            name = m.get("name") or "tool"
            cid = m.get("tool_call_id") or ""
            body = _content_to_text(m.get("content"))
            block = f'<tool_result name="{name}" call_id="{cid}">\n{body}\n</tool_result>'
            if out and out[-1]["role"] == "user":
                out[-1]["content"] = (out[-1]["content"] + "\n\n" + block).strip()
            else:
                out.append({"role": "user", "content": block})
            continue
        content = _content_to_text(m.get("content"))
        if role == "assistant" and isinstance(m.get("tool_calls"), list) and m["tool_calls"]:
            tc_blocks = []
            for tc in m["tool_calls"]:
                fn = tc.get("function") or {}
                fname = fn.get("name") or ""
                fargs = fn.get("arguments")
                if isinstance(fargs, str):
                    parsed = _lenient_json_parse(fargs)
                    fargs = parsed if isinstance(parsed, dict) else {}
                elif not isinstance(fargs, dict):
                    fargs = {}
                tc_blocks.append(f"<tool_call>\n{json.dumps({'name': fname, 'arguments': fargs}, ensure_ascii=False)}\n</tool_call>")
            content = (content + ("\n" if content else "") + "\n".join(tc_blocks)).strip()
        out.append({"role": role, "content": content})

    if tools and tool_choice != "none":
        tprompt = format_tools_prompt(tools, tool_choice)
        if out and out[0]["role"] == "system":
            out[0]["content"] = (out[0]["content"] + "\n\n" + tprompt).strip()
        else:
            out.insert(0, {"role": "system", "content": tprompt})
    return out


def _partial_marker_len(buf):
    """If buf ends with a partial prefix of any tool marker, return its length to hold back."""
    low = buf.lower()
    best = 0
    for mk in TOOL_MARKERS:
        max_k = min(len(mk) - 1, len(low))
        for k in range(max_k, best, -1):
            if low.endswith(mk[:k]):
                best = k
                break
    return best


def _find_tool_marker(buf):
    low = buf.lower()
    hits = [low.find(mk) for mk in TOOL_MARKERS if low.find(mk) != -1]
    return min(hits) if hits else -1


def _to_openai_tool_calls(parsed):
    return [
        {
            "id": "call_" + uuid.uuid4().hex[:10],
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
        }
        for name, args in parsed
    ]


BACKEND = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, fmt, *args):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            used, total, temp = BACKEND.gpu_stats()
            if BACKEND.loaded:
                self._json(200, {
                    "status": "ok",
                    "engine": "localmaxxer-vulkan",
                    "turbo": BACKEND.turbo_active,
                    "context": CONTEXT,
                    "busy": BACKEND.busy,
                    "active_priority": BACKEND.active_priority,
                    "interactive_waiting": BACKEND.interactive_waiting,
                    "vram_used_mib": used,
                    "vram_total_mib": total,
                    "gpu_temp_c": temp,
                    "last_tok_s": round(BACKEND.last_tok_s, 2),
                    "last_ttft_ms": round(BACKEND.last_ttft_ms, 1),
                })
            elif BACKEND.last_error:
                self._json(503, {"status": "error", "error": BACKEND.last_error})
            else:
                self._json(503, {"status": "loading model"})
            return
        if path in ("/v1/models", "/models"):
            self._json(200, {
                "object": "list",
                "data": [{
                    "id": ALIAS,
                    "object": "model",
                    "owned_by": "localmaxxer",
                    "n_ctx": CONTEXT,
                    "context_length": CONTEXT,
                    "meta": {"n_ctx": CONTEXT, "n_ctx_train": 131072, "turbo": BACKEND.turbo_active, "backend": "lmx-engine-vulkan"},
                }],
            })
            return
        if path == "/props":
            self._json(200, {
                "default_generation_settings": {"n_ctx": CONTEXT},
                "total_slots": 1,
                "model_alias": ALIAS,
                "chat_template_supports_tools": True,
            })
            return
        if path == "/slots":
            self._json(200, [{
                "id": 0,
                "n_ctx": CONTEXT,
                "speculative": BACKEND.turbo_active,
                "is_processing": BACKEND.busy,
            }])
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/v1/cancel":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b""
            gid = None
            if raw:
                try:
                    gid = json.loads(raw.decode("utf-8")).get("id")
                except Exception:
                    pass
            ok = BACKEND.cancel(gid)
            self._json(200, {"cancelled": ok})
            return
        if path != "/v1/chat/completions":
            self._json(404, {"error": "not found"})
            return
        if not BACKEND.loaded:
            self._json(503, {"error": BACKEND.last_error or "model still loading"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as e:
            self._json(400, {"error": f"bad json: {e}"})
            return

        tools = body.get("tools") if isinstance(body.get("tools"), list) and body.get("tools") else None
        tool_choice = body.get("tool_choice")
        translate_tools = bool(tools and tool_choice != "none")
        messages = normalize_messages(body.get("messages"), tools=tools, tool_choice=tool_choice)
        max_tokens = int(body.get("max_tokens") or body.get("max_completion_tokens") or 4096)
        stream = bool(body.get("stream", False))
        reasoning_effort = body.get("reasoning_effort") or "off"
        if reasoning_effort not in ("off", "low", "high", "xhigh"):
            reasoning_effort = "high" if reasoning_effort == "medium" else "off"

        priority = (self.headers.get("X-Priority") or "interactive").strip().lower()
        is_bg = priority == "background"
        if is_bg:
            max_tokens = min(max_tokens, BG_MAX_TOKENS)
            with BACKEND.state_lock:
                since_int = time.monotonic() - BACKEND.last_interactive_ts
                if BACKEND.interactive_waiting > 0 or BACKEND.active_priority == "interactive" or (BACKEND.last_interactive_ts > 0 and since_int < BG_COOLDOWN_S):
                    msg_b = json.dumps({"error": {"message": "GPU reserved for interactive user session; retry shortly", "type": "rate_limit"}}).encode("utf-8")
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Retry-After", "15")
                    self.send_header("Content-Length", str(len(msg_b)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    self.wfile.write(msg_b)
                    return

        gid = "chatcmpl-" + uuid.uuid4().hex[:12]
        created = int(time.time())
        t_start = time.perf_counter()

        # Preempt running background (artex/docker) jobs instantly when an interactive request arrives
        if not is_bg:
            with BACKEND.state_lock:
                BACKEND.interactive_waiting += 1
                BACKEND.last_interactive_ts = time.monotonic()
                bg_gid = BACKEND.active_gid if BACKEND.active_priority == "background" else None
                if bg_gid:
                    BACKEND.preempted_gid = bg_gid
            if bg_gid:
                print(f"[bridge] PREEMPT background {bg_gid} for interactive {gid}", flush=True)
                BACKEND.cancel(bg_gid)

        acquired = BACKEND.gen_lock.acquire(timeout=300 if not is_bg else 5)
        if not is_bg:
            with BACKEND.state_lock:
                BACKEND.interactive_waiting = max(0, BACKEND.interactive_waiting - 1)
                BACKEND.last_interactive_ts = time.monotonic()
        if not acquired:
            self._json(429 if is_bg else 503, {"error": "server busy, try again"})
            return
        with BACKEND.state_lock:
            BACKEND.busy = True
            BACKEND.active_gid = gid
            BACKEND.active_priority = "background" if is_bg else "interactive"
            if not is_bg:
                BACKEND.last_interactive_ts = time.monotonic()
        q = BACKEND.register(gid)
        finished = False
        try:
            BACKEND.start_generate(gid, messages, max_tokens, reasoning_effort)
            if stream:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                def send_chunk(delta, finish_reason=None, extra=None):
                    pkt = {
                        "id": gid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": ALIAS,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
                    }
                    if extra:
                        pkt.update(extra)
                    self.wfile.write(f"data: {json.dumps(pkt)}\n\n".encode("utf-8"))
                    self.wfile.flush()

                # Initial keepalive so client gets headers + id quickly
                self.wfile.write(f": gid={gid}\n\n".encode("utf-8"))
                self.wfile.flush()

                pending_buf = ""
                capturing_tool = False
                tool_prep_active = False
                tool_prep_buf = ""
                tc_next_index = 0
                finish_reason = "stop"
                deadline = time.monotonic() + 600
                while time.monotonic() < deadline:
                    try:
                        msg = q.get(timeout=1.0)
                    except queue.Empty:
                        # Heartbeat detects dead TCP sockets even during prefill
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    mtype = msg.get("type")
                    if mtype == "tool_prep":
                        st = msg.get("state")
                        if st == "start":
                            tool_prep_active = True
                            tool_prep_buf = ""
                        elif st == "progress":
                            tool_prep_buf += msg.get("delta", "")
                        elif st == "end":
                            body_tc = msg.get("text") if msg.get("text") is not None else (tool_prep_buf + msg.get("delta", ""))
                            tool_prep_active = False
                            tool_prep_buf = ""
                            if body_tc and body_tc.strip():
                                wrapped = f"<tool_call>\n{body_tc.strip()}\n</tool_call>\n"
                                if translate_tools:
                                    parsed = parse_tool_calls(wrapped)
                                    if parsed:
                                        for tc in _to_openai_tool_calls(parsed):
                                            send_chunk({"tool_calls": [{
                                                "index": tc_next_index,
                                                "id": tc["id"],
                                                "type": "function",
                                                "function": tc["function"],
                                            }]})
                                            tc_next_index += 1
                                        finish_reason = "tool_calls"
                                    else:
                                        send_chunk({"content": wrapped})
                                else:
                                    send_chunk({"content": wrapped})
                        continue
                    if mtype == "tokens":
                        txt = msg.get("text", "")
                        if not txt:
                            continue
                        if msg.get("think"):
                            send_chunk({"reasoning_content": txt})
                        elif not translate_tools:
                            send_chunk({"content": txt})
                        else:
                            pending_buf += txt
                            if not capturing_tool:
                                pos = _find_tool_marker(pending_buf)
                                if pos != -1:
                                    if pos > 0:
                                        send_chunk({"content": pending_buf[:pos]})
                                    pending_buf = pending_buf[pos:]
                                    capturing_tool = True
                                else:
                                    hold = _partial_marker_len(pending_buf)
                                    emit_n = len(pending_buf) - hold
                                    if emit_n > 0:
                                        send_chunk({"content": pending_buf[:emit_n]})
                                        pending_buf = pending_buf[emit_n:]
                    elif mtype == "error":
                        send_chunk({}, finish_reason="stop", extra={"error": msg.get("message", "error")})
                        finished = True
                        break
                    elif mtype == "done":
                        finished = True
                        if tool_prep_active and tool_prep_buf.strip():
                            wrapped = f"<tool_call>\n{tool_prep_buf.strip()}\n</tool_call>\n"
                            if translate_tools:
                                parsed = parse_tool_calls(wrapped)
                                if parsed:
                                    for tc in _to_openai_tool_calls(parsed):
                                        send_chunk({"tool_calls": [{
                                            "index": tc_next_index,
                                            "id": tc["id"],
                                            "type": "function",
                                            "function": tc["function"],
                                        }]})
                                        tc_next_index += 1
                                    finish_reason = "tool_calls"
                            else:
                                send_chunk({"content": wrapped})
                            tool_prep_active = False
                            tool_prep_buf = ""
                        if translate_tools and pending_buf:
                            parsed = parse_tool_calls(pending_buf)
                            if parsed:
                                tc_list = _to_openai_tool_calls(parsed)
                                for tc in tc_list:
                                    send_chunk({"tool_calls": [{
                                        "index": tc_next_index,
                                        "id": tc["id"],
                                        "type": "function",
                                        "function": tc["function"],
                                    }]})
                                    tc_next_index += 1
                                finish_reason = "tool_calls"
                            else:
                                send_chunk({"content": pending_buf})
                            pending_buf = ""
                        stats = msg.get("stats") or {}
                        total_ms = (time.perf_counter() - t_start) * 1000.0
                        pt = int(stats.get("prompt_tokens") or 0)
                        ct = int(stats.get("completion_tokens") or stats.get("tokens") or 0)
                        cached = int(stats.get("prefilled_tokens") or 0)
                        ttft_ms = float(stats.get("ttft_ms") or total_ms)
                        tps = float(stats.get("tok_s") or stats.get("tokens_per_s") or 0.0)
                        gen_ms = max(0.0, total_ms - ttft_ms)
                        new_pt = max(0, pt - cached)
                        prefill_tps = (new_pt / (ttft_ms / 1000.0)) if (ttft_ms > 1.0 and new_pt > 0) else 0.0
                        if tps > 0:
                            BACKEND.last_tok_s = tps
                        BACKEND.last_ttft_ms = ttft_ms
                        timings = {
                            "cache_n": cached,
                            "prompt_n": pt,
                            "prompt_ms": ttft_ms,
                            "prompt_per_second": prefill_tps,
                            "predicted_n": ct,
                            "predicted_ms": gen_ms,
                            "predicted_per_second": tps,
                            "raw_stats": stats,
                        }
                        usage = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}
                        send_chunk({}, finish_reason=finish_reason, extra={"usage": usage, "timings": timings})
                        break
                if finished:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
            else:
                content_parts = []
                reason_parts = []
                tool_prep_buf = ""
                tool_prep_active = False
                stats = {}
                err = None
                deadline = time.monotonic() + 600
                while time.monotonic() < deadline:
                    try:
                        msg = q.get(timeout=5.0)
                    except queue.Empty:
                        continue
                    mtype = msg.get("type")
                    if mtype == "tool_prep":
                        st = msg.get("state")
                        if st == "start":
                            tool_prep_active = True
                            tool_prep_buf = ""
                        elif st == "progress":
                            tool_prep_buf += msg.get("delta", "")
                        elif st == "end":
                            body_tc = msg.get("text") if msg.get("text") is not None else (tool_prep_buf + msg.get("delta", ""))
                            tool_prep_active = False
                            tool_prep_buf = ""
                            if body_tc and body_tc.strip():
                                content_parts.append(f"<tool_call>\n{body_tc.strip()}\n</tool_call>\n")
                        continue
                    if mtype == "tokens":
                        txt = msg.get("text", "")
                        if msg.get("think"):
                            reason_parts.append(txt)
                        else:
                            content_parts.append(txt)
                    elif mtype == "error":
                        err = msg.get("message", "error")
                        finished = True
                        break
                    elif mtype == "done":
                        if tool_prep_active and tool_prep_buf.strip():
                            content_parts.append(f"<tool_call>\n{tool_prep_buf.strip()}\n</tool_call>\n")
                        stats = msg.get("stats") or {}
                        finished = True
                        break
                if err:
                    self._json(500, {"error": err})
                else:
                    pt = int(stats.get("prompt_tokens") or 0)
                    ct = int(stats.get("completion_tokens") or stats.get("tokens") or 0)
                    tps = float(stats.get("tok_s") or 0.0)
                    if tps > 0:
                        BACKEND.last_tok_s = tps
                    BACKEND.last_ttft_ms = float(stats.get("ttft_ms") or 0.0)
                    full_content = "".join(content_parts)
                    finish_reason = "stop"
                    msg_obj = {"role": "assistant", "content": full_content}
                    if translate_tools:
                        parsed = parse_tool_calls(full_content)
                        if parsed:
                            msg_obj["content"] = strip_tool_blocks(full_content) or None
                            msg_obj["tool_calls"] = _to_openai_tool_calls(parsed)
                            finish_reason = "tool_calls"
                    if reason_parts:
                        msg_obj["reasoning_content"] = "".join(reason_parts)
                    self._json(200, {
                        "id": gid,
                        "object": "chat.completion",
                        "created": created,
                        "model": ALIAS,
                        "choices": [{"index": 0, "message": msg_obj, "finish_reason": finish_reason}],
                        "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct},
                        "timings": stats,
                    })
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            BACKEND.cancel(gid)
            BACKEND.drain_after_cancel(q, timeout=8.0)
        finally:
            if not finished:
                BACKEND.cancel(gid)
                BACKEND.drain_after_cancel(q, timeout=5.0)
            BACKEND.unregister(gid)
            with BACKEND.state_lock:
                if BACKEND.preempted_gid == gid:
                    BACKEND.preempted_gid = None
                if not is_bg:
                    BACKEND.last_interactive_ts = time.monotonic()
                BACKEND.active_gid = None
                BACKEND.active_priority = None
                BACKEND.busy = False
            BACKEND.gen_lock.release()


def main():
    global BACKEND
    BACKEND = LmxBackend()
    def _stop(_sig, _frame):
        BACKEND.close()
        sys.exit(0)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    srv = QuietThreadingHTTPServer((HOST, PORT), Handler)
    print(f"[bridge] listening on http://{HOST}:{PORT} (alias={ALIAS}, turbo={TURBO}, ctx={CONTEXT})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
