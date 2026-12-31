# Qwen 4 LocalMaxxer Harness

Minimal, portable, one-command setup for the **fastest local uncensored Qwen 4 MoE** stack plus the **Qwen 4 Studio v4.1** responsive mobile/laptop autonomous GUI harness.

Includes **only** the Qwen 4 engine, auto-throttle governor, OpenAI bridge, Studio GUI, and one-click launcher — nothing extra.

- **Patched LocalMaxxer `v0.3.0` (Rust + Vulkan + DFlash2 Turbo)** — keeps hot MoE experts in VRAM (`1,655 / 10,240` on 8 GB RTX 4070 with `LMX_MARGIN_MB=200`, `LMX_CTX=65536`) and runs cold experts in parallel on CPU/RAM, plus fixes for SWA bounds and native `<tool_call>` / `tool_prep` events.
- **OpenAI-compatible Bridge (`:3982`)** — full `tools` / `tool_calls` translation, `X-Priority: interactive` preemption, 30s KV-cache cooldown, and background `max_tokens` cap.
- **Qwen 4 Studio v4.1 (`:3990`)** — Claude-style responsive **mobile + laptop** autonomous multi-agent UI:
  - **True indefinite loop (`∞ Until Verified`)** — zero 200-step cap; never stops prematurely on announced actions (`"Let me..."`) or unfinished plan steps
  - **Completion Gate + Independent QA Critic** (`finish_task` tool + `Auto-Verify` toggle) — verifies real tool evidence before marking complete
  - **Dynamic N-Agent Orchestrator** (`spawn_parallel_agents` + `delegate_subtask`, no fixed cap on N, depth-2 nesting, live Agent Team Tree widget, `Auto-Team` toggle)
  - **Collapsible `⚙ Params` panel** — `Temperature`, `Top-P`, `Repeat Penalty`, `Think` (`Off`/`Low`/`Medium`/`High`), `Max tok` (up to `16384`), custom system instructions
  - Rolling auto-compaction (`65K` char threshold), 18 tools, live mid-task steering (`Steer` button), one-tap `▶ Continue`, detached iPhone lock-safe SSE replay & persistent sessions
- **Auto-Throttle Governor (`lmx-autoperf v2` + `nvidia-powerd`)** — automatically boosts to full performance/fans/Dynamic Boost when active and drops back to cool/balanced when idle (NVIDIA/ASUS Linux).
- **One-click Desktop Launcher** — `Start-Qwen4-Agent.desktop`.

> **Note:** Large `.gguf` model weights (~36 GB) and any DFlash2 turbo drafter are **not** bundled in Git. Point `--model-dir` (or place them under `~/models/`) to keep your exact uncensored GGUF.

---

## Architecture

```mermaid
flowchart LR
  Phone["Phone / Laptop Browser"] --> UI["Qwen 4 Studio v4.1 (:3990)<br/>X-Priority: interactive"]
  UI --> Bridge["lmx-openai-bridge (:3982)<br/>tool_prep + preemption"]
  Bridge --> Engine["Patched LocalMaxxer v0.3.0<br/>Rust + Vulkan + DFlash2"]
  Perf["lmx-autoperf v2 + nvidia-powerd"] -.->|"monitors /slots & /api/health"| Engine
  Perf -.-> UI
```

---

## One-Command Install

```bash
curl -fsSL https://raw.githubusercontent.com/Digi-Worm/qwen4-localmaxxer-harness/main/bootstrap.sh | bash
```

With automatic download of the exact uncensored Qwen 4 GGUF (`35.9 GiB`) + DFlash2 Turbo drafter (`754 MiB`, SHA256-verified) and immediate start:

```bash
curl -fsSL https://raw.githubusercontent.com/Digi-Worm/qwen4-localmaxxer-harness/main/bootstrap.sh | bash -s -- --download-model --start
```

Or reuse existing GGUF files on disk:

```bash
curl -fsSL https://raw.githubusercontent.com/Digi-Worm/qwen4-localmaxxer-harness/main/bootstrap.sh | bash -s -- --model-dir /path/to/your/ggufs --start
```

### Installer Flags

| Flag | Description |
| :--- | :--- |
| `--download-model` | Download `Qwen4-35B-A3B-Uncensored-AD-Q4_K_M` (`AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF`, `35.9 GiB`, resumable) + DFlash2 Turbo (`754 MiB`, SHA256-verified). |
| `--download-turbo` | Download only the DFlash2 Turbo drafter (`RadixArk/Qwen4-35B-A3B-Dflash2`, `754 MiB`, SHA256-verified). |
| `--model-dir DIR` | Symlink all `*.gguf` shards from `DIR` into `~/models/lmx-root/qwen4-35b-a3b/custom-uncensored-Q4_K_M/` (auto-scans `~/models` if omitted). |
| `--turbo-dir DIR` | Symlink your DFlash2 turbo drafter folder to `.../turbo` (auto-detects `~/models/qwen4-turbo`). |
| `--skip-build` | Skip cloning & compiling `lmx-engine` (if already built at `~/.local/bin/lmx-engine`). |
| `--skip-sudo` | Skip `apt`/`dnf`/`pacman`, `nvidia-powerd`, and `lmx-autoperf` setup. |
| `--skip-desktop` | Skip creating `~/Desktop/Start-Qwen4-Agent.desktop`. |
| `--start` | Launch the stack immediately after installation. |
| `--dry-run` | Print what would happen without changing anything. |
| `--uninstall` | Remove installed harness scripts, units, and launcher (keeps models, sessions, and `~/agent-workspace`). |

---

## Tuning Environment Variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `LMX_CTX` | `65536` | Context window size (`32768` gives extra VRAM expert slots). |
| `LMX_MARGIN_MB` | `200` | VRAM headroom reserved for compositor/safety (`1,655` slots on 8 GB RTX 4070). |
| `LMX_THREADS` | `min(nproc, 16)` | CPU worker threads for cold MoE experts. |
| `LMX_WARMT` | `4` | Warmup threads. |
| `LMX_TURBO_ON` | `1` | Enable DFlash2 turbo drafter (`0` to disable). |
| `CHAT_PIN` | *(empty)* | Optional LAN PIN required by Qwen 4 Studio (`:3990`). |

---

## Hardware & Performance Notes

- Tested on **ASUS ROG Zephyrus G16** (RTX 4070 Laptop 8 GB VRAM, 32 GB RAM, i9-14900HX, Kali Linux):
  - `Qwen4-35B-A3B-Uncensored-AD-Q4_K_M` (`35.93 GiB`, 2 shards): `1,655 / 10,240` experts cached in VRAM (`7.3 / 8.2 GiB`), ~`33–45 tok/s` on code/repetitive outputs and ~`20–30 tok/s` on open-ended reasoning (vs `9.2 tok/s` baseline `llama.cpp`).
- Non-ASUS / non-NVIDIA systems work cleanly — `install.sh` skips `nvidia-powerd` / ASUS `hwmon` calls gracefully when absent.

---

## LocalMaxxer Patch (`engine-patches/localmaxxer-v0.3.0.patch`)

1. `engine/src/gmodel.rs`: safe bounds check `self.cpu.cfg.swa.get(l).copied().unwrap_or(false)` fixing MTP crash on non-SWA layers.
2. `engine/src/runtime.rs`: resets `self.call_sent = 0` and includes `"text": s.as_str()` on `tool_prep` `state: "end"` IPC events so native `<tool_call>` payloads are forwarded intact.
