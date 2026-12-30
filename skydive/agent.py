"""Main SkydiveAgent orchestrator powered by the open-source PydanticAI V2 Harness."""

from __future__ import annotations

import asyncio
import datetime as dt
import signal
from contextlib import AsyncExitStack
from pathlib import Path

from rich.console import Console
from rich.panel import Panel

from skydive.actions import ActionExecutor
from skydive.config import SkydiveConfig
from skydive.harness import (
    HarnessSession,
    SkydiveDeps,
    build_mcp_toolsets,
    build_skydive_agent,
)
from skydive.hud_bridge import HudBridge
from skydive.mac_bridge import KillswitchWatcher, MacBridge
from skydive.perception import PerceptionEngine
from skydive.safety import AuditLogger, LoopGuard, SafetyGate
from skydive.steering import SteeringController


class SkydiveAgent:
    """Real-time multimodal macOS Computer-Use Agent backed by PydanticAI V2 + MCPToolset."""

    def __init__(
        self,
        config: SkydiveConfig,
        console: Console | None = None,
        use_hud: bool = True,
        external_hud: HudBridge | None = None,
        manage_io: bool = True,
    ) -> None:
        self.config = config
        self.console = console or Console()
        self.use_hud = use_hud
        self._external_hud = external_hud
        self._manage_io = manage_io
        self.bridge = MacBridge()
        self.safety_gate = SafetyGate(config.safety)
        self.loop_guard = LoopGuard(
            max_same=config.safety.max_consecutive_same_action,
            max_errors=config.safety.max_consecutive_errors,
        )
        self.executor = ActionExecutor(self.bridge, config.runtime)
        self.hud: HudBridge | None = external_hud
        self.steering = SteeringController(
            config=config,
            on_notice=self._emit_notice,
        )
        self._killswitch: KillswitchWatcher | None = None
        self._sigint_count = 0

    def _emit_notice(self, msg: str) -> None:
        self.console.print(f"[bold yellow]{msg}[/]")
        if self.hud is not None:
            level = "warn" if any(k in msg for k in ("PAUSED", "STOPPED", "CONFIRM")) else "steer"
            self.hud.log(msg, level=level)
            if "[PAUSED]" in msg:
                self.hud.update_state(status="paused", summary=msg)
            elif "[RESUMED]" in msg:
                self.hud.update_state(status="running", summary="Resumed")
            elif "[STOPPED]" in msg:
                self.hud.update_state(status="stopped", summary=msg)
            elif "[CONFIG]" in msg:
                self.hud.update_state(mode=self.config.safety.mode, dry_run=self.config.safety.dry_run)

    def _install_sigint_handler(self) -> None:
        loop = asyncio.get_running_loop()

        def _on_sigint() -> None:
            self._sigint_count += 1
            if self._sigint_count == 1 and not self.steering.is_paused and not self.steering.is_stopped:
                self.steering.pause("Ctrl+C received (press Ctrl+C again to stop immediately)")
            else:
                self.steering.trigger_stop("Ctrl+C emergency stop")

        try:
            loop.add_signal_handler(signal.SIGINT, _on_sigint)
        except NotImplementedError:
            pass

    async def run(self, goal: str, shared_session: HarnessSession | None = None) -> str:
        run_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        run_dir = Path(self.config.runtime.runs_dir) / run_id
        frames_dir = run_dir / "frames"
        audit = AuditLogger(run_dir / "audit.jsonl")
        perception = PerceptionEngine(self.bridge, self.config.perception, frames_dir)

        if shared_session is not None:
            session = shared_session
            session.start_new_goal(goal)
        else:
            session = HarnessSession(self.config)
            session.start_new_goal(goal)

        mcp_toolsets = build_mcp_toolsets(self.config.mcp_servers)
        pydantic_agent = build_skydive_agent(self.config, mcp_toolsets=mcp_toolsets)

        audit.log(
            "session_start",
            goal=goal,
            harness="pydantic-ai-v2",
            model=self.config.llm.model,
            safety_mode=self.config.safety.mode,
            dry_run=self.config.safety.dry_run,
            mcp_servers=[t.id for t in mcp_toolsets],
        )

        mcp_label = f"  |  MCP: [magenta]{len(mcp_toolsets)}[/]" if mcp_toolsets else ""
        self.console.print(
            Panel.fit(
                f"[bold cyan]nano-skydive[/] [dim](PydanticAI V2 Harness)[/]  |  Model: [green]{self.config.llm.model}[/]{mcp_label}\n"
                f"Goal: [white]{goal}[/]\n"
                f"Safety: [yellow]{self.config.safety.mode}[/]  |  "
                f"Dry-Run: [yellow]{self.config.safety.dry_run}[/]  |  "
                f"Killswitch: [red]Cmd+Shift+Esc[/] or [red]Top-Left Corner[/] or [red]Ctrl+C[/]\n"
                f"Mid-flight Steering: type any text + Enter at any time (or /pause /resume /stop /status)",
                border_style="cyan",
            )
        )

        # Pre-flight permission check so missing Accessibility never causes silent no-op clicks
        try:
            perms = await self.bridge.permissions()
            if not perms.get("accessibility", False) and not self.config.safety.dry_run:
                self.console.print(
                    "[bold red]WARNING: macOS Accessibility is NOT granted to this terminal app![/]\n"
                    "  Without Accessibility, SoM element detection returns 0 elements and mouse/keyboard clicks are ignored by macOS.\n"
                    "  Fix: System Settings -> Privacy & Security -> Accessibility -> enable your terminal app (e.g. Terminal / iTerm2)."
                )
        except Exception:
            pass

        # Start native floating HUD if enabled (or reuse external persistent HUD)
        if self._external_hud is not None:
            self.hud = self._external_hud
            self.hud.update_state(
                status="running",
                step=0,
                max_steps=self.config.safety.max_steps,
                turns=session.total_turns,
                model=self.config.llm.model,
                mode=self.config.safety.mode,
                dry_run=self.config.safety.dry_run,
                summary=f"Goal: {goal}",
            )
            self.hud.log(f"Started task: {goal}", level="info")
        elif self.use_hud:
            try:
                self.hud = HudBridge(on_command=self.steering.handle_hud_command)
                await self.hud.start()
                self.hud.update_state(
                    status="running",
                    step=0,
                    max_steps=self.config.safety.max_steps,
                    turns=session.total_turns,
                    model=self.config.llm.model,
                    mode=self.config.safety.mode,
                    dry_run=self.config.safety.dry_run,
                    summary=f"Goal: {goal}",
                )
                self.hud.log(f"Started task: {goal}", level="info")
            except Exception as exc:
                self.console.print(f"[dim]HUD unavailable ({exc}); continuing in terminal-only mode.[/]")
                self.hud = None

        # Start global killswitch watcher (when managing our own IO)
        if self._manage_io and self.config.safety.enable_global_killswitch:
            self._killswitch = KillswitchWatcher(
                bridge=self.bridge,
                corner_px=self.config.safety.failsafe_corner_px,
                on_trigger=lambda reason: (
                    audit.log("killswitch", reason=reason),
                    self.steering.trigger_stop(f"EMERGENCY KILLSWITCH: {reason}"),
                ),
            )
            await self._killswitch.start()

        if self._manage_io:
            self._install_sigint_handler()
            self.steering.start_stdin_reader()

        final_summary = "Stopped before completion."
        last_action_executed = True

        try:
            async with AsyncExitStack() as stack:
                # Enter any configured MCPToolset servers for the duration of the task
                if mcp_toolsets:
                    await stack.enter_async_context(pydantic_agent)

                for step in range(1, self.config.safety.max_steps + 1):
                    if not await self.steering.wait_if_paused():
                        final_summary = self.steering.stop_reason or "Stopped by user."
                        break

                    # Token-aware auto-compaction between steps
                    if session.should_auto_compact():
                        self.console.print("[cyan][AUTO-COMPACT] Compressing older context...[/]")
                        await session.compact()

                    # 1. Observe screen + Accessibility tree + SoM (parallel JPEG + AX)
                    screen = await perception.observe()
                    steering_notes = self.steering.drain_steering()
                    audit.log(
                        "observation",
                        step=step,
                        frame=screen.frame_index,
                        app=screen.frontmost_app,
                        window=screen.window_title,
                        elements=len(screen.elements),
                        diff=round(screen.diff_score, 4),
                        steering=steering_notes,
                    )

                    if (
                        step > 1
                        and not last_action_executed
                        and not steering_notes
                        and screen.diff_score < self.config.perception.min_frame_diff
                    ):
                        await asyncio.sleep(0.30)
                        continue

                    self.console.print(
                        f"\n[bold blue]Step {step}/{self.config.safety.max_steps}[/] "
                        f"App=[cyan]{screen.frontmost_app or '?'}[/] "
                        f"SoM=[green]{len(screen.elements)}[/] "
                        f"Diff=[dim]{screen.diff_score:.3f}[/] "
                        f"Frame=[dim]{screen.som_image_path}[/]"
                    )
                    if self.hud is not None:
                        self.hud.update_state(
                            status="thinking",
                            step=step,
                            max_steps=self.config.safety.max_steps,
                            turns=session.total_turns + 1,
                            app=screen.frontmost_app,
                            mode=self.config.safety.mode,
                            dry_run=self.config.safety.dry_run,
                            summary=f"Thinking on {screen.frontmost_app or 'Desktop'} ({len(screen.elements)} SoM)...",
                        )

                    deps = SkydiveDeps(
                        config=self.config,
                        screen=screen,
                        safety_gate=self.safety_gate,
                        loop_guard=self.loop_guard,
                        executor=self.executor,
                        steering=self.steering,
                        audit=audit,
                        console=self.console,
                        hud=self.hud,
                        step=step,
                    )

                    # 2. Execute 1 PydanticAI step (immediately cancellable by Mid-flight Steering)
                    step_task = asyncio.create_task(
                        session.step(pydantic_agent, deps=deps, steering_notes=steering_notes),
                        name=f"pydantic-ai-step-{step}",
                    )
                    self.steering.set_inflight_task(step_task)
                    try:
                        outcome = await step_task
                    except asyncio.CancelledError:
                        if self.steering.is_stopped:
                            final_summary = self.steering.stop_reason or "Stopped during inference."
                            break
                        # Aborted due to mid-flight steering or pause; re-observe immediately on next loop
                        last_action_executed = True
                        continue
                    finally:
                        self.steering.set_inflight_task(None)

                    self.console.print(
                        f"[dim]Harness: total={outcome.total_ms:.0f}ms, "
                        f"tokens_in={outcome.input_tokens}, tokens_out={outcome.output_tokens}, "
                        f"tools={outcome.tool_count}[/]"
                    )
                    audit.log(
                        "harness_step",
                        step=step,
                        total_ms=round(outcome.total_ms, 1),
                        input_tokens=outcome.input_tokens,
                        output_tokens=outcome.output_tokens,
                        tools=deps.executed_tools,
                        text=outcome.text_output[:500],
                    )

                    if outcome.text_output:
                        self.console.print(f"[green]Assistant:[/] {outcome.text_output}")
                        if self.hud is not None:
                            self.hud.log(outcome.text_output[:300], level="info")
                        if outcome.tool_count == 0:
                            final_summary = outcome.text_output
                            break

                    if outcome.aborted or self.steering.is_stopped:
                        final_summary = self.steering.stop_reason or "Aborted."
                        break

                    if outcome.terminal_tool == "done":
                        final_summary = outcome.terminal_output or "Task completed."
                        break

                    last_action_executed = outcome.action_executed

                    if last_action_executed and self.config.runtime.post_action_delay_ms > 0:
                        delay_task = asyncio.create_task(
                            asyncio.sleep(self.config.runtime.post_action_delay_ms / 1000.0)
                        )
                        self.steering.set_inflight_task(delay_task)
                        try:
                            await delay_task
                        except asyncio.CancelledError:
                            pass
                        finally:
                            self.steering.set_inflight_task(None)
                else:
                    final_summary = f"Reached max_steps ({self.config.safety.max_steps})."
        finally:
            if self._manage_io:
                self.steering.stop_stdin_reader()
            if self.hud is not None and self._external_hud is None:
                self.hud.update_state(status="stopped", summary=final_summary[:100])
                await asyncio.sleep(0.2)
                await self.hud.stop()
            if self._killswitch is not None:
                await self._killswitch.stop()
            audit.log("session_end", summary=final_summary)

        self.console.print(
            Panel.fit(f"[bold green]Session Finished[/]\n{final_summary}\nAudit: {run_dir / 'audit.jsonl'}")
        )
        return final_summary
