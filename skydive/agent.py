"""Main SkydiveAgent orchestrator combining perception, 397B streaming, safety, and steering."""

from __future__ import annotations

import asyncio
import datetime as dt
import signal
from pathlib import Path

from rich.console import Console
from rich.panel import Panel

from skydive.actions import SKYDIVE_TOOLS, ActionExecutor
from skydive.config import SkydiveConfig
from skydive.context import ContextManager
from skydive.hud_bridge import HudBridge
from skydive.llm import VLLMClient
from skydive.mac_bridge import FailsafeCornerError, KillswitchWatcher, MacBridge
from skydive.perception import PerceptionEngine
from skydive.safety import AuditLogger, LoopGuard, SafetyGate
from skydive.steering import SteeringController


class SkydiveAgent:
    """Real-time multimodal macOS Computer-Use Agent with defense-in-depth safety."""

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
        self.llm = VLLMClient(config.llm)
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

    async def run(self, goal: str, shared_context: ContextManager | None = None) -> str:
        run_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        run_dir = Path(self.config.runtime.runs_dir) / run_id
        frames_dir = run_dir / "frames"
        audit = AuditLogger(run_dir / "audit.jsonl")
        perception = PerceptionEngine(self.bridge, self.config.perception, frames_dir)
        if shared_context is not None:
            context = shared_context
            context.start_new_goal(goal)
        else:
            context = ContextManager(goal=goal, vision_window_size=self.config.perception.vision_window_size)

        audit.log(
            "session_start",
            goal=goal,
            model=self.config.llm.model,
            safety_mode=self.config.safety.mode,
            dry_run=self.config.safety.dry_run,
        )

        self.console.print(
            Panel.fit(
                f"[bold cyan]Local Codex Skydive[/]  |  Model: [green]{self.config.llm.model}[/]\n"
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
            for step in range(1, self.config.safety.max_steps + 1):
                if not await self.steering.wait_if_paused():
                    final_summary = self.steering.stop_reason or "Stopped by user."
                    break

                # 1. Observe screen + Accessibility tree + SoM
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

                # Incremental frame diff filter: if screen didn't change and no action/steering happened, wait briefly
                if (
                    step > 1
                    and not last_action_executed
                    and not steering_notes
                    and screen.diff_score < self.config.perception.min_frame_diff
                ):
                    await asyncio.sleep(0.35)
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
                        turns=len(context.turns) + 1,
                        app=screen.frontmost_app,
                        mode=self.config.safety.mode,
                        dry_run=self.config.safety.dry_run,
                        summary=f"Thinking on {screen.frontmost_app or 'Desktop'} ({len(screen.elements)} SoM)...",
                    )

                turn = context.add_observation(screen, steering_notes=steering_notes)
                messages = context.build_messages()

                # 2. Stream reasoning + tool call from 397B (immediately cancellable by Mid-flight Steering)
                stream_task = asyncio.create_task(
                    self.llm.stream_chat(
                        messages=messages,
                        tools=SKYDIVE_TOOLS,
                        on_content_delta=lambda d: self.console.print(d, end="", style="white", highlight=False),
                    ),
                    name=f"llm-step-{step}",
                )
                self.steering.set_inflight_task(stream_task)
                try:
                    response = await stream_task
                except asyncio.CancelledError:
                    if self.steering.is_stopped:
                        final_summary = self.steering.stop_reason or "Stopped during inference."
                        break
                    # Aborted due to mid-flight steering or pause; drop incomplete turn and re-observe immediately
                    context.turns.pop()
                    last_action_executed = True
                    continue
                finally:
                    self.steering.set_inflight_task(None)

                if response.content:
                    self.console.print()  # newline after streamed content

                ttft = f"{response.ttft_ms:.0f}ms" if response.ttft_ms is not None else "-"
                self.console.print(
                    f"[dim]LLM: TTFT={ttft}, total={response.total_ms:.0f}ms, "
                    f"tool_calls={len(response.tool_calls)}[/]"
                )
                context.record_assistant_response(turn, response)
                audit.log(
                    "llm_response",
                    step=step,
                    ttft_ms=response.ttft_ms,
                    total_ms=round(response.total_ms, 1),
                    content=response.content[:500],
                    tool_calls=[{"name": tc.name, "args": tc.arguments} for tc in response.tool_calls],
                )

                if not response.tool_calls:
                    last_action_executed = False
                    if response.content:
                        self.console.print(f"[green]Assistant:[/] {response.content}")
                    continue

                # 3. Evaluate Safety Gate and execute tool calls
                last_action_executed = False
                should_exit = False

                for tc in response.tool_calls:
                    if self.steering.is_stopped:
                        should_exit = True
                        break
                    if self.steering.has_pending_steering():
                        context.record_tool_result(
                            turn, tc.id, tc.name, "Skipped because user sent new mid-flight steering."
                        )
                        break

                    decision = self.safety_gate.evaluate(tc.name, tc.arguments, screen=screen)
                    audit.log(
                        "safety_decision",
                        step=step,
                        tool=tc.name,
                        args=tc.arguments,
                        allowed=decision.allowed,
                        needs_confirmation=decision.needs_confirmation,
                        risk=decision.risk,
                        reason=decision.reason,
                    )

                    if not decision.allowed:
                        msg = f"BLOCKED by safety gate ({decision.reason})"
                        self.console.print(f"[bold red]{msg}[/]")
                        context.record_tool_result(turn, tc.id, tc.name, msg)
                        continue

                    if decision.needs_confirmation and not self.config.safety.dry_run:
                        prompt_str = f"[{decision.risk.upper()}] {tc.name}({tc.arguments}) — {decision.reason}"
                        if self.hud is not None:
                            self.hud.show_confirm(prompt_str, risk=decision.risk)
                        outcome = await self.steering.request_confirmation(prompt_str)
                        if self.hud is not None:
                            self.hud.clear_confirm()
                        if outcome.aborted:
                            should_exit = True
                            break
                        if not outcome.approved:
                            if outcome.steering_note:
                                self.steering.push_steering(outcome.steering_note)
                                context.record_tool_result(
                                    turn,
                                    tc.id,
                                    tc.name,
                                    f"User denied action and steered: {outcome.steering_note}",
                                )
                            else:
                                context.record_tool_result(turn, tc.id, tc.name, "User denied this action.")
                            continue

                    # Execute action
                    try:
                        action_res = await self.executor.execute(
                            tc.name,
                            tc.arguments,
                            screen=screen,
                            dry_run=self.config.safety.dry_run,
                        )
                    except FailsafeCornerError as exc:
                        audit.log("killswitch", reason=str(exc))
                        self.steering.trigger_stop(str(exc))
                        final_summary = str(exc)
                        should_exit = True
                        break
                    except Exception as exc:
                        action_res = None
                        err_msg = f"Execution error: {exc}"
                        self.console.print(f"[red]{err_msg}[/]")
                        context.record_tool_result(turn, tc.id, tc.name, err_msg)
                        audit.log("action_error", step=step, tool=tc.name, error=str(exc))
                        loop_warn = self.loop_guard.record_action(tc.name, tc.arguments, ok=False)
                        if loop_warn:
                            self.steering.pause(loop_warn)
                        continue

                    style = "yellow" if action_res.dry_run else ("green" if action_res.ok else "red")
                    self.console.print(f"[{style}]Action {tc.name}:[/] {action_res.output}")
                    if self.hud is not None:
                        self.hud.update_state(status="running", summary=f"{tc.name}: {action_res.output[:80]}")
                        self.hud.log(f"{tc.name} -> {action_res.output[:140]}", level="action" if action_res.ok else "error")
                    context.record_tool_result(turn, tc.id, tc.name, action_res.output)
                    audit.log(
                        "action_result",
                        step=step,
                        tool=tc.name,
                        args=tc.arguments,
                        ok=action_res.ok,
                        dry_run=action_res.dry_run,
                        output=action_res.output[:500],
                    )
                    last_action_executed = True

                    if action_res.is_terminal:
                        if tc.name == "done":
                            final_summary = action_res.output
                            should_exit = True
                            break
                        if tc.name == "ask_user":
                            self.steering.pause(f"Agent asks: {action_res.output}")
                            break

                    loop_warn = self.loop_guard.record_action(tc.name, tc.arguments, ok=action_res.ok)
                    if loop_warn:
                        audit.log("loop_guard", reason=loop_warn)
                        self.steering.pause(loop_warn)
                        break

                if should_exit:
                    break

                # Brief settle delay after executing a GUI/CLI action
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
            await self.llm.aclose()
            audit.log("session_end", summary=final_summary)

        self.console.print(Panel.fit(f"[bold green]Session Finished[/]\n{final_summary}\nAudit: {run_dir / 'audit.jsonl'}"))
        return final_summary
