#!/usr/bin/env python3
"""Local Model Auto-Discovery Hub (127.0.0.1:11434).

Discovers all locally running OpenAI-compatible LLM servers (standalone
llama-server, Atomic Chat backends, vLLM, SGLang, LM Studio, etc.) and exposes
them uniformly on AlfaX's built-in keyless Ollama endpoint (127.0.0.1:11434/v1).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import heapq
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import socket
import threading
import time
import urllib.parse

LISTEN_HOST = os.environ.get("LOCAL_HUB_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LOCAL_HUB_PORT", "11434"))
DEFAULT_REASONING_EFFORT = os.environ.get("LOCAL_HUB_REASONING_EFFORT", "low").strip().lower() or "low"
LOCAL_MAX_CONCURRENT = max(1, int(os.environ.get("LOCAL_HUB_MAX_CONCURRENT", "1")))
UPSTREAM_TIMEOUT_S = max(60, int(os.environ.get("LOCAL_HUB_UPSTREAM_TIMEOUT", "1800")))
# Hard ceiling on output tokens per request. Clients (Atomic Chat) request
# max_tokens=32768, which on this box means a single reply can run 20+ minutes.
# The hub clamps any larger value down to this cap so turns always terminate.
LOCAL_MAX_OUTPUT_TOKENS = max(64, int(os.environ.get("LOCAL_HUB_MAX_OUTPUT_TOKENS", "16384")))
# AlfaX (the root security console) fires many concurrent "judge"/"lab" LLM calls
# through this hub. Because the hub falls back to the single local backend for
# any unknown model id, those calls stack up (8-10 deep) and starve the user's
# foreground chat on the one GPU slot. We tag these background models, serve
# them at the LOWEST priority, and cap how many may occupy the queue at once.
# Any request for a model whose id matches these markers is treated as AlfaX
# background traffic. Override with LOCAL_HUB_BACKGROUND_MODELS (comma list).
BACKGROUND_MODEL_MARKERS = tuple(
    m.strip().lower()
    for m in os.environ.get(
        "LOCAL_HUB_BACKGROUND_MODELS", "judge,lab"
    ).split(",")
    if m.strip()
)
# Max background requests allowed to WAIT in the scheduler queue at any time.
# Foreground chat always wins the slot; extra background calls are shed
# immediately (HTTP 429) so AlfaX backs off instead of piling up.
MAX_BACKGROUND_QUEUE = max(0, int(os.environ.get("LOCAL_HUB_MAX_BACKGROUND_QUEUE", "64")))
_BACKGROUND_QUEUE_LOCK = threading.Lock()
_BACKGROUND_QUEUE_COUNT = [0]
# Count of foreground (user) requests currently waiting for the slot. When >0,
# ALL new background (AlfaX) requests are shed with 429 so they cannot even
# queue behind the user — the GPU is reserved for interactive work.
_FOREGROUND_WAITING = [0]
_FG_LOCK = threading.Lock()
# Background requests are only allowed a small generation budget; judge/lab
# calls are short classifications, and long background generations are what
# hold the single slot hostage between user turns.
BACKGROUND_MAX_OUTPUT_TOKENS = max(32, int(os.environ.get("LOCAL_HUB_BACKGROUND_MAX_OUTPUT_TOKENS", "256")))


def _is_background_model(model_id: str | None) -> bool:
    if not model_id:
        return False
    low = str(model_id).lower()
    return any(marker in low for marker in BACKGROUND_MODEL_MARKERS)


def _peer_uid(peer_ip: str, peer_port: int, local_ip: str, local_port: int) -> int | None:
    """Resolve the owning uid of an established loopback TCP peer by matching
    /proc/net/tcp{,6}. Used to recognize AlfaX (a root service) even though it
    rotates model names: any uid==0 client is background traffic."""
    try:
        def enc(ip: str) -> str:
            return "".join(f"{int(o):02X}" for o in reversed(ip.split(".")))
        def enc6(ip: str) -> str:
            import socket as _s
            packed = _s.inet_pton(_s.AF_INET6, ip)
            # /proc/net/tcp6 stores in host-order 32-bit words, little-endian each
            words = [packed[i:i+4][::-1].hex().upper() for i in range(0, 16, 4)]
            return "".join(words)
        want_client_port = f"{peer_port:04X}"
        want_hub_port = f"{local_port:04X}"
        for path, af in (("/proc/net/tcp", 4), ("/proc/net/tcp6", 6)):
            try:
                rip = enc(peer_ip) if af == 4 else enc6(peer_ip)
                lip = enc(local_ip) if af == 4 else enc6(local_ip)
            except Exception:
                continue
            try:
                with open(path, "r") as fh:
                    next(fh, None)
                    for line in fh:
                        parts = line.split()
                        if len(parts) < 8:
                            continue
                        laddr, raddr = parts[1], parts[2]
                        l_ip, l_port = laddr.split(":")
                        r_ip, r_port = raddr.split(":")
                        # client-side row: local == client's ephemeral endpoint,
                        # remote == hub's (our) endpoint.
                        if (l_port == want_client_port and l_ip == rip
                                and r_port == want_hub_port and r_ip == lip):
                            return int(parts[7])
            except (OSError, ValueError):
                continue
    except Exception:
        return None
    return None
COMPACTION_MARKERS = (
    "you are compressing a group of",
    "[member nodes (to be compressed)]",
    "eight y/n/u",
    "compact review",
)
ATOMIC_PROCESSES_FILE = Path(
    os.environ.get(
        "ATOMIC_PROCESSES_FILE",
        str(Path.home() / ".local/share/Atomic Chat/data/atomic-core/processes.json"),
    )
)
STATIC_PORTS = (3982, 3963, 3983, 8080, 8000, 1234, 11435, 1337)
OMNIROUTE_COMBOS_PORT = int(os.environ.get("OMNIROUTE_COMBOS_PORT", "20129"))
# OmniRoute combos expose no context window of their own, so a context-aware
# client (Hermes) sees `null` and guesses a sub-64K value, rejecting the model.
# Advertise a conservative floor for combo entries; combos route to larger cloud
# models but may include the local llama-server (served at 65536), so 64K is safe.
COMBO_CONTEXT_LENGTH = int(os.environ.get("COMBO_CONTEXT_LENGTH", "65536"))
OMNIROUTE_ENV_FILE = Path(
    os.environ.get("OMNIROUTE_ENV_FILE", str(Path.home() / ".omniroute" / ".env"))
)
LOCAL_PROCESS_MARKERS = (
    "llama-server",
    "llama_server",
    "vllm",
    "sglang",
    "koboldcpp",
    "tabby",
    "lm-studio",
)
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "host",
    }
)


@dataclass
class BackendEndpoint:
    host: str
    port: int
    api_key: str = ""
    source: str = "probe"
    pid: int = 0


def _read_proc_env_key(pid: int) -> str:
    """Read LLAMA_API_KEY / OPENAI_API_KEY from a user-owned process environ."""
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return ""
    for item in raw.split(b"\x00"):
        for prefix in (b"LLAMA_API_KEY=", b"OPENAI_API_KEY=", b"API_KEY="):
            if item.startswith(prefix):
                return item[len(prefix) :].decode("utf-8", "ignore")
    return ""


def _parse_port_from_cmdline(cmdline: str) -> int | None:
    try:
        tokens = shlex.split(cmdline)
    except ValueError:
        tokens = cmdline.split()
    for i, tok in enumerate(tokens):
        if tok in ("--port", "-p") and i + 1 < len(tokens):
            if tokens[i + 1].isdigit():
                return int(tokens[i + 1])
        m = re.match(r"^--port=(\d+)$", tok)
        if m:
            return int(m.group(1))
    return None


def _is_port_open(host: str, port: int, timeout: float = 0.15) -> bool:
    """Return True if a local TCP port accepts connections."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def _read_omniroute_api_key() -> str:
    """Read OMNIROUTE_API_KEY from environment or ~/.omniroute/.env."""
    env_key = os.environ.get("OMNIROUTE_API_KEY", "").strip()
    if env_key:
        return env_key
    try:
        for line in OMNIROUTE_ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            if k.strip() == "OMNIROUTE_API_KEY":
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _listening_loopback_ports_by_inode() -> dict[int, set[str]]:
    """Map socket inode -> listening ports on loopback/any from /proc/net/tcp*."""
    # Not needed when cmdline/processes.json provide ports; kept simple via /proc scan.
    return {}


