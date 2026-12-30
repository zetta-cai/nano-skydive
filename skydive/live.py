"""Persistent interactive floating-HUD session (`skydive live`)."""

from __future__ import annotations

import asyncio
import signal
import sys
from typing import Any

from rich.console import Console
from rich.panel import Panel

from skydive.agent import SkydiveAgent
from skydive.config import SkydiveConfig
from skydive.context import ContextManager
from skydive.hud_bridge import HudBridge
from skydive.llm import VLLMClient
from skydive.mac_bridge import KillswitchWatcher, MacBridge


class LiveSession:
    """Keeps the Floating Capsule HUD open permanently for multi-turn tasks, /new, and /compact."""

    AUTO_COMPACT_TURNS = 16

    def __init__(self, config: SkydiveConfig, console: Console | None = None) -> None:
        self.config = config
        self.console = console or Console()
        self.bridge = MacBridge()
        self.context = ContextManager(vision_window_size=config.perception.vision_window_size)
        self.hud: HudBridge | None = None
        self.killswitch: KillswitchWatcher | None = None

        self._quit_event = asyncio.Event()
        self._task_queue: asyncio.Queue[str] = asyncio.Queue()
        self._active_agent: SkydiveAgent | None = None
        self._stdin_registered = False

    def _emit_idle_state(self, summary: str = "待命中 — 输入新任务回车立即执行") -> None:
        if self.hud is not None:
            self.hud.clear_confirm()
            self.hud.update_state(
                status="idle",
                step=0,
                max_steps=self.config.safety.max_steps,
                turns=len(self.context.turns),
                model=self.config.llm.model,
                mode=self.config.safety.mode,
                dry_run=self.config.safety.dry_run,
                summary=summary,
            )

    def _reset_session(self) -> None:
        if self._active_agent is not None:
            self._active_agent.steering.trigger_stop("Starting new session (/new)")
        self.context.reset()
        if self.hud is not None:
            self.hud.clear_logs()
            self.hud.log("已开启新会话（历史上下文已清空）", level="info")
        self._emit_idle_state("新会话已就绪 — 输入任务回车立即执行")
        self.console.print("[bold cyan][NEW SESSION] Cleared multi-turn context.[/]")

    async def _run_compact(self) -> None:
        if len(self.context.turns) <= 4:
            msg = f"当前仅 {len(self.context.turns)} 轮记忆，暂无需压缩"
            self.console.print(f"[dim]{msg}[/]")
            if self.hud:
                self.hud.log(msg, level="info")
            return
        if self.hud:
            self.hud.update_state(status="thinking", summary="正在压缩历史上下文…")
        client = VLLMClient(self.config.llm)
        try:
            before = len(self.context.turns)
            await self.context.compact(client, keep_recent=4)
            msg = f"上下文已压缩：{before} 轮 -> {len(self.context.turns)} 轮 + 摘要检查点"
            self.console.print(f"[green][COMPACT] {msg}[/]")
            if self.hud:
                self.hud.log(msg, level="action")
            self._emit_idle_state(msg)
        except Exception as exc:
            err = f"压缩失败: {exc}"
            self.console.print(f"[red]{err}[/]")
            if self.hud:
                self.hud.log(err, level="error")
            self._emit_idle_state("待命中")
        finally:
            await client.aclose()

    def _on_hud_command(self, msg: dict[str, Any]) -> None:
        cmd = str(msg.get("cmd", "")).lower()
        if cmd == "quit_app":
            self._request_quit("Clicked × in HUD")
            return
        if cmd == "new_session":
            self._reset_session()
            return
        if cmd == "compact":
            if self._active_agent is None:
                self._task_queue.put_nowait("__CMD_COMPACT__")
            elif self.hud:
                self.hud.log("请等当前任务结束或暂停后再压缩上下文", level="warn")
            return

        # If a task is currently running, route commands directly to its SteeringController
        if self._active_agent is not None:
            if cmd == "steer":
                text = str(msg.get("text", "")).strip()
                if text.lower() in ("/quit", "/exit"):
                    self._request_quit("User issued /quit")
                    return
            self._active_agent.steering.handle_hud_command(msg)
            return

        # Otherwise we are IDLE: interpret text as a new goal or slash command
        if cmd == "steer":
            text = str(msg.get("text", "")).strip()
            if text:
                self._handle_idle_input(text)
        elif cmd == "toggle_dryrun":
            self.config.safety.dry_run = not self.config.safety.dry_run
            self._emit_idle_state(f"Dry-Run -> {self.config.safety.dry_run}")
            if self.hud:
                self.hud.log(f"[CONFIG] safety.dry_run = {self.config.safety.dry_run}", level="info")
        elif cmd == "stop":
            self._emit_idle_state("当前无运行中任务（点右上角 × 或输入 /quit 退出悬浮窗）")

    def _handle_idle_input(self, line: str) -> None:
        cleaned = line.strip()
        if not cleaned:
            return
        if cleaned.startswith("/"):
            parts = cleaned.split()
            cmd = parts[0].lower()
            arg = parts[1].lower() if len(parts) > 1 else ""
            if cmd in ("/quit", "/exit"):
                self._request_quit("User issued /quit")
            elif cmd == "/new":
                self._reset_session()
            elif cmd == "/compact":
                self._task_queue.put_nowait("__CMD_COMPACT__")
            elif cmd == "/mode" and arg in ("strict", "confirm", "auto"):
                self.config.safety.mode = arg  # type: ignore[assignment]
                self._emit_idle_state(f"安全模式已切换为 {arg}")
                if self.hud:
                    self.hud.log(f"[CONFIG] safety.mode = {arg}", level="info")
            elif cmd == "/dryrun" and arg in ("on", "off"):
                self.config.safety.dry_run = arg == "on"
                self._emit_idle_state(f"Dry-Run -> {self.config.safety.dry_run}")
                if self.hud:
                    self.hud.log(f"[CONFIG] safety.dry_run = {self.config.safety.dry_run}", level="info")
            elif cmd == "/fast" and arg in ("on", "off"):
                self.config.llm.fast_mode = arg == "on"
                if self.hud:
                    self.hud.log(f"[CONFIG] llm.fast_mode = {self.config.llm.fast_mode}", level="info")
            elif cmd == "/status":
                msg = (
                    f"[IDLE] model={self.config.llm.model} mode={self.config.safety.mode} "
                    f"dry_run={self.config.safety.dry_run} fast={self.config.llm.fast_mode}"
                )
                self.console.print(f"[cyan]{msg}[/]")
                if self.hud:
                    self.hud.log(msg, level="info")
            else:
                help_msg = "待命指令: 直接输入任务回车执行 | /mode strict|confirm|auto | /dryrun on|off | /fast on|off | /status | /quit"
                self.console.print(f"[yellow]{help_msg}[/]")
                if self.hud:
                    self.hud.log(help_msg, level="info")
            return

        # Queue new task!
        self._task_queue.put_nowait(cleaned)

    def _on_killswitch(self, reason: str) -> None:
        if self._active_agent is not None:
            self._active_agent.steering.trigger_stop(f"EMERGENCY KILLSWITCH: {reason}")
        else:
            if self.hud:
                self.hud.log(f"[KILLSWITCH] {reason} (already idle)", level="warn")

    def _request_quit(self, reason: str) -> None:
        self._quit_event.set()
        if self._active_agent is not None:
            self._active_agent.steering.trigger_stop(f"Exiting live session: {reason}")

    def _start_stdin_reader(self) -> None:
        if self._stdin_registered:
            return
        try:
            fd = sys.stdin.fileno()
            loop = asyncio.get_running_loop()

            def _on_readable() -> None:
                line = sys.stdin.readline()
                if line == "":
                    self._stop_stdin_reader()
                    return
                if self._active_agent is not None:
                    stripped = line.strip().lower()
                    if stripped in ("/quit", "/exit"):
                        self._request_quit("User issued /quit")
                    else:
                        self._active_agent.steering.handle_user_line(line)
                else:
                    self._handle_idle_input(line)

            loop.add_reader(fd, _on_readable)
            self._stdin_registered = True
        except Exception:
            self._stdin_registered = False

    def _stop_stdin_reader(self) -> None:
        if not self._stdin_registered:
            return
        try:
            asyncio.get_running_loop().remove_reader(sys.stdin.fileno())
        except Exception:
            pass
        self._stdin_registered = False

    async def run(self) -> None:
        self.console.print(
            Panel.fit(
                f"[bold cyan]Local Codex Skydive — Persistent Live Mode[/]\n"
                f"Model: [green]{self.config.llm.model}[/]  |  "
                f"Safety: [yellow]{self.config.safety.mode}[/]  |  "
                f"Dry-Run: [yellow]{self.config.safety.dry_run}[/]\n"
                f"• 悬浮窗常驻顶部：待命时输入任务回车即跑，运行中输入即实时打断纠偏\n"
                f"• 红色 [red]急停[/] / [red]Cmd+Shift+Esc[/] / [red]左上角[/]：中止当前任务并回到待命\n"
                f"• 点悬浮窗右上角 [bold]×[/] 或输入 [bold]/quit[/]：彻底退出常驻",
                border_style="cyan",
            )
        )

        # Pre-flight permission check
        try:
            perms = await self.bridge.permissions()
            if not perms.get("accessibility", False) and not self.config.safety.dry_run:
                self.console.print(
                    "[bold red]WARNING: macOS Accessibility is NOT granted to this terminal app![/]"
                )
        except Exception:
            pass

        # Launch persistent Floating Capsule HUD
        self.hud = HudBridge(on_command=self._on_hud_command)
        await self.hud.start()
        self._emit_idle_state("已就绪 — 在下方输入任务，回车立即执行")
        self.hud.log("Skydive Live 常驻模式已启动（红键急停仅停当前任务，× 退出程序）", level="info")

        # Launch persistent global killswitch watcher
        if self.config.safety.enable_global_killswitch:
            self.killswitch = KillswitchWatcher(
                bridge=self.bridge,
                corner_px=self.config.safety.failsafe_corner_px,
                on_trigger=self._on_killswitch,
            )
            await self.killswitch.start()

        loop = asyncio.get_running_loop()
        try:
            loop.add_signal_handler(
                signal.SIGINT,
                lambda: (
                    self._active_agent.steering.trigger_stop("Ctrl+C stopped current task")
                    if self._active_agent is not None
                    else self._request_quit("Ctrl+C in idle")
                ),
            )
        except NotImplementedError:
            pass

        self._start_stdin_reader()

        try:
            while not self._quit_event.is_set():
                get_task = asyncio.create_task(self._task_queue.get())
                quit_wait = asyncio.create_task(self._quit_event.wait())
                done, pending = await asyncio.wait(
                    {get_task, quit_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                if self._quit_event.is_set():
                    break

                goal = get_task.result()
                if goal == "__CMD_COMPACT__":
                    await self._run_compact()
                    continue

                # Auto-compact if multi-turn history grew beyond threshold
                if len(self.context.turns) >= self.AUTO_COMPACT_TURNS:
                    await self._run_compact()

                self.console.print(f"\n[bold green]>>> New Task:[/] {goal}")
                agent = SkydiveAgent(
                    self.config,
                    console=self.console,
                    use_hud=False,  # Reuse our persistent HUD!
                    external_hud=self.hud,
                    manage_io=False,
                )
                self._active_agent = agent
                try:
                    summary = await agent.run(goal, shared_context=self.context)
                finally:
                    self._active_agent = None

                if not self._quit_event.is_set():
                    short = summary.replace("\n", " ")[:90]
                    self._emit_idle_state(f"已完成：{short}")
                    if self.hud:
                        self.hud.log(f"任务结束 -> 回到待命状态 ({short})", level="info")
        finally:
            self._stop_stdin_reader()
            if self.killswitch is not None:
                await self.killswitch.stop()
            if self.hud is not None:
                await self.hud.stop()
            self.console.print("[dim]Skydive Live session exited.[/]")
