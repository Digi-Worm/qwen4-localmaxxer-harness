# Qwen 4 LocalMaxxer Harness

Complete, portable, one-command setup for running **uncensored Qwen 4 MoE GGUF** models locally on Linux (laptop GPU + RAM) with:

- **Patched LocalMaxxer `v0.3.0` (Rust + Vulkan + DFlash2 Turbo)** — keeps hot MoE experts in VRAM and runs cold experts in parallel on CPU/RAM, plus fixes for SWA bounds and native `<tool_call>` / `tool_prep` events.
- **Hardened OpenAI Bridge (`:3982`)** — full `tools` / `tool_calls` translation, `X-Priority: interactive` preemption over background Docker/`artex` traffic, 30s KV-cache cooldown, and background `max_tokens` cap.
- **Local LLM Priority Hub (`:11434`)** — auto-discovery OpenAI endpoint for `dsh`, `artex`, and Docker agents with automatic background priority tagging.
- **Qwen 4 Studio v3.1 AUTO (`:3990`)** — Claude-style responsive **mobile + laptop** autonomous multi-agent UI:
  - Unlimited `∞ Until Done` execution loop (with safety cap & loop detector)
  - Rolling auto-compaction (`65K` char threshold)
  - 17 tools including `update_plan`, `delegate_subtask`, `spawn_parallel_agents`, `memory_save/recall`, background tasks, file explorer
  - Live mid-task steering (`Steer` button + `POST /api/agent/steer`)
  - Detached iPhone lock-safe SSE replay & persistent sessions
- **Auto-Throttle Governor (`lmx-autoperf v2` + `nvidia-powerd`)** — automatically boosts to full performance/fans/Dynamic Boost when active and drops back to cool/balanced when idle (NVIDIA/ASUS Linux).
- **Meeting Copilot (`:3995`)** — local meeting notes, Web Speech mic transcript, and talking-point generator using your `agy` Gemini subscription or local Qwen 4.
- **One-click Desktop Launchers** — `Start-Qwen4-Agent`, `Meeting-Copilot`, and `OmniRoute-Control`.

> **Note:** This repo contains only the harness, patches, installers, and UI. Large `.gguf` model weights (~36 GB) and any DFlash2 turbo drafter are **not** bundled — point `--model-dir` (or place them under `~/models/`) to keep your exact uncensored GGUF.

---

## Architecture

```mermaid
flowchart LR
  Phone["Phone / Laptop Browser"] --> UI["Qwen 4 Studio v3.1 (:3990)<br/>X-Priority: interactive"]
  Meet["Meeting Copilot (:3995)"] --> Bridge
  DSH["dsh / artex / Docker"] --> Hub["Priority Hub (:11434)<br/>X-Priority: background"]
  UI --> Bridge["lmx-openai-bridge (:3982)<br/>Preemption + tool_prep"]
  Hub --> Bridge
  Bridge --> Engine["Patched LocalMaxxer v0.3.0<br/>Rust + Vulkan + DFlash2"]
  Perf["lmx-autoperf v2 + nvidia-powerd"] -.->|"monitors /slots & /api/health"| Engine
  Perf -.-> UI
```

---

## One-Command Install

Run this single line on any fresh Linux system (automatically installs dependencies, builds patched `lmx-engine`, wires services, and creates Desktop icons):

```bash
curl -fsSL https://raw.githubusercontent.com/Digi-Worm/qwen4-localmaxxer-harness/main/bootstrap.sh | bash
```

With model auto-linking, `dsh` config patch, and immediate start:

```bash
curl -fsSL https://raw.githubusercontent.com/Digi-Worm/qwen4-localmaxxer-harness/main/bootstrap.sh | bash -s -- --model-dir /path/to/your/ggufs --with-dsh --start
```

Or clone manually and run `install.sh`:

```bash
git clone https://github.com/Digi-Worm/qwen4-localmaxxer-harness.git && cd qwen4-localmaxxer-harness && ./install.sh --model-dir /path/to/your/ggufs --with-dsh --start
```

### Installer Flags

