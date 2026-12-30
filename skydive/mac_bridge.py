"""Async bridge to the native macOS `skydive-mac` Swift helper."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any, Callable


class MacBridgeError(RuntimeError):
    """Raised when the native macOS helper fails."""


class FailsafeCornerError(MacBridgeError):
    """Raised when the cursor is detected in the top-left emergency failsafe corner."""


class MacBridge:
    """Async wrapper around the compiled `bin/skydive-mac` binary."""

    def __init__(self, binary_path: str | Path | None = None) -> None:
        if binary_path is not None:
            self.binary_path = Path(binary_path)
        else:
            repo_root = Path(__file__).resolve().parent.parent
            self.binary_path = repo_root / "bin" / "skydive-mac"

    def ensure_binary(self) -> Path:
        if not self.binary_path.exists():
            native_dir = self.binary_path.parent.parent / "native"
            if (native_dir / "Makefile").exists():
                subprocess.run(["make", "-C", str(native_dir)], check=True)
        if not self.binary_path.exists():
            raise MacBridgeError(f"Native helper not found at {self.binary_path}")
        return self.binary_path

    async def _run(self, *args: str, timeout: float = 15.0) -> dict[str, Any]:
        binary = self.ensure_binary()
        proc = await asyncio.create_subprocess_exec(
            str(binary),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise MacBridgeError(f"skydive-mac {' '.join(args)} timed out after {timeout}s")

        raw = stdout.decode("utf-8", errors="replace").strip()
        if not raw:
            err = stderr.decode("utf-8", errors="replace").strip()
            raise MacBridgeError(f"skydive-mac returned empty output (rc={proc.returncode}): {err}")

        try:
            data = json.loads(raw.splitlines()[-1])
        except json.JSONDecodeError as exc:
            raise MacBridgeError(f"Invalid JSON from skydive-mac: {raw!r}") from exc

        if proc.returncode == 42 or "EMERGENCY_FAILSAFE_CORNER" in str(data.get("error", "")):
            raise FailsafeCornerError(str(data.get("error", "Failsafe corner triggered")))

        if not data.get("ok", False):
            raise MacBridgeError(str(data.get("error", f"skydive-mac failed with rc={proc.returncode}")))

        return data

    async def permissions(self) -> dict[str, Any]:
        return await self._run("permissions")

    async def capture(self, output_path: str | Path) -> dict[str, Any]:
        return await self._run("capture", str(output_path))

    async def ax_tree(self, max_nodes: int = 120, max_depth: int = 12) -> dict[str, Any]:
        return await self._run("ax-tree", "--max-nodes", str(max_nodes), "--max-depth", str(max_depth))

    async def cursor(self) -> dict[str, Any]:
        return await self._run("cursor")

    async def move(self, x: int, y: int) -> dict[str, Any]:
        return await self._run("move", str(x), str(y))

    async def click(self, x: int, y: int, button: str = "left", clicks: int = 1) -> dict[str, Any]:
        return await self._run("click", str(x), str(y), "--button", button, "--clicks", str(clicks))

    async def drag(self, x1: int, y1: int, x2: int, y2: int) -> dict[str, Any]:
        return await self._run("drag", str(x1), str(y1), str(x2), str(y2))

    async def scroll(self, x: int, y: int, dx: int, dy: int) -> dict[str, Any]:
        return await self._run("scroll", str(x), str(y), str(dx), str(dy))

    async def type_text(self, text: str) -> dict[str, Any]:
        return await self._run("type", text)

    async def hotkey(self, combo: str) -> dict[str, Any]:
        return await self._run("hotkey", combo)

    async def focus_app(self, app_name: str) -> dict[str, Any]:
        return await self._run("focus-app", app_name)


class KillswitchWatcher:
    """Background process watching global Cmd+Shift+Esc and top-left failsafe corner."""

    def __init__(
        self,
        bridge: MacBridge,
        corner_px: int = 5,
        on_trigger: Callable[[str], None] | None = None,
    ) -> None:
        self.bridge = bridge
        self.corner_px = corner_px
        self.on_trigger = on_trigger
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self.hotkey_active: bool = False

    async def start(self) -> None:
        binary = self.bridge.ensure_binary()
        self._proc = await asyncio.create_subprocess_exec(
            str(binary),
            "watch-killswitch",
            "--corner-px",
            str(self.corner_px),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._task = asyncio.create_task(self._read_loop(), name="killswitch-watcher")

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
            event = msg.get("event")
            if event == "ready":
                self.hotkey_active = bool(msg.get("hotkey_active", False))
            elif event == "killswitch":
                reason = str(msg.get("reason", "killswitch"))
                if self.on_trigger is not None:
                    self.on_trigger(reason)

    async def stop(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                self._proc.kill()
                await self._proc.wait()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