def discover_candidate_endpoints() -> list[BackendEndpoint]:
    """Collect candidate local LLM endpoints without duplicates."""
    by_port: dict[int, BackendEndpoint] = {}

    # 1. Atomic Chat managed local backends
    if ATOMIC_PROCESSES_FILE.is_file():
        try:
            doc = json.loads(ATOMIC_PROCESSES_FILE.read_text(encoding="utf-8"))
            for proc in doc.get("processes", []):
                port = proc.get("port")
                pid = int(proc.get("pid") or 0)
                if isinstance(port, int) and port != LISTEN_PORT and 1 <= port <= 65535:
                    key = _read_proc_env_key(pid) if pid > 0 else ""
                    by_port[port] = BackendEndpoint("127.0.0.1", port, key, "atomic-chat", pid)
        except (OSError, ValueError, TypeError):
            pass

    # 2. Any running user-owned local inference server in /proc
    my_uid = os.getuid()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            if entry.stat().st_uid != my_uid:
                continue
            cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "ignore")
        except OSError:
            continue
        lower = cmdline.lower()
        if not any(m in lower for m in LOCAL_PROCESS_MARKERS):
            continue
        port = _parse_port_from_cmdline(cmdline)
        if port is None or port == LISTEN_PORT or not (1 <= port <= 65535):
            continue
        if port not in by_port:
            by_port[port] = BackendEndpoint("127.0.0.1", port, _read_proc_env_key(pid), "proc", pid)

    # 3. Well-known local LLM ports (probe only if TCP port is open)
    for port in STATIC_PORTS:
        if port != LISTEN_PORT and port not in by_port and _is_port_open("127.0.0.1", port):
            by_port[port] = BackendEndpoint("127.0.0.1", port, "", "port-scan", 0)

    # 4. OmniRoute Custom Combos Proxy (user-created combo models only)
    if (
        OMNIROUTE_COMBOS_PORT != LISTEN_PORT
        and OMNIROUTE_COMBOS_PORT not in by_port
        and _is_port_open("127.0.0.1", OMNIROUTE_COMBOS_PORT)
    ):
        by_port[OMNIROUTE_COMBOS_PORT] = BackendEndpoint(
            "127.0.0.1",
            OMNIROUTE_COMBOS_PORT,
            _read_omniroute_api_key(),
            "omniroute-combo",
            0,
        )

    # Prefer direct llama-server ports first, then OmniRoute combos, then 1337 proxy
    return sorted(
        by_port.values(),
        key=lambda e: (e.port == 1337, e.source == "omniroute-combo", -e.pid, e.port),
    )


