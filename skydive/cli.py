"""Command-line interface for Local Codex Skydive."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from rich.console import Console
from rich.table import Table

from skydive.agent import SkydiveAgent
from skydive.config import MODEL_PRESETS, SkydiveConfig
from skydive.hud_bridge import HudBridge
from skydive.live import LiveSession
from skydive.llm import VLLMClient
from skydive.mac_bridge import MacBridge
from skydive.perception import PerceptionEngine


async def _cmd_doctor(config: SkydiveConfig, console: Console) -> int:
    table = Table(title="Local Codex Skydive — System Doctor")
    table.add_column("Check", style="cyan")
    table.add_column("Status")
    table.add_column("Details", style="dim")

    bridge = MacBridge()
    ok_all = True

    try:
        perms = await bridge.permissions()
        screen = perms.get("screen", {})
        table.add_row(
            "Native Helper (skydive-mac)",
            "[green]OK[/]",
            f"{bridge.binary_path} ({screen.get('width')}x{screen.get('height')} @{screen.get('scale')}x)",
        )
        ax_ok = bool(perms.get("accessibility"))
        sr_ok = bool(perms.get("screen_recording"))
        table.add_row(
            "macOS Accessibility",
            "[green]GRANTED[/]" if ax_ok else "[red]MISSING[/]",
            "Required for AXUIElement SoM, CGEvent input, and global Cmd+Shift+Esc killswitch"
            if not ax_ok
            else "Ready",
        )
        table.add_row(
            "macOS Screen Recording",
            "[green]GRANTED[/]" if sr_ok else "[red]MISSING[/]",
            "System Settings -> Privacy & Security -> Screen Recording" if not sr_ok else "Ready",
        )
        if not ax_ok or not sr_ok:
            ok_all = False
    except Exception as exc:
        ok_all = False
        table.add_row("Native Helper (skydive-mac)", "[red]ERROR[/]", str(exc))

    client = VLLMClient(config.llm)
    try:
        models = await client.list_models()
        found = config.llm.model in models
        status = "[green]ONLINE[/]" if found else "[yellow]MODEL MISMATCH[/]"
        table.add_row(
            f"vLLM Endpoint ({config.llm.base_url})",
            status,
            f"Available: {', '.join(models) or '(none)'} | Configured: {config.llm.model}",
        )
        if not models:
            ok_all = False
    except Exception as exc:
        ok_all = False
        table.add_row(
            f"vLLM Endpoint ({config.llm.base_url})",
            "[red]UNREACHABLE[/]",
            f"{exc} (Check llm.base_url in config.toml or start your local VLM server)",
        )
    finally:
        await client.aclose()

    console.print(table)
    return 0 if ok_all else 1


async def _cmd_capture_test(config: SkydiveConfig, out_dir: Path, console: Console) -> int:
    bridge = MacBridge()
    engine = PerceptionEngine(bridge, config.perception, out_dir)
    state = await engine.observe()
    console.print(f"[green]Captured frame #{state.frame_index}[/]")
    console.print(f"  Raw PNG: {state.raw_image_path}")
    console.print(f"  SoM JPG: {state.som_image_path}")
    console.print(f"  {state.format_elements_prompt()}")
    return 0


async def _cmd_hud_demo(config: SkydiveConfig, console: Console) -> int:
    """Launch the native SwiftUI Floating Capsule HUD in interactive demo mode."""
    done_event = asyncio.Event()
    paused = False
    dry_run = True

    def on_cmd(msg: dict[str, object]) -> None:
        nonlocal paused, dry_run
        cmd = str(msg.get("cmd", ""))
        console.print(f"[cyan][HUD -> Python][/] {msg}")
        if cmd == "stop":
            hud.log("Emergency STOP triggered from HUD!", level="error")
            hud.update_state(status="stopped", summary="Emergency stopped")
            done_event.set()
        elif cmd == "pause":
            paused = True
            hud.update_state(status="paused", summary="Paused — click Play or type to steer")
            hud.log("Paused by user", level="warn")
        elif cmd == "resume":
            paused = False
            hud.update_state(status="running", summary="Resumed demo loop")
            hud.log("Resumed by user", level="info")
        elif cmd == "steer":
            text = str(msg.get("text", ""))
            paused = False
            hud.update_state(status="thinking", summary=f"Steering: {text}")
            hud.log(f"[STEERING] {text}", level="steer")
        elif cmd == "toggle_dryrun":
            dry_run = not dry_run
            hud.update_state(dry_run=dry_run)
            hud.log(f"Dry-Run toggled -> {dry_run}", level="info")
        elif cmd == "confirm_response":
            approved = bool(msg.get("approved", False))
            steering = msg.get("steering")
            if steering:
                hud.log(f"Denied risky action & steered: {steering}", level="steer")
                hud.update_state(status="thinking", summary=f"Steering: {steering}")
            elif approved:
                hud.log("User APPROVED high-risk action", level="action")
                hud.update_state(status="running", summary="Executing approved action...")
            else:
                hud.log("User DENIED high-risk action", level="warn")
                hud.update_state(status="running", summary="Skipped denied action")

    hud = HudBridge(on_command=on_cmd)
    await hud.start()
    hud.update_state(
        status="running",
        step=1,
        max_steps=10,
        model=config.llm.model,
        app="Desktop (Demo)",
        mode=config.safety.mode,
        dry_run=dry_run,
        summary="HUD Demo Active — try Pause, Steering, Confirm, or 急停",
    )
    hud.log("Connected to native SwiftUI Floating Capsule HUD (sharingType=.none)", level="info")
    hud.log("Tip: This floating pill is invisible to screencapture!", level="action")
    hud.show_confirm("[HIGH] run_shell('rm -rf ./tmp_demo') — Demo safety confirmation", risk="high")

    console.print("[green]Floating HUD launched![/] Interact with the pill at the top-center of your screen (click 急停 to exit).")
    try:
        await done_event.wait()
        await asyncio.sleep(0.3)
    finally:
        await hud.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="skydive",
        description="Local Codex Skydive — real-time multimodal macOS Computer-Use Agent",
    )
    parser.add_argument("--config", type=str, default=None, help="Path to config.toml")
    parser.add_argument(
        "--preset",
        choices=sorted(MODEL_PRESETS.keys()),
        default=None,
        help="Model preset (qwen397b, qwen122b, qwen4)",
    )
    parser.add_argument("--base-url", type=str, default=None, help="Override OpenAI-compatible base URL")
    parser.add_argument("--model", type=str, default=None, help="Override served model name")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Check macOS permissions, native helper, and local vLLM endpoint")

    cap = sub.add_parser("capture-test", help="Capture one screen frame + AXUIElement SoM overlay without running LLM")
    cap.add_argument("--out", type=str, default="runs/capture_test", help="Output directory")

    sub.add_parser("hud-demo", help="Launch the native SwiftUI Floating Capsule HUD in interactive demo mode")

    live_p = sub.add_parser("live", help="Persistent always-on interactive Floating HUD mode (continuous tasks)")
    live_p.add_argument(
        "--mode",
        choices=["strict", "confirm", "auto"],
        default=None,
        help="Safety confirmation mode (default: confirm)",
    )
    live_p.add_argument("--dry-run", action="store_true", help="Observe and plan actions without executing them")
    live_p.add_argument("--fast", action="store_true", help="Enable low-latency fast mode")
    live_p.add_argument("--max-steps", type=int, default=None, help="Max steps per task")

    run_p = sub.add_parser("run", help="Run an interactive Skydive Computer-Use task with Mid-flight Steering")
    run_p.add_argument("goal", type=str, help="Natural language goal for the agent")
    run_p.add_argument(
        "--mode",
        choices=["strict", "confirm", "auto"],
        default=None,
        help="Safety confirmation mode (default: confirm)",
    )
    run_p.add_argument("--dry-run", action="store_true", help="Observe and plan actions without executing them")
    run_p.add_argument("--fast", action="store_true", help="Enable low-latency fast mode (disables long thinking)")
    run_p.add_argument("--max-steps", type=int, default=None, help="Max steps before stopping")
    run_p.add_argument("--no-hud", action="store_true", help="Disable the native floating HUD window")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    console = Console()

    config = SkydiveConfig.load(config_path=args.config, preset=args.preset)
    if args.base_url:
        config.llm.base_url = args.base_url
    if args.model:
        config.llm.model = args.model

    if args.command == "doctor":
        return asyncio.run(_cmd_doctor(config, console))

    if args.command == "capture-test":
        return asyncio.run(_cmd_capture_test(config, Path(args.out), console))

    if args.command == "hud-demo":
        return asyncio.run(_cmd_hud_demo(config, console))

    if args.command == "live":
        if args.mode:
            config.safety.mode = args.mode
        if args.dry_run:
            config.safety.dry_run = True
        if args.fast:
            config.llm.fast_mode = True
        if args.max_steps is not None:
            config.safety.max_steps = args.max_steps

        session = LiveSession(config, console=console)
        asyncio.run(session.run())
        return 0

    if args.command == "run":
        if args.mode:
            config.safety.mode = args.mode
        if args.dry_run:
            config.safety.dry_run = True
        if args.fast:
            config.llm.fast_mode = True
        if args.max_steps is not None:
            config.safety.max_steps = args.max_steps

        agent = SkydiveAgent(config, console=console, use_hud=not args.no_hud)
        asyncio.run(agent.run(args.goal))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