| Flag | Description |
| :--- | :--- |
| `--model-dir DIR` | Symlink all `*.gguf` shards from `DIR` into `~/models/lmx-root/qwen4-35b-a3b/custom-uncensored-Q4_K_M/` (auto-scans `~/models` if omitted). |
| `--turbo-dir DIR` | Symlink your DFlash2 turbo drafter folder to `.../turbo` (auto-detects `~/models/qwen4-turbo`). |
| `--with-dsh` | Install tuned `cordis.patch.yml` (`65536` ctx, `8192` maxTokens, `compaction-basic`) into `~/.dsh/profiles/{web,headless}/` (backs up existing files). |
| `--skip-build` | Skip cloning & compiling `lmx-engine` (useful if already built at `~/.local/bin/lmx-engine`). |
| `--skip-sudo` | Skip `apt`/`dnf`/`pacman`, `nvidia-powerd`, and `lmx-autoperf` setup. |
| `--skip-desktop` | Skip creating `~/Desktop/*.desktop` launchers. |
| `--start` | Launch the full stack immediately after installation. |
| `--dry-run` | Print what would happen without changing anything. |
| `--uninstall` | Remove installed harness scripts, units, and launchers (keeps models, sessions, and `~/agent-workspace`). |

---

## Tuning Environment Variables

Override any setting before running `~/scripts/start-qwen4-localmaxxer.sh`:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `LMX_CTX` | `65536` | Context window size (`32768` gives more VRAM expert slots). |
| `LMX_MARGIN_MB` | `200` | VRAM headroom left free for compositor/safety (`1655` slots on 8 GB RTX 4070). |
| `LMX_THREADS` | `min(nproc, 16)` | CPU worker threads for cold MoE experts. |
| `LMX_WARMT` | `4` | Warmup threads. |
| `LMX_TURBO_ON` | `1` | Enable DFlash2 turbo drafter (`0` to disable). |
| `LMX_BG_COOLDOWN_S` | `30` | Cooldown window protecting interactive KV cache after background preemption. |
| `LMX_BG_MAX_TOKENS` | `1536` | Token cap for background/Docker requests. |
| `CHAT_PIN` | *(empty)* | Optional LAN PIN required by Qwen 4 Studio (`:3990`). |

---

## Hardware & Performance Notes

- Tested on **ASUS ROG Zephyrus G16** (RTX 4070 Laptop 8 GB VRAM, 32 GB RAM, i9-14900HX, Kali Linux):
  - `Qwen4-35B-A3B-Uncensored-AD-Q4_K_M` (`35.93 GiB` across 2 shards): `1,655 / 10,240` experts cached in VRAM (`7.3 / 8.2 GiB`), ~`33–45 tok/s` on code/repetitive outputs and ~`20–30 tok/s` on open-ended reasoning (vs `9.2 tok/s` baseline `llama.cpp`).
- Non-ASUS or non-NVIDIA systems work cleanly — `install.sh` skips `nvidia-powerd` / ASUS `hwmon` calls gracefully when not present.

---

## Security & Repo Contents

- `.gitignore` strictly excludes `*.gguf`, `*.bin`, `sessions/`, `meeting-notes/`, `agent-workspace/`, `.env`, logs, PIDs, and Rust build artifacts.
- Set `CHAT_PIN` if exposing port `3990` on an untrusted Wi-Fi network.
- `qwen4-lan-chat.py` includes dangerous-command confirmation guards and blocks self-benchmarking against `127.0.0.1:3982/v1/chat/completions`.

---

## LocalMaxxer Patch Summary (`engine-patches/localmaxxer-v0.3.0.patch`)

1. `engine/src/gmodel.rs`: safe bounds check `self.cpu.cfg.swa.get(l).copied().unwrap_or(false)` fixing MTP crash on non-SWA layers.
2. `engine/src/runtime.rs`: resets `self.call_sent = 0` and includes `"text": s.as_str()` on `tool_prep` `state: "end"` IPC events so native `<tool_call>` payloads are forwarded intact to `dsh`, `artex`, and Qwen 4 Studio.