def query_backend_models(ep: BackendEndpoint, timeout: float = 2.5) -> list[dict]:
    """Fetch OpenAI /v1/models entries from a single local backend."""
    conn = http.client.HTTPConnection(ep.host, ep.port, timeout=timeout)
    headers = {"Accept": "application/json"}
    if ep.api_key:
        headers["Authorization"] = f"Bearer {ep.api_key}"
    try:
        conn.request("GET", "/v1/models", headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            return []
        payload = json.loads(body.decode("utf-8", "ignore"))
        models = payload.get("data")
        if isinstance(models, list) and models:
            return [m for m in models if isinstance(m, dict) and m.get("id")]
        # Fallback for servers exposing Ollama-like {"models":[{"name":...}]}
        alt = payload.get("models")
        if isinstance(alt, list):
            out = []
            for m in alt:
                if isinstance(m, dict):
                    mid = m.get("id") or m.get("model") or m.get("name")
                    if mid:
                        out.append({"id": mid, "object": "model", "owned_by": ep.source})
            return out
        return []
    except Exception:
        return []
    finally:
        conn.close()


class HubRegistry:
    """Discovers live local models and maps each model ID to its backend."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._model_map: dict[str, BackendEndpoint] = {}
        self._models_cache: list[dict] = []
        self._last_refresh = 0.0

    def refresh(self, force: bool = False) -> tuple[list[dict], dict[str, BackendEndpoint]]:
        now = time.monotonic()
        with self._lock:
            if not force and (now - self._last_refresh) < 30.0 and self._models_cache:
                return list(self._models_cache), dict(self._model_map)

        candidates = discover_candidate_endpoints()
        seen_ids: set[str] = set()
        merged_models: list[dict] = []
        new_map: dict[str, BackendEndpoint] = {}

        for ep in candidates:
            for m in query_backend_models(ep):
                mid = str(m["id"])
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                entry = dict(m)
                entry.setdefault("object", "model")
                entry.setdefault("created", int(time.time()))
                entry.setdefault("owned_by", f"local:{ep.port}")
                if ep.source == "omniroute-combo":
                    # Combos report no window; publish the floor so context probes
                    # (Hermes' 64K minimum) accept them instead of guessing.
                    entry.setdefault("n_ctx", COMBO_CONTEXT_LENGTH)
                    meta = entry.get("meta")
                    meta = dict(meta) if isinstance(meta, dict) else {}
                    meta.setdefault("n_ctx", COMBO_CONTEXT_LENGTH)
                    entry["meta"] = meta
                merged_models.append(entry)
                new_map[mid] = ep

        with self._lock:
            self._models_cache = merged_models
            self._model_map = new_map
            self._last_refresh = time.monotonic()
            return list(merged_models), dict(new_map)

    def resolve(self, model_id: str | None) -> BackendEndpoint | None:
        models, mmap = self.refresh(force=False)
        if model_id and model_id in mmap:
            return mmap[model_id]
        # Force fresh scan in case a new model started in the last 2s
        models, mmap = self.refresh(force=True)
        if model_id and model_id in mmap:
            return mmap[model_id]
        if models:
            return mmap.get(str(models[0]["id"]))
        return None


REGISTRY = HubRegistry()


class _LocalPriorityScheduler:
    """Serialize heavy local GPU inference while keeping fast compaction/judge calls ahead of worker queues."""

    def __init__(self, max_concurrent: int) -> None:
        self._max = max_concurrent
        self._active = 0
        self._seq = 0
        self._waiters: list[tuple[int, int]] = []
        self._cond = threading.Condition()

    def acquire(self, priority: int) -> None:
        with self._cond:
            if self._active < self._max and not self._waiters:
                self._active += 1
                return
            self._seq += 1
            entry = (priority, self._seq)
            heapq.heappush(self._waiters, entry)
            while True:
                if self._active < self._max and self._waiters[0][1] == entry[1]:
                    heapq.heappop(self._waiters)
                    self._active += 1
                    return
                self._cond.wait(timeout=1.0)

    def release(self) -> None:
        with self._cond:
            if self._active > 0:
                self._active -= 1
            self._cond.notify_all()


LOCAL_SCHEDULER = _LocalPriorityScheduler(LOCAL_MAX_CONCURRENT)


class _SpeedTracker:
    """Tracks live active inference and recent completed token speeds across local and OmniRoute backends."""

    def __init__(self, max_recent: int = 20) -> None:
        self._lock = threading.Lock()
        self._active: dict[int, dict] = {}
        self._recent: deque[dict] = deque(maxlen=max_recent)
        self._last_by_model: dict[str, dict] = {}
        self._last_gen_tok_s: float = 0.0
        self._last_prompt_tok_s: float = 0.0
        self._last_model: str = ""
        self._seq = 0

    def start(self, model: str, kind: str, ep: BackendEndpoint) -> int:
        now = time.monotonic()
        with self._lock:
            self._seq += 1
            rid = self._seq
            self._active[rid] = {
                "id": rid,
                "model": model or "",
                "kind": kind,
                "source": ep.source,
                "port": ep.port,
                "started_at": now,
                "first_token_at": None,
                "delta_events": 0,
                "delta_chars": 0,
                "usage_prompt": 0,
                "usage_completion": 0,
                "sse_buf": b"",
            }
            return rid

    def note_stream_chunk(self, rid: int, chunk: bytes) -> dict | None:
        """Parse SSE lines incrementally for accurate delta token counts, usage, and llama.cpp timings."""
        now = time.monotonic()
        captured_timings: dict | None = None
        with self._lock:
            rec = self._active.get(rid)
            if rec is None:
                return None
            buf = rec["sse_buf"] + chunk
            lines = buf.split(b"\n")
            rec["sse_buf"] = lines[-1]
            for raw_line in lines[:-1]:
                line = raw_line.strip()
                if not line.startswith(b"data:"):
                    continue
                payload_b = line[5:].strip()
                if not payload_b or payload_b == b"[DONE]":
                    continue
                try:
                    obj = json.loads(payload_b.decode("utf-8", "ignore"))
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if isinstance(obj.get("timings"), dict):
                    captured_timings = obj["timings"]
                usage = obj.get("usage")
                if isinstance(usage, dict):
                    if isinstance(usage.get("prompt_tokens"), int):
                        rec["usage_prompt"] = usage["prompt_tokens"]
                    if isinstance(usage.get("completion_tokens"), int):
                        rec["usage_completion"] = usage["completion_tokens"]
                choices = obj.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta")
                    if isinstance(delta, dict):
                        text = ""
                        if isinstance(delta.get("content"), str):
                            text += delta["content"]
                        if isinstance(delta.get("reasoning_content"), str):
                            text += delta["reasoning_content"]
                        if isinstance(delta.get("tool_calls"), list) and delta["tool_calls"]:
                            text += json.dumps(delta["tool_calls"])
                        if text:
                            if rec["first_token_at"] is None:
                                rec["first_token_at"] = now
                            rec["delta_events"] += 1
                            rec["delta_chars"] += len(text)
        return captured_timings

    def _estimate_live_tokens(self, rec: dict) -> int:
        if rec["usage_completion"] > 0:
            return int(rec["usage_completion"])
        events = int(rec["delta_events"])
        chars = int(rec["delta_chars"])
        if events > 0 and chars / events > 10:
            return max(events, int(chars / 4))
        return events

    def finish(
        self,
        rid: int,
        timings: dict | None = None,
        usage: dict | None = None,
        ok: bool = True,
    ) -> None:
        now = time.monotonic()
        with self._lock:
            rec = self._active.pop(rid, None)
            if rec is None:
                return
            elapsed = max(now - rec["started_at"], 0.001)
            gen_tps = 0.0
            prompt_tps = 0.0
            prompt_n = int(rec["usage_prompt"])
            gen_n = int(rec["usage_completion"])
            cache_n = 0
            if isinstance(usage, dict):
                if isinstance(usage.get("prompt_tokens"), int):
                    prompt_n = usage["prompt_tokens"]
                if isinstance(usage.get("completion_tokens"), int):
                    gen_n = usage["completion_tokens"]

            if isinstance(timings, dict):
                gen_tps = float(timings.get("predicted_per_second") or 0.0)
                prompt_tps = float(timings.get("prompt_per_second") or 0.0)
                prompt_n = int(timings.get("prompt_n") or prompt_n)
                gen_n = int(timings.get("predicted_n") or gen_n)
                cache_n = int(timings.get("cache_n") or 0)
            else:
                if gen_n <= 0:
                    gen_n = self._estimate_live_tokens(rec)
                if rec["first_token_at"] is not None and gen_n > 0:
                    gen_dur = max(now - rec["first_token_at"], 0.05)
                    gen_tps = gen_n / gen_dur
                    ttft = max(rec["first_token_at"] - rec["started_at"], 0.05)
                    if prompt_n > 0:
                        prompt_tps = prompt_n / ttft
                elif gen_n > 0:
                    gen_tps = gen_n / max(elapsed, 0.05)

            entry = {
                "ts": int(time.time()),
                "model": rec["model"],
                "kind": rec["kind"],
                "source": rec["source"],
                "ok": ok,
                "elapsed_s": round(elapsed, 2),
                "prompt_n": prompt_n,
                "cache_n": cache_n,
                "prompt_tok_s": round(prompt_tps, 2),
                "gen_n": gen_n,
                "gen_tok_s": round(gen_tps, 2),
            }
            if gen_tps > 0:
                self._last_gen_tok_s = round(gen_tps, 2)
                self._last_model = rec["model"]
                if rec["model"]:
                    self._last_by_model[rec["model"]] = entry
            if prompt_tps > 0:
                self._last_prompt_tok_s = round(prompt_tps, 2)
            self._recent.appendleft(entry)

    def snapshot(self, model_filter: str = "") -> dict:
        slots_data: list[dict] = []
        active_backends: list[dict] = []
        for ep in discover_candidate_endpoints():
            if ep.source == "omniroute-combo":
                continue
            conn = http.client.HTTPConnection(ep.host, ep.port, timeout=1.0)
            try:
                headers = {"Accept": "application/json"}
                if ep.api_key:
                    headers["Authorization"] = f"Bearer {ep.api_key}"
                conn.request("GET", "/slots", headers=headers)
                resp = conn.getresponse()
                if resp.status == 200:
                    parsed = json.loads(resp.read().decode("utf-8", "ignore"))
                    if isinstance(parsed, list):
                        for s in parsed:
                            if isinstance(s, dict):
                                s_copy = {
                                    "id": s.get("id"),
                                    "port": ep.port,
                                    "is_processing": bool(s.get("is_processing")),
                                    "n_ctx": int(s.get("n_ctx") or 0),
                                    "n_prompt_tokens": int(s.get("n_prompt_tokens") or 0),
                                    "n_prompt_tokens_processed": int(s.get("n_prompt_tokens_processed") or 0),
                                    "n_prompt_tokens_cache": int(s.get("n_prompt_tokens_cache") or 0),
                                    "n_decoded": int((s.get("next_token") or [{}])[0].get("n_decoded") or 0)
                                    if isinstance(s.get("next_token"), list) and s.get("next_token")
                                    else 0,
                                }
                                slots_data.append(s_copy)
                        active_backends.append({"host": ep.host, "port": ep.port, "slots": len(parsed)})
            except Exception:
                pass
            finally:
                conn.close()

        now = time.monotonic()
        with self._lock:
            active_list = []
            live_gen_tps = 0.0
            for rec in self._active.values():
                elapsed = max(now - rec["started_at"], 0.001)
                est_tps = 0.0
                if rec["first_token_at"] is not None:
                    est_toks = self._estimate_live_tokens(rec)
                    if est_toks > 0:
                        est_tps = round(est_toks / max(now - rec["first_token_at"], 0.1), 2)
                if rec["source"] != "omniroute-combo":
                    for sl in slots_data:
                        if sl["is_processing"] and sl["port"] == rec["port"] and sl["n_decoded"] > 0:
                            dur = max(now - (rec["first_token_at"] or rec["started_at"]), 0.1)
                            est_tps = round(sl["n_decoded"] / dur, 2)
                            break
                if est_tps > live_gen_tps:
                    live_gen_tps = est_tps
                active_list.append(
                    {
                        "id": rec["id"],
                        "model": rec["model"],
                        "kind": rec["kind"],
                        "source": rec["source"],
                        "elapsed_s": round(elapsed, 1),
                        "chunks": self._estimate_live_tokens(rec),
                        "live_tok_s": est_tps,
                    }
                )
            with LOCAL_SCHEDULER._cond:
                queue_depth = len(LOCAL_SCHEDULER._waiters)
            recent = list(self._recent)
            if model_filter and model_filter in self._last_by_model:
                m_entry = self._last_by_model[model_filter]
                last_gen = float(m_entry["gen_tok_s"])
                last_prompt = float(m_entry["prompt_tok_s"])
                last_model = model_filter
            elif model_filter:
                last_gen = 0.0
                last_prompt = 0.0
                last_model = model_filter
            else:
                last_gen = self._last_gen_tok_s
                last_prompt = self._last_prompt_tok_s
                last_model = self._last_model

        busy_slots = sum(1 for s in slots_data if s["is_processing"])
        ctx_total = max((s["n_ctx"] for s in slots_data), default=0)
        ctx_used = sum(s["n_prompt_tokens"] + s["n_decoded"] for s in slots_data if s["is_processing"])
        cache_hits = sum(s["n_prompt_tokens_cache"] for s in slots_data if s["is_processing"])

        return {
            "ok": True,
            "active": bool(active_list or busy_slots > 0),
            "model": (active_list[0]["model"] if active_list else last_model),
            "gen_tok_s": live_gen_tps if live_gen_tps > 0 else last_gen,
            "live_tok_s": live_gen_tps,
            "last_gen_tok_s": last_gen,
            "last_prompt_tok_s": last_prompt,
            "active_requests": active_list,
            "queue_depth": queue_depth,
            "busy_slots": busy_slots,
            "total_slots": len(slots_data),
            "context_used": ctx_used,
            "context_total": ctx_total,
            "cache_hit_tokens": cache_hits,
            "slots": slots_data,
            "backends": active_backends,
            "recent": recent,
        }


SPEED_TRACKER = _SpeedTracker()

SPEED_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>AlfaX Local Qwen Speed Monitor</title>
<style>
  :root { color-scheme: dark; }
  body { margin:0; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif; background:#0b0f17; color:#e5e7eb; padding:20px; }
  .wrap { max-width:980px; margin:0 auto; }
  .row { display:grid; grid-template-columns:repeat(auto-fit,minmax(190px,1fr)); gap:12px; margin-bottom:16px; }
  .card { background:#111827; border:1px solid #1f2937; border-radius:10px; padding:14px 16px; }
  .lbl { font-size:12px; color:#9ca3af; text-transform:uppercase; letter-spacing:.04em; }
  .val { font-size:28px; font-weight:700; margin-top:4px; font-variant-numeric:tabular-nums; }
  .sub { font-size:12px; color:#6b7280; margin-top:4px; font-variant-numeric:tabular-nums; }
  .pill { display:inline-flex; align-items:center; gap:6px; padding:3px 10px; border-radius:999px; font-size:12px; font-weight:600; }
  .live { background:#064e3b; color:#6ee7b7; }
  .idle { background:#1f2937; color:#9ca3af; }
  table { width:100%; border-collapse:collapse; font-size:13px; font-variant-numeric:tabular-nums; }
  th, td { text-align:left; padding:8px 10px; border-bottom:1px solid #1f2937; }
  th { color:#9ca3af; font-weight:600; font-size:12px; }
  .bar { height:6px; background:#1f2937; border-radius:4px; overflow:hidden; margin-top:6px; }
  .fill { height:100%; background:#38bdf8; transition:width .3s ease; }
</style>
</head>
<body>
<div class="wrap">
  <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:16px;">
    <div>
      <h2 style="margin:0;font-size:18px;">AlfaX Local Qwen Live Speed</h2>
      <div id="model" class="sub">Connecting to 127.0.0.1:11434/api/speed...</div>
    </div>
    <span id="badge" class="pill idle">IDLE</span>
  </div>
  <div class="row">
    <div class="card"><div class="lbl">Generation Speed</div><div id="gen" class="val">-- tok/s</div><div id="genSub" class="sub">Last / Live</div></div>
    <div class="card"><div class="lbl">Prompt Eval Speed</div><div id="pp" class="val">-- tok/s</div><div id="ppSub" class="sub">Prefill throughput</div></div>
    <div class="card"><div class="lbl">Slots & Queue</div><div id="slots" class="val">0 / 0</div><div id="qSub" class="sub">Queue depth: 0</div></div>
    <div class="card"><div class="lbl">Context Window</div><div id="ctx" class="val">--</div><div id="cacheSub" class="sub">KV cache hits: 0</div></div>
  </div>
  <div class="card" style="margin-bottom:16px;">
    <div class="lbl" style="margin-bottom:8px;">Active Slots</div>
    <div id="slotList" class="sub">No slots active</div>
  </div>
  <div class="card">
    <div class="lbl" style="margin-bottom:8px;">Recent Completions</div>
    <table><thead><tr><th>Model</th><th>Kind</th><th>Prompt</th><th>Cache</th><th>Prompt tok/s</th><th>Gen</th><th>Gen tok/s</th><th>Time</th></tr></thead><tbody id="hist"></tbody></table>
  </div>
</div>
<script>
async function refresh() {
  try {
    const r = await fetch('/api/speed', {cache:'no-store'});
    const d = await r.json();
    const badge = document.getElementById('badge');
    badge.textContent = d.active ? 'GENERATING' : 'IDLE';
    badge.className = 'pill ' + (d.active ? 'live' : 'idle');
    document.getElementById('model').textContent = d.model || 'Qwen4-35B-A3B-UD-IQ2_XS';
    document.getElementById('gen').textContent = (d.gen_tok_s || 0).toFixed(1) + ' tok/s';
    document.getElementById('genSub').textContent = d.live_tok_s > 0 ? 'Live stream' : 'Last completed';
    document.getElementById('pp').textContent = (d.last_prompt_tok_s || 0).toFixed(1) + ' tok/s';
    document.getElementById('slots').textContent = d.busy_slots + ' / ' + d.total_slots;
    document.getElementById('qSub').textContent = 'Queue depth: ' + d.queue_depth;
    document.getElementById('ctx').textContent = d.context_total ? (d.context_used + ' / ' + d.context_total) : '--';
    document.getElementById('cacheSub').textContent = 'KV cache hits: ' + (d.cache_hit_tokens || 0) + ' tok';

    const sl = document.getElementById('slotList');
    if (!d.slots || !d.slots.length) { sl.textContent = 'No llama-server slots discovered'; }
    else {
      sl.innerHTML = d.slots.map(s => {
        const pct = s.n_prompt_tokens > 0 ? Math.min(100, Math.round((s.n_prompt_tokens_processed / s.n_prompt_tokens) * 100)) : 0;
        return `<div style="margin-bottom:8px;"><div>Slot #${s.id} (${s.is_processing ? 'ACTIVE' : 'idle'}) — prompt ${s.n_prompt_tokens_processed}/${s.n_prompt_tokens} (cache ${s.n_prompt_tokens_cache}), decoded ${s.n_decoded} tok</div><div class="bar"><div class="fill" style="width:${s.is_processing ? pct : 0}%"></div></div></div>`;
      }).join('');
    }
    const tb = document.getElementById('hist');
    tb.innerHTML = (d.recent || []).map(x => `<tr><td>${x.model || '-'}</td><td>${x.kind}</td><td>${x.prompt_n}</td><td>${x.cache_n}</td><td>${x.prompt_tok_s}</td><td>${x.gen_n}</td><td><b>${x.gen_tok_s}</b></td><td>${x.elapsed_s}s</td></tr>`).join('');
  } catch (e) {}
}
refresh();
setInterval(refresh, 1000);
</script>
</body>
</html>"""


def _extract_message_text(msg: dict) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    return ""


def _is_fast_non_reasoning_request(payload: dict) -> bool:
    """Detect compaction, judge, or short non-tool requests that do not benefit from <think> chains."""
    msgs = payload.get("messages")
    if isinstance(msgs, list):
        sample = " ".join(_extract_message_text(m)[:600] for m in msgs[:2] if isinstance(m, dict)).lower()
        if any(marker in sample for marker in COMPACTION_MARKERS):
            return True
    max_tok = payload.get("max_tokens") or payload.get("max_completion_tokens")
    has_tools = bool(payload.get("tools"))
    if isinstance(max_tok, int) and 0 < max_tok <= 512 and not has_tools:
        return True
    return False


_EFFORT_MAP = {
    "minimal": "low",
    "medium": "high",
    "max": "xhigh",
    "ultra": "xhigh",
    "none": "off",
}


def _normalize_effort(val: object) -> str | None:
    if not isinstance(val, str):
        return None
    norm = val.strip().lower()
    if not norm:
        return None
    return _EFFORT_MAP.get(norm, norm)


_IMAGE_PART_TYPES = {"image_url", "image", "input_image", "image_detail", "input_audio", "audio"}
_IMAGE_PLACEHOLDER = "[image omitted: local model is text-only]"


def _strip_unsupported_media(payload: dict) -> tuple[dict, bool]:
    """Replace image/audio content parts with a text placeholder.

    The local GGUF is text-only; forwarding a stray image makes llama-server
    fail with 500 'image input is not supported' and the client retries to
    exhaustion. Dropping the part keeps the text turn alive.
    """
    msgs = payload.get("messages")
    if not isinstance(msgs, list):
        return payload, False
    changed = False
    new_msgs: list = []
    for msg in msgs:
        if not isinstance(msg, dict):
            new_msgs.append(msg)
            continue
        content = msg.get("content")
        if isinstance(content, list):
            kept: list = []
            dropped = False
            for item in content:
                if isinstance(item, dict) and (
                    item.get("type") in _IMAGE_PART_TYPES or "image_url" in item or "input_image" in item
                ):
                    dropped = True
                    continue
                kept.append(item)
            if dropped:
                kept.append({"type": "text", "text": _IMAGE_PLACEHOLDER})
                m = dict(msg)
                m["content"] = kept
                new_msgs.append(m)
                changed = True
                continue
        new_msgs.append(msg)
    if not changed:
        return payload, False
    out = dict(payload)
    out["messages"] = new_msgs
    return out, True


def _apply_local_optimizations(payload: dict, ep: BackendEndpoint, path: str, is_background: bool = False) -> dict:
    """Apply fast reasoning defaults and normalize effort levels for local llama-server backends."""
    if ep.source == "omniroute-combo":
        return payload
    if path not in ("/v1/chat/completions", "/chat/completions", "/api/chat"):
        return payload

    out, media_changed = _strip_unsupported_media(payload)
    changed = media_changed

    if "reasoning_effort" in out:
        mapped = _normalize_effort(out["reasoning_effort"])
        if mapped and mapped != out["reasoning_effort"]:
            out["reasoning_effort"] = mapped
            changed = True

    ctk = out.get("chat_template_kwargs")
    if isinstance(ctk, dict) and "reasoning_effort" in ctk:
        mapped = _normalize_effort(ctk["reasoning_effort"])
        if mapped and mapped != ctk["reasoning_effort"]:
            ctk_copy = dict(ctk)
            ctk_copy["reasoning_effort"] = mapped
            out["chat_template_kwargs"] = ctk_copy
            changed = True

    if is_background:
        out["reasoning_effort"] = "off"
        ctk_copy = dict(out.get("chat_template_kwargs") or {})
        ctk_copy["enable_thinking"] = False
        ctk_copy["reasoning_effort"] = "off"
        out["chat_template_kwargs"] = ctk_copy
        changed = True
    elif not any(k in out for k in ("reasoning_effort", "enable_thinking", "thinking", "chat_template_kwargs")):
        if _is_fast_non_reasoning_request(out) or DEFAULT_REASONING_EFFORT == "off":
            out["chat_template_kwargs"] = {"enable_thinking": False, "reasoning_effort": "off"}
        else:
            out["chat_template_kwargs"] = {"reasoning_effort": DEFAULT_REASONING_EFFORT}
        changed = True

    # Only cap background requests; foreground replies must never be cut off.
    if is_background:
        cap = BACKGROUND_MAX_OUTPUT_TOKENS
        specified = False
        for key in ("max_tokens", "max_completion_tokens", "n_predict"):
            v = out.get(key)
            if isinstance(v, int) and v > 0:
                specified = True
                if v > cap:
                    out[key] = cap
                    changed = True
        if not specified:
            out["max_tokens"] = cap
            changed = True

    return out if changed else payload


def _group_message_blocks(messages: list[dict]) -> list[list[dict]]:
    """Group assistant tool_calls with their subsequent tool responses so trimming never orphans tool_call_ids."""
    blocks: list[list[dict]] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        group = [msg]
        if isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("tool_calls"):
            j = i + 1
            while j < len(messages) and isinstance(messages[j], dict) and messages[j].get("role") == "tool":
                group.append(messages[j])
                j += 1
            i = j
        else:
            i += 1
        blocks.append(group)
    return blocks


def _truncate_message_content(msg: dict, max_chars: int) -> dict:
    """Truncate a message's text content to max_chars, keeping head and tail."""
    content = msg.get("content")
    if not isinstance(content, str) or len(content) <= max_chars or max_chars < 64:
        return msg
    keep_head = max_chars // 2
    keep_tail = max_chars - keep_head - 40
    if keep_tail < 0:
        keep_tail = 0
    marker = "\n...[truncated for context]...\n"
    out = dict(msg)
    out["content"] = content[:keep_head] + marker + (content[-keep_tail:] if keep_tail else "")
    return out


def _trim_messages_for_context(
    payload: dict, n_prompt_tokens: int, n_ctx: int, fill_ratio: float = 0.80
) -> dict | None:
    """Drop oldest middle conversation blocks (and truncate oversized messages if needed) to fit within n_ctx."""
    msgs = payload.get("messages")
    if not isinstance(msgs, list) or len(msgs) == 0 or n_prompt_tokens <= n_ctx or n_ctx <= 0:
        return None

    def block_chars(blk: list[dict]) -> int:
        return sum(len(json.dumps(m, ensure_ascii=False)) for m in blk)

    blocks = _group_message_blocks(msgs)
    head: list[list[dict]] = []
    rest_start = 0
    while rest_start < len(blocks) and blocks[rest_start][0].get("role") == "system":
        head.append(blocks[rest_start])
        rest_start += 1
    if rest_start < len(blocks) and blocks[rest_start][0].get("role") == "user":
        head.append(blocks[rest_start])
        rest_start += 1

    middle_and_tail = blocks[rest_start:]
    total_chars = sum(block_chars(b) for b in blocks)
    target_chars = max(512, int(total_chars * (n_ctx * fill_ratio) / max(n_prompt_tokens, 1)))
    head_chars = sum(block_chars(b) for b in head)

    if middle_and_tail:
        budget = max(target_chars - head_chars, 512)
        kept_tail: list[list[dict]] = []
        used = 0
        for blk in reversed(middle_and_tail):
            sz = block_chars(blk)
            if kept_tail and used + sz > budget:
                break
            kept_tail.append(blk)
            used += sz
        kept_tail.reverse()

        # If even the single last block is too large, truncate its message contents.
        if block_chars(kept_tail) > budget and kept_tail:
            per_msg_budget = max(256, budget // max(len(kept_tail[-1]), 1))
            kept_tail[-1] = [_truncate_message_content(m, per_msg_budget) for m in kept_tail[-1]]

        trimmed = [m for b in head for m in b] + [m for b in kept_tail for m in b]
    else:
        # Only head exists and it's too big: truncate the last message in head.
        trimmed = [m for b in head for m in b]
        if trimmed:
            trimmed[-1] = _truncate_message_content(trimmed[-1], max(256, target_chars // max(len(trimmed), 1)))

    if trimmed == msgs:
        return None

    out = dict(payload)
    out["messages"] = trimmed
    return out


class LocalHubServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        import sys
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


class LocalHubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        return  # Keep stdout clean for systemd journal

    def _send_json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, status: int, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if path in ("/health", "/"):
            models, _ = REGISTRY.refresh(force=False)
            self._send_json(200, {"ok": True, "models": [m["id"] for m in models]})
            return
        if path == "/api/speed":
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            mf = (qs.get("model") or [""])[0]
            self._send_json(200, SPEED_TRACKER.snapshot(model_filter=mf))
            return
        if path in ("/speed", "/dashboard"):
            self._send_html(200, SPEED_DASHBOARD_HTML)
            return
        if path in ("/v1/models", "/models"):
            models, _ = REGISTRY.refresh(force=True)
            self._send_json(200, {"object": "list", "data": models})
            return
        if path == "/api/tags":
            models, _ = REGISTRY.refresh(force=True)
            tags = [
                {
                    "name": m["id"],
                    "model": m["id"],
                    "details": {"format": "gguf", "family": m.get("owned_by", "local")},
                }
                for m in models
            ]
            self._send_json(200, {"models": tags})
            return
        self._send_json(404, {"error": {"message": f"Not found: {path}", "type": "invalid_request_error"}})

    def _forward_once(
        self, ep: BackendEndpoint, body: bytes, fwd_headers: dict[str, str]
    ) -> tuple[http.client.HTTPResponse, http.client.HTTPConnection]:
        conn = http.client.HTTPConnection(ep.host, ep.port, timeout=UPSTREAM_TIMEOUT_S)
        conn.request(self.command, self.path, body=body, headers=fwd_headers)
        up_resp = conn.getresponse()
        return up_resp, conn

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""
        model_id = None
        parsed: dict | None = None
        if body:
            try:
                maybe = json.loads(body.decode("utf-8", "ignore"))
                if isinstance(maybe, dict):
                    parsed = maybe
                    if isinstance(maybe.get("model"), str):
                        model_id = maybe["model"]
            except ValueError:
                pass

        ep = REGISTRY.resolve(model_id)
        if ep is None:
            self._send_json(
                503,
                {"error": {"message": "No local running LLM backend discovered", "type": "service_unavailable"}},
            )
            return

        is_docker_client = False
        peer_ip = self.client_address[0]
        if peer_ip and not peer_ip.startswith(("127.", "::1", "::ffff:127.")):
            is_docker_client = True

        if parsed is not None:
            # Determine background (AlfaX) traffic BEFORE optimizing so we can
            # apply a tighter output cap to it. AlfaX runs as root and rotates
            # model names, so we key off both model name and peer uid.
            # Non-loopback Docker clients (e.g., ARTEX on 172.20.0.x) are queued
            # at priority 2 behind interactive local chat WITHOUT capping their
            # output tokens to 256.
            try:
                peer_port = self.client_address[1]
                local_ip, local_port = self.connection.getsockname()[0], self.connection.getsockname()[1]
                peer_uid = _peer_uid(peer_ip, peer_port, local_ip, local_port)
            except Exception:
                peer_uid = None
            is_root_client = peer_uid == 0
            is_background = _is_background_model(model_id) or is_root_client
            opt = _apply_local_optimizations(parsed, ep, path, is_background=is_background)
            # Ensure KV-cache reuse on llama.cpp for agent tool-loops/follow-ups.
            if ep.source != "omniroute-combo" and isinstance(opt, dict) and "cache_prompt" not in opt:
                if path in ("/v1/chat/completions","/chat/completions","/v1/completions","/completion","/api/chat"):
                    opt = {**opt, "cache_prompt": True}
            if opt is not parsed:
                parsed = opt
                body = json.dumps(parsed).encode("utf-8")

        fwd_headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower() not in HOP_BY_HOP_HEADERS and k.lower() != "authorization"
        }
        fwd_headers["Host"] = f"{ep.host}:{ep.port}"
        if ep.api_key:
            fwd_headers["Authorization"] = f"Bearer {ep.api_key}"

        use_sched = ep.source != "omniroute-combo" and path in (
            "/v1/chat/completions",
            "/chat/completions",
            "/v1/completions",
            "/api/chat",
            "/api/generate",
        )
        is_fast = parsed is not None and _is_fast_non_reasoning_request(parsed)
        # is_background / peer_uid were computed above, before optimization.
        # Priority: lower = served first.
        #   0 = user foreground chat/agent on loopback (always wins the single slot)
        #   1 = fast compaction/title calls
        #   2 = background traffic (AlfaX root/judge/lab + Docker workers like ARTEX)
        if is_background or is_docker_client:
            priority = 2
        elif is_fast:
            priority = 1
        else:
            priority = 0
        req_kind = (
            "omniroute" if ep.source == "omniroute-combo"
            else (
                "background/alfax" if is_background
                else ("background/docker" if is_docker_client else ("compaction/fast" if is_fast else "agent/chat"))
            )
        )
        # Reserve GPU for interactive clients: tag Docker/background traffic and shed if interactive waits.
        fwd_headers["X-Priority"] = "background" if (is_background or is_docker_client) else "interactive"
        if use_sched and (is_background or is_docker_client):
            with _FG_LOCK:
                fg_waiting = _FOREGROUND_WAITING[0] > 0
            if fg_waiting:
                self._send_json(
                    429,
                    {"error": {"message": "local hub busy: interactive request prioritized, retry shortly", "type": "rate_limit"}},
                )
                return
            with _BACKGROUND_QUEUE_LOCK:
                if _BACKGROUND_QUEUE_COUNT[0] >= MAX_BACKGROUND_QUEUE:
                    self._send_json(
                        429,
                        {"error": {"message": "local hub busy: background queue full, retry later", "type": "rate_limit"}},
                    )
                    return
                _BACKGROUND_QUEUE_COUNT[0] += 1
                _counted_background = True
        else:
            _counted_background = False
            if use_sched:
                with _FG_LOCK:
                    _FOREGROUND_WAITING[0] += 1
        if use_sched:
            try:
                LOCAL_SCHEDULER.acquire(priority)
            finally:
                if not is_background:
                    with _FG_LOCK:
                        if _FOREGROUND_WAITING[0] > 0:
                            _FOREGROUND_WAITING[0] -= 1

        track_id = SPEED_TRACKER.start(model_id or "", req_kind, ep)
        timings_captured: dict | None = None
        usage_captured: dict | None = None
        req_ok = False
        conn: http.client.HTTPConnection | None = None
        try:
            up_resp, conn = self._forward_once(ep, body, fwd_headers)

            # Retry with progressively tighter trimming if a local backend rejects for n_ctx overflow.
            # Start at 0.85 so we keep maximum context while leaving ~19K output headroom for replies.
            if up_resp.status == 400 and ep.source != "omniroute-combo" and parsed is not None:
                cur_parsed = parsed
                for fill_ratio in (0.85, 0.72, 0.58, 0.42, 0.25):
                    err_raw = up_resp.read()
                    conn.close()
                    conn = None
                    retried = False
                    try:
                        err_obj = json.loads(err_raw.decode("utf-8", "ignore"))
                        err_info = err_obj.get("error") if isinstance(err_obj, dict) else None
                        if isinstance(err_info, dict) and err_info.get("type") == "exceed_context_size_error":
                            n_pt = int(err_info.get("n_prompt_tokens") or 0)
                            n_ctx = int(err_info.get("n_ctx") or 0)
                            trimmed = _trim_messages_for_context(cur_parsed, n_pt, n_ctx, fill_ratio=fill_ratio)
                            if trimmed is not None:
                                print(
                                    f"[local-llm-hub] overflow trim ({req_kind}): {n_pt} > {n_ctx} tokens, retrying fill_ratio={fill_ratio}",
                                    flush=True,
                                )
                                cur_parsed = trimmed
                                body = json.dumps(trimmed).encode("utf-8")
                                up_resp, conn = self._forward_once(ep, body, fwd_headers)
                                retried = True
                    except Exception:
                        pass
                    if not retried or up_resp.status != 400:
                        break
                if up_resp.status == 400 and conn is None:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(err_raw)))
                    self.end_headers()
                    self.wfile.write(err_raw)
                    return

            self.send_response(up_resp.status, up_resp.reason)
            for k, v in up_resp.getheaders():
                if k.lower() not in HOP_BY_HOP_HEADERS:
                    self.send_header(k, v)
            is_chunked = "chunked" in (up_resp.getheader("Transfer-Encoding") or "").lower()
            content_len = up_resp.getheader("Content-Length")
            if is_chunked or content_len is None:
                # Stream SSE / unknown-length payloads cleanly without buffering
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                while True:
                    chunk = up_resp.read1(8192)
                    if not chunk:
                        break
                    if track_id:
                        t_hit = SPEED_TRACKER.note_stream_chunk(track_id, chunk)
                        if t_hit:
                            timings_captured = t_hit
                    self.wfile.write(chunk)
                    self.wfile.flush()
                req_ok = up_resp.status == 200
            else:
                self.send_header("Content-Length", content_len)
                self.end_headers()
                data = up_resp.read()
                if data:
                    if track_id:
                        try:
                            obj = json.loads(data.decode("utf-8", "ignore"))
                            if isinstance(obj, dict):
                                if isinstance(obj.get("timings"), dict):
                                    timings_captured = obj["timings"]
                                if isinstance(obj.get("usage"), dict):
                                    usage_captured = obj["usage"]
                        except ValueError:
                            pass
                    self.wfile.write(data)
                req_ok = up_resp.status == 200
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            try:
                self._send_json(502, {"error": {"message": f"Local backend proxy error: {exc}", "type": "bad_gateway"}})
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            if track_id:
                SPEED_TRACKER.finish(track_id, timings=timings_captured, usage=usage_captured, ok=req_ok)
            if conn is not None:
                conn.close()
            if use_sched:
                LOCAL_SCHEDULER.release()
            if _counted_background:
                with _BACKGROUND_QUEUE_LOCK:
                    if _BACKGROUND_QUEUE_COUNT[0] > 0:
                        _BACKGROUND_QUEUE_COUNT[0] -= 1


def main() -> None:
    server = LocalHubServer((LISTEN_HOST, LISTEN_PORT), LocalHubHandler)
    print(f"[local-llm-hub] listening on http://{LISTEN_HOST}:{LISTEN_PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
