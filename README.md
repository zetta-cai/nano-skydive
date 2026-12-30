# Local Codex Skydive

A local, real-time multimodal macOS Computer-Use Agent with native **SwiftUI Floating Capsule HUD**, **Accessibility + Set-of-Mark (SoM)** visual grounding, **4-layer safety & instant-interrupt defenses**, and **Mid-flight Steering**.

Works with any OpenAI-compatible vision-language model endpoint (e.g., local vLLM serving `Qwen3.5-397B-A17B`, `Qwen3.5-122B-A10B`, `Qwen4-35B-A3B`, or cloud endpoints configured in `config.toml`).

## Key Capabilities

- **Open-Source PydanticAI V2 Harness + MCP Client**
  - Powered by [`pydantic-ai`](https://github.com/pydantic/pydantic-ai) V2 (`OpenAIChatModel`, typed `@agent.tool`, `RunContext`, `MCPToolset`, real `RunUsage` token tracking).
  - Plug in any external MCP server via `[[mcp_servers]]` in `config.toml` (e.g., Chrome DevTools / Playwright / Filesystem / custom HTTP or stdio MCP servers).
  - Token-aware auto-compaction + sliding vision window (`prune_vision_history`) keeps vLLM Prefix Caching hot without blowing up context.
- **Hybrid Perception (Screen + macOS Accessibility + Set-of-Mark)**
  - Native Swift helper (`native/skydive_mac.swift`) captures the screen and frontmost `AXUIElement` tree in parallel.
  - Draws numbered SoM badges `[1]`, `[2]` (password inputs automatically marked `[P#]` in red and redacted) with Retina logical coordinate mapping.
  - Fast L1 pixel diffing skips redundant VLM calls when the screen is idle.
- **Persistent Always-On Floating Capsule HUD (`skydive live`)**
  - Native SwiftUI + AppKit light-glass floating pill (`native/skydive_hud.swift`) with `sharingType = .none` so screenshots never capture the HUD itself.
  - Multi-turn session memory, `/new` new session, `/compact` semantic context compression (plus automatic compaction), and instant **Mid-flight Steering** input bar.
- **4-Layer Safety & Instant-Interrupt Defense**
  1. **Hardware Killswitch**: Global `Cmd+Shift+Escape` hotkey, top-left Failsafe Corner `(<=5px, <=5px)`, red **STOP** pill, and `Ctrl+C`.
  2. **Action Policy & Confirmation Gate**: Hard-blocks `AXSecureTextField` password inputs and catastrophic shell commands; requires explicit confirmation for destructive shell commands, sensitive UI buttons (Delete / Send / Pay / Checkout), and sensitive apps; supports `strict` / `confirm` / `auto` modes + `LoopGuard`.
  3. **Mid-flight Steering**: Type any instruction while the model is streaming to immediately abort the in-flight request and redirect on the next frame.
  4. **Dry-Run & Audit Trail**: `--dry-run` previews actions without touching input devices; every run logs to `runs/<timestamp>/audit.jsonl`.

## Setup

1. **Copy the sample configuration** (never commit `config.toml` — it is gitignored):
   ```bash
   cp config.example.toml config.toml
   ```
   Edit `config.toml` to set your `llm.base_url`, `llm.api_key`, and `llm.model` (or override via `SKYDIVE_BASE_URL`, `SKYDIVE_API_KEY`, `SKYDIVE_MODEL`).

2. **Compile the native macOS Swift helpers** (`bin/skydive-mac` and `bin/skydive-hud`):
   ```bash
   make -C native
   ```

3. **Grant macOS permissions** (to the terminal app you run `skydive` from):
   - System Settings → Privacy & Security → **Accessibility**
   - System Settings → Privacy & Security → **Screen Recording**

4. **Verify system readiness**:
   ```bash
   python3 -m skydive.cli doctor
   ```

## Usage

### Persistent Floating Capsule HUD (Recommended)
```bash
python3 -m skydive.cli live --mode confirm
```
- Type a goal when `IDLE` to start; type anything while `RUNNING`/`THINKING` to steer mid-flight.
- Click red **急停** (or `Cmd+Shift+Esc` / top-left corner) to abort the current task and return to `IDLE`.
- Use `+` (`/new`) for a new session, **压缩记忆** (`/compact`) to summarize older turns, and `×` (`/quit`) to close.

### Single-Shot Task
```bash
# Safe dry-run (observes and plans without executing)
python3 -m skydive.cli run --dry-run "Summarize the frontmost window"

# Live run with confirmation gate
python3 -m skydive.cli run --mode confirm "Open Calculator and compute 29 * 37"
```

### Run Unit Tests
```bash
python3 -m unittest discover -s tests -v
```

## Development Log
See [DEVLOG.md](DEVLOG.md) for engineering notes, latency profiling, and post-mortems of real-world issues encountered during development.
