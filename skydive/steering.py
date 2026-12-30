"""Async Mid-flight Steering controller and instant cancellation coordinator."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from typing import Callable

from skydive.config import SkydiveConfig


@dataclass(slots=True)
class ConfirmOutcome:
    approved: bool
    steering_note: str | None = None
    aborted: bool = False


class SteeringController:
    """Dual-channel async controller supporting mid-flight steering, pause/resume, and killswitch."""

    def __init__(
        self,
        config: SkydiveConfig,
        on_notice: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self.on_notice = on_notice or (lambda msg: None)

        self._running_gate = asyncio.Event()
        self._running_gate.set()  # set == running, cleared == paused
        self._stopped = asyncio.Event()
        self._steering_event = asyncio.Event()

        self._steering_queue: list[str] = []
        self._inflight_task: asyncio.Task[object] | None = None
        self._confirm_future: asyncio.Future[ConfirmOutcome] | None = None
        self._stdin_registered = False
        self.stop_reason: str | None = None

    @property
    def is_stopped(self) -> bool:
        return self._stopped.is_set()

    @property
    def is_paused(self) -> bool:
        return not self._running_gate.is_set()

    def set_inflight_task(self, task: asyncio.Task[object] | None) -> None:
        self._inflight_task = task

    def cancel_inflight(self) -> bool:
        if self._inflight_task is not None and not self._inflight_task.done():
            self._inflight_task.cancel()
            return True
        return False

    def pause(self, reason: str = "User requested pause") -> None:
        self._running_gate.clear()
        self.cancel_inflight()
        self.on_notice(f"[PAUSED] {reason}. Type /resume, a new steering instruction, or /stop.")

    def resume(self) -> None:
        if not self._stopped.is_set():
            self._running_gate.set()
            self.on_notice("[RESUMED] Agent loop resumed.")

    def trigger_stop(self, reason: str = "User requested stop") -> None:
        self.stop_reason = reason
        self._stopped.set()
        self._running_gate.set()  # unblock any pause waiter
        self._steering_event.set()
        self.cancel_inflight()
        if self._confirm_future is not None and not self._confirm_future.done():
            self._confirm_future.set_result(ConfirmOutcome(approved=False, aborted=True))
        self.on_notice(f"[STOPPED] {reason}")

    def push_steering(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        self._steering_queue.append(cleaned)
        self._steering_event.set()
        cancelled = self.cancel_inflight()
        if self.is_paused and not self.is_stopped:
            self._running_gate.set()
        suffix = " (aborted in-flight stream)" if cancelled else ""
        self.on_notice(f"[STEERING QUEUED]{suffix}: {cleaned}")

    def drain_steering(self) -> list[str]:
        items = list(self._steering_queue)
        self._steering_queue.clear()
        self._steering_event.clear()
        return items

    def has_pending_steering(self) -> bool:
        return bool(self._steering_queue)

    async def wait_if_paused(self) -> bool:
        """Waits while paused. Returns False if stopped."""
        if self.is_stopped:
            return False
        if self.is_paused:
            await self._running_gate.wait()
        return not self.is_stopped

    async def request_confirmation(self, prompt_text: str) -> ConfirmOutcome:
        """Ask the user for confirmation via the async stdin channel."""
        if self.is_stopped:
            return ConfirmOutcome(approved=False, aborted=True)
        loop = asyncio.get_running_loop()
        self._confirm_future = loop.create_future()
        self.on_notice(
            f"[CONFIRM REQUIRED] {prompt_text}\n"
            "  Type 'y' to allow, 'n' to deny, '/stop' to abort, or type a steering instruction:"
        )
        try:
            return await self._confirm_future
        finally:
            self._confirm_future = None

    def handle_hud_command(self, msg: dict[str, object]) -> None:
        """Route structured commands coming from the native SwiftUI Floating HUD."""
        cmd = str(msg.get("cmd", "")).lower()
        if cmd == "stop":
            self.trigger_stop("Emergency STOP button clicked in HUD")
        elif cmd == "pause":
            self.pause("Paused from HUD")
        elif cmd == "resume":
            self.resume()
        elif cmd == "steer":
            text = str(msg.get("text", "")).strip()
            if text:
                self.handle_user_line(text)
        elif cmd == "toggle_dryrun":
            self.config.safety.dry_run = not self.config.safety.dry_run
            self.on_notice(f"[CONFIG] safety.dry_run = {self.config.safety.dry_run}")
        elif cmd == "confirm_response":
            if self._confirm_future is not None and not self._confirm_future.done():
                approved = bool(msg.get("approved", False))
                steering_raw = msg.get("steering")
                steering_note = str(steering_raw).strip() if steering_raw else None
                self._confirm_future.set_result(
                    ConfirmOutcome(approved=approved, steering_note=steering_note)
                )

    def handle_user_line(self, raw_line: str) -> None:
        """Process a line typed by the user at any moment during execution."""
        line = raw_line.strip()

        # If a confirmation prompt is active, resolve it first
        if self._confirm_future is not None and not self._confirm_future.done():
            lower = line.lower()
            if lower in ("y", "yes"):
                self._confirm_future.set_result(ConfirmOutcome(approved=True))
                return
            if lower in ("", "n", "no"):
                self._confirm_future.set_result(ConfirmOutcome(approved=False))
                return
            if lower in ("/stop", "/quit", "/exit"):
                self.trigger_stop("User aborted at confirmation prompt")
                return
            # Any other non-empty text rejects the risky action and steers the agent
            self._confirm_future.set_result(ConfirmOutcome(approved=False, steering_note=line))
            return

        if not line:
            return

        if line.startswith("/"):
            self._handle_command(line)
        else:
            self.push_steering(line)

    def _handle_command(self, cmd_line: str) -> None:
        parts = cmd_line.split()
        cmd = parts[0].lower()
        arg = parts[1].lower() if len(parts) > 1 else ""

        if cmd in ("/stop", "/quit", "/exit"):
            self.trigger_stop("User issued /stop")
        elif cmd == "/pause":
            self.pause("User issued /pause")
        elif cmd == "/resume":
            self.resume()
        elif cmd == "/mode" and arg in ("strict", "confirm", "auto"):
            self.config.safety.mode = arg  # type: ignore[assignment]
            self.on_notice(f"[CONFIG] safety.mode = {arg}")
        elif cmd == "/dryrun" and arg in ("on", "off"):
            self.config.safety.dry_run = arg == "on"
            self.on_notice(f"[CONFIG] safety.dry_run = {self.config.safety.dry_run}")
        elif cmd == "/fast" and arg in ("on", "off"):
            self.config.llm.fast_mode = arg == "on"
            self.on_notice(f"[CONFIG] llm.fast_mode = {self.config.llm.fast_mode}")
        elif cmd == "/status":
            state = "STOPPED" if self.is_stopped else ("PAUSED" if self.is_paused else "RUNNING")
            self.on_notice(
                f"[STATUS] state={state} mode={self.config.safety.mode} "
                f"dry_run={self.config.safety.dry_run} fast_mode={self.config.llm.fast_mode} "
                f"model={self.config.llm.model}"
            )
        else:
            self.on_notice(
                "[HELP] Commands: /pause | /resume | /stop | /mode strict|confirm|auto | "
                "/dryrun on|off | /fast on|off | /status | or type any text to steer mid-flight."
            )

    def start_stdin_reader(self) -> None:
        if self._stdin_registered:
            return
        try:
            fd = sys.stdin.fileno()
            loop = asyncio.get_running_loop()

            def _on_readable() -> None:
                line = sys.stdin.readline()
                if line == "":
                    # EOF
                    self.stop_stdin_reader()
                    return
                self.handle_user_line(line)

            loop.add_reader(fd, _on_readable)
            self._stdin_registered = True
        except Exception:
            # Non-selectable stdin (e.g. unit tests)
            self._stdin_registered = False

    def stop_stdin_reader(self) -> None:
        if not self._stdin_registered:
            return
        try:
            fd = sys.stdin.fileno()
            asyncio.get_running_loop().remove_reader(fd)
        except Exception:
            pass
        self._stdin_registered = False
