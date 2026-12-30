"""Hybrid GUI + CLI action runtime with dry-run support and tool schemas."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from skydive.config import RuntimeConfig
from skydive.mac_bridge import MacBridge
from skydive.perception import ScreenState


@dataclass(slots=True)
class ActionResult:
    ok: bool
    output: str
    dry_run: bool = False
    is_terminal: bool = False  # True for `done` / `ask_user`


# OpenAI-compatible tool definitions exposed to Qwen3.5-397B-A17B
SKYDIVE_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "click",
            "description": (
                "Click a UI element. Prefer `element_id` from the Set-of-Mark list for exact accuracy. "
                "Fall back to normalized coordinates `x` and `y` (0..1000) only if no SoM tag covers the target."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "integer", "description": "Set-of-Mark element ID (e.g. 12)"},
                    "label": {"type": "string", "description": "Expected element label/title from the SoM list (used to verify and prevent ID slips in fast mode)"},
                    "x": {"type": "number", "description": "Normalized X coordinate 0..1000 (fallback)"},
                    "y": {"type": "number", "description": "Normalized Y coordinate 0..1000 (fallback)"},
                    "button": {"type": "string", "enum": ["left", "right"], "default": "left"},
                    "clicks": {"type": "integer", "enum": [1, 2], "default": 1},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_text",
            "description": "Type text at the current cursor focus. Optionally click an `element_id` first.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Text to type"},
                    "element_id": {"type": "integer", "description": "Optional SoM element ID to click before typing"},
                    "press_enter": {"type": "boolean", "default": False, "description": "Press Return after typing"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "hotkey",
            "description": "Send a keyboard shortcut (e.g. 'cmd+c', 'cmd+l', 'cmd+shift+p', 'return', 'escape', 'tab').",
            "parameters": {
                "type": "object",
                "properties": {
                    "combo": {"type": "string", "description": "Key combination separated by '+'"},
                },
                "required": ["combo"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scroll",
            "description": "Scroll vertically or horizontally at a normalized coordinate (default screen center 500,500).",
            "parameters": {
                "type": "object",
                "properties": {
                    "dy": {"type": "integer", "description": "Vertical scroll lines (positive=up, negative=down)"},
                    "dx": {"type": "integer", "default": 0, "description": "Horizontal scroll lines"},
                    "x": {"type": "number", "default": 500, "description": "Normalized X 0..1000"},
                    "y": {"type": "number", "default": 500, "description": "Normalized Y 0..1000"},
                },
                "required": ["dy"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "drag",
            "description": "Drag mouse from (x1, y1) to (x2, y2) in normalized 0..1000 coordinates.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x1": {"type": "number"},
                    "y1": {"type": "number"},
                    "x2": {"type": "number"},
                    "y2": {"type": "number"},
                },
                "required": ["x1", "y1", "x2", "y2"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "focus_app",
            "description": "Bring a macOS application to the foreground or launch it (e.g. 'Safari', 'Google Chrome', 'Finder', 'Notes').",
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {"type": "string"},
                },
                "required": ["app_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": (
                "Run a local zsh command when CLI is faster and cleaner than GUI clicking "
                "(e.g. opening URLs, inspecting files, reading/writing text, running scripts)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait",
            "description": "Wait briefly for a page load, animation, or background operation to settle.",
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "number", "default": 1.0, "description": "Seconds to wait (0.2..10.0)"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": "Pause and ask the user for clarification, login, or manual input.",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "done",
            "description": "Declare the task completed and summarize the final result for the user.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                },
                "required": ["summary"],
            },
        },
    },
]


class ActionExecutor:
    """Executes GUI and CLI actions through MacBridge or asyncio subprocess."""

    def __init__(self, bridge: MacBridge, runtime_cfg: RuntimeConfig) -> None:
        self.bridge = bridge
        self.runtime_cfg = runtime_cfg

    def _resolve_target_point(self, args: dict[str, Any], screen: ScreenState) -> tuple[int, int, str]:
        expected_label = str(args.get("label") or "").strip()
        if args.get("element_id") is not None:
            eid = int(args["element_id"])
            elem = screen.get_element(eid)
            # If the model supplied `label` and it doesn't match the ID's label (common in --fast batching),
            # auto-correct to the exact unique AX element matching `expected_label`.
            if expected_label:
                elem_text = (elem.label or elem.title or elem.value).strip() if elem else ""
                if elem is None or elem_text.lower() != expected_label.lower():
                    exact_matches = [
                        e for e in screen.elements
                        if (e.label or e.title or e.value).strip().lower() == expected_label.lower()
                    ]
                    if len(exact_matches) == 1:
                        elem = exact_matches[0]
                        eid = elem.id
            if elem is None:
                raise ValueError(f"Element ID [{eid}] not found in current frame")
            cx, cy = elem.center
            return cx, cy, f"element [{eid}] '{elem.label or elem.role}' at ({cx},{cy})"
        if expected_label:
            exact_matches = [
                e for e in screen.elements
                if (e.label or e.title or e.value).strip().lower() == expected_label.lower()
            ]
            if len(exact_matches) == 1:
                elem = exact_matches[0]
                cx, cy = elem.center
                return cx, cy, f"element [{elem.id}] '{elem.label or elem.role}' at ({cx},{cy})"
        if args.get("x") is not None and args.get("y") is not None:
            lx, ly = screen.normalized_to_logical(float(args["x"]), float(args["y"]))
            return lx, ly, f"coords ({lx},{ly}) from norm({args['x']},{args['y']})"
        raise ValueError("Must specify either `element_id` (or `label`) or both `x` and `y`")

    async def execute(
        self,
        tool_name: str,
        args: dict[str, Any],
        screen: ScreenState,
        dry_run: bool = False,
    ) -> ActionResult:
        if tool_name == "done":
            return ActionResult(ok=True, output=str(args.get("summary", "Task completed.")), is_terminal=True)

        if tool_name == "ask_user":
            return ActionResult(ok=True, output=str(args.get("question", "Need user input.")), is_terminal=True)

        if tool_name == "wait":
            secs = max(0.1, min(10.0, float(args.get("seconds", 1.0))))
            if not dry_run:
                await asyncio.sleep(secs)
            return ActionResult(ok=True, output=f"Waited {secs:.1f}s", dry_run=dry_run)

        if dry_run:
            return ActionResult(ok=True, output=f"[DRY-RUN] Would execute {tool_name}({args})", dry_run=True)

        if tool_name == "click":
            x, y, desc = self._resolve_target_point(args, screen)
            button = str(args.get("button", "left"))
            clicks = int(args.get("clicks", 1))
            await self.bridge.click(x, y, button=button, clicks=clicks)
            return ActionResult(ok=True, output=f"Clicked {desc} (button={button}, clicks={clicks})")

        if tool_name == "type_text":
            text = str(args.get("text", ""))
            if args.get("element_id") is not None:
                x, y, desc = self._resolve_target_point(args, screen)
                await self.bridge.click(x, y)
                await asyncio.sleep(0.08)
            else:
                desc = "current focus"
            await self.bridge.type_text(text)
            if args.get("press_enter"):
                await asyncio.sleep(0.05)
                await self.bridge.hotkey("return")
            return ActionResult(ok=True, output=f"Typed {len(text)} chars into {desc}")

        if tool_name == "hotkey":
            combo = str(args["combo"])
            await self.bridge.hotkey(combo)
            return ActionResult(ok=True, output=f"Sent hotkey '{combo}'")

        if tool_name == "scroll":
            lx, ly = screen.normalized_to_logical(float(args.get("x", 500)), float(args.get("y", 500)))
            dx = int(args.get("dx", 0))
            dy = int(args.get("dy", 0))
            await self.bridge.scroll(lx, ly, dx=dx, dy=dy)
            return ActionResult(ok=True, output=f"Scrolled (dx={dx}, dy={dy}) at ({lx},{ly})")

        if tool_name == "drag":
            x1, y1 = screen.normalized_to_logical(float(args["x1"]), float(args["y1"]))
            x2, y2 = screen.normalized_to_logical(float(args["x2"]), float(args["y2"]))
            await self.bridge.drag(x1, y1, x2, y2)
            return ActionResult(ok=True, output=f"Dragged ({x1},{y1}) -> ({x2},{y2})")

        if tool_name == "focus_app":
            app_name = str(args["app_name"])
            res = await self.bridge.focus_app(app_name)
            return ActionResult(ok=True, output=f"Focused app '{res.get('app', app_name)}'")

        if tool_name == "run_shell":
            cmd = str(args["command"])
            proc = await asyncio.create_subprocess_shell(
                cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=self.runtime_cfg.shell_timeout_seconds,
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return ActionResult(ok=False, output=f"Shell command timed out after {self.runtime_cfg.shell_timeout_seconds}s")
            out_s = stdout.decode("utf-8", errors="replace").strip()
            err_s = stderr.decode("utf-8", errors="replace").strip()
            combined = "\n".join(p for p in [out_s, f"[stderr] {err_s}" if err_s else ""] if p)
            if len(combined) > 4000:
                combined = combined[:4000] + "\n...<truncated>"
            return ActionResult(ok=(proc.returncode == 0), output=combined or f"(exit code {proc.returncode})")

        return ActionResult(ok=False, output=f"Unknown tool: {tool_name}")
