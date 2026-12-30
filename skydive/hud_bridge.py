"""Async NDJSON IPC bridge between Python SkydiveAgent and the native SwiftUI Floating HUD."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any, Callable


class HudBridge:
    """Spawns `bin/skydive-hud` and streams bidirectional NDJSON state & steering commands."""

    def __init__(
        self,
        binary_path: str | Path | None = None,
        on_command: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        if binary_path is not None:
            self.binary_path = Path(binary_path)
        else:
            repo_root = Path(__file__).resolve().parent.parent
            self.binary_path = repo_root / "bin" / "skydive-hud"
        self.on_command = on_command
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self.ready = asyncio.Event()

    def ensure_binary(self) -> Path:
        if not self.binary_path.exists():
            native_dir = self.binary_path.parent.parent / "native"
            if (native_dir / "Makefile").exists():
                subprocess.run(["make", "-C", str(native_dir)], check=True)
        if not self.binary_path.exists():
            raise FileNotFoundError(f"HUD binary not found at {self.binary_path}")
        return self.binary_path

    async def start(self) -> None:
        binary = self.ensure_binary()
        self._proc = await asyncio.create_subprocess_exec(
            str(binary),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._reader_task = asyncio.create_task(self._read_loop(), name="hud-ipc-reader")
        try:
            await asyncio.wait_for(self.ready.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            pass

    async def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            line = await self._proc.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue
            if msg.get("cmd") == "ready":
                self.ready.set()
                continue
            if self.on_command is not None:
                self.on_command(msg)

    def send(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None or self._proc.returncode is not None:
            return
        try:
            data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            self._proc.stdin.write(data)
        except Exception:
            pass

    def update_state(
        self,
        *,
        status: str | None = None,
        step: int | None = None,
        max_steps: int | None = None,
        turns: int | None = None,
        model: str | None = None,
        app: str | None = None,
        mode: str | None = None,
        dry_run: bool | None = None,
        summary: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {"type": "state"}
        if status is not None:
            payload["status"] = status
        if step is not None:
            payload["step"] = step
        if max_steps is not None:
            payload["max_steps"] = max_steps
        if turns is not None:
            payload["turns"] = turns
        if model is not None:
            payload["model"] = model
        if app is not None:
            payload["app"] = app
        if mode is not None:
            payload["mode"] = mode
        if dry_run is not None:
            payload["dry_run"] = dry_run
        if summary is not None:
            payload["summary"] = summary
        self.send(payload)

    def clear_logs(self) -> None:
        self.send({"type": "clear_logs"})

    def set_click_through(self, enabled: bool) -> None:
        """Temporarily make the floating HUD ignore mouse events & resign keyboard focus during GUI actions."""
        self.send({"type": "click_through", "enabled": enabled})

    def log(self, text: str, level: str = "info") -> None:
        self.send({"type": "log", "level": level, "text": text})

    def show_confirm(self, prompt: str, risk: str = "high") -> None:
        self.send({"type": "confirm", "prompt": prompt, "risk": risk})

    def clear_confirm(self) -> None:
        self.send({"type": "confirm_clear"})

    async def stop(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            self.send({"type": "quit"})
            if self._proc.stdin is not None:
                try:
                    self._proc.stdin.close()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                self._proc.terminate()
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    self._proc.kill()
                    await self._proc.wait()
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
