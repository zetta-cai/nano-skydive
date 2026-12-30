"""Open-source PydanticAI V2 Harness for nano-skydive (typed tools, MCPToolset, sliding vision & token compaction)."""

from __future__ import annotations

import base64
import os
import time
from dataclasses import dataclass, field
from typing import Any, Literal

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
os.environ.setdefault("PYDANTIC_AI_NO_VERSION_CHECK", "1")

from pydantic_ai import Agent, BinaryContent, RunContext
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.openai import OpenAIProvider
from rich.console import Console

from skydive.actions import ActionExecutor
from skydive.config import MCPServerConfig, SkydiveConfig
from skydive.context import SYSTEM_PROMPT
from skydive.hud_bridge import HudBridge
from skydive.mac_bridge import FailsafeCornerError
from skydive.perception import ScreenState
from skydive.safety import AuditLogger, LoopGuard, SafetyGate
from skydive.steering import SteeringController


@dataclass
class SkydiveDeps:
    """Dependency container injected into every PydanticAI tool call via RunContext."""

    config: SkydiveConfig
    screen: ScreenState
    safety_gate: SafetyGate
    loop_guard: LoopGuard
    executor: ActionExecutor
    steering: SteeringController
    audit: AuditLogger
    console: Console
    hud: HudBridge | None = None
    step: int = 1
    action_executed: bool = False
    terminal_tool: str | None = None
    terminal_output: str | None = None
    aborted: bool = False
    executed_tools: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class StepOutcome:
    messages: list[ModelMessage]
    text_output: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    total_ms: float = 0.0
    tool_count: int = 0
    action_executed: bool = False
    terminal_tool: str | None = None
    terminal_output: str | None = None
    aborted: bool = False


def prune_vision_history(
    messages: list[ModelMessage],
    keep_last_images: int = 4,
) -> list[ModelMessage]:
    """Fold older BinaryContent screenshots into lightweight text to preserve 256K budget & vLLM prefix cache."""
    image_msg_indices: list[int] = []
    for idx, msg in enumerate(messages):
        if isinstance(msg, ModelRequest):
            has_img = any(
                isinstance(part, UserPromptPart)
                and isinstance(part.content, (list, tuple))
                and any(isinstance(item, BinaryContent) for item in part.content)
                for part in msg.parts
            )
            if has_img:
                image_msg_indices.append(idx)

    if len(image_msg_indices) <= keep_last_images:
        return list(messages)

    keep_set = set(image_msg_indices[-keep_last_images:])
    pruned: list[ModelMessage] = []

    for idx, msg in enumerate(messages):
        if idx in keep_set or not isinstance(msg, ModelRequest):
            pruned.append(msg)
            continue

        new_parts = []
        changed = False
        for part in msg.parts:
            if isinstance(part, UserPromptPart) and isinstance(part.content, (list, tuple)):
                new_items = []
                for item in part.content:
                    if isinstance(item, BinaryContent):
                        new_items.append("[Earlier screenshot folded to save visual tokens]")
                        changed = True
                    else:
                        new_items.append(item)
                if changed:
                    new_parts.append(UserPromptPart(content=new_items, timestamp=part.timestamp))
                else:
                    new_parts.append(part)
            else:
                new_parts.append(part)
        pruned.append(ModelRequest(parts=new_parts) if changed else msg)

    return pruned


def build_openai_model(config: SkydiveConfig) -> tuple[OpenAIChatModel, OpenAIChatModelSettings]:
    """Create a PydanticAI OpenAIChatModel pointed at the configured vLLM / OpenAI-compatible server."""
    provider = OpenAIProvider(
        base_url=config.llm.base_url.rstrip("/"),
        api_key=config.llm.api_key,
    )
    model = OpenAIChatModel(model_name=config.llm.model, provider=provider)
    extra_body: dict[str, Any] | None = None
    if config.llm.fast_mode:
        extra_body = {"chat_template_kwargs": {"enable_thinking": False}}

    settings_kwargs: dict[str, Any] = {
        "max_tokens": config.llm.max_tokens,
        "temperature": config.llm.temperature,
        "timeout": config.llm.timeout_seconds,
    }
    if extra_body:
        settings_kwargs["extra_body"] = extra_body

    return model, OpenAIChatModelSettings(**settings_kwargs)


def build_mcp_toolsets(mcp_configs: list[MCPServerConfig]) -> list[MCPToolset]:
    """Instantiate PydanticAI V2 MCPToolset clients from config.toml `[[mcp_servers]]`."""
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport, StreamableHttpTransport

    toolsets: list[MCPToolset] = []
    for cfg in mcp_configs:
        if not cfg.enabled:
            continue
        if cfg.transport == "stdio":
            if not cfg.command:
                continue
            transport = StdioTransport(
                command=cfg.command,
                args=list(cfg.args),
                env=dict(cfg.env) if cfg.env else None,
            )
        elif cfg.transport == "http":
            if not cfg.url:
                continue
            transport = StreamableHttpTransport(
                url=cfg.url,
                headers=dict(cfg.headers) if cfg.headers else None,
            )
        else:
            continue
        toolsets.append(MCPToolset(client=Client(transport), id=cfg.name))
    return toolsets


async def _guarded_execute(
    ctx: RunContext[SkydiveDeps],
    tool_name: str,
    args: dict[str, Any],
) -> str:
    """Unified 4-layer Safety Gate + HUD Confirmation + LoopGuard middleware for every tool."""
    deps = ctx.deps

    if deps.steering.is_stopped:
        deps.aborted = True
        return "Aborted: session stopped by user or killswitch."

    if deps.steering.has_pending_steering():
        return "Skipped because user sent new mid-flight steering."

    decision = deps.safety_gate.evaluate(tool_name, args, screen=deps.screen)
    deps.audit.log(
        "safety_decision",
        step=deps.step,
        tool=tool_name,
        args=args,
        allowed=decision.allowed,
        needs_confirmation=decision.needs_confirmation,
        risk=decision.risk,
        reason=decision.reason,
    )

    if not decision.allowed:
        msg = f"BLOCKED by safety gate ({decision.reason})"
        deps.console.print(f"[bold red]{msg}[/]")
        if deps.hud is not None:
            deps.hud.log(msg, level="error")
        return msg

    if decision.needs_confirmation and not deps.config.safety.dry_run:
        prompt_str = f"[{decision.risk.upper()}] {tool_name}({args}) — {decision.reason}"
        if deps.hud is not None:
            deps.hud.show_confirm(prompt_str, risk=decision.risk)
        outcome = await deps.steering.request_confirmation(prompt_str)
        if deps.hud is not None:
            deps.hud.clear_confirm()
        if outcome.aborted:
            deps.aborted = True
            return "User aborted at confirmation prompt."
        if not outcome.approved:
            if outcome.steering_note:
                deps.steering.push_steering(outcome.steering_note)
                return f"User denied action and steered: {outcome.steering_note}"
            return "User denied this action."

    is_gui_input = tool_name in ("click", "type_text", "hotkey", "scroll", "drag")
    if is_gui_input and deps.hud is not None and not deps.config.safety.dry_run:
        deps.hud.set_click_through(True)
    try:
        res = await deps.executor.execute(
            tool_name,
            args,
            screen=deps.screen,
            dry_run=deps.config.safety.dry_run,
        )
    except FailsafeCornerError as exc:
        deps.audit.log("killswitch", reason=str(exc))
        deps.steering.trigger_stop(str(exc))
        deps.aborted = True
        return f"EMERGENCY STOP: {exc}"
    except Exception as exc:
        err_msg = f"Execution error: {exc}"
        deps.console.print(f"[red]{err_msg}[/]")
        deps.audit.log("action_error", step=deps.step, tool=tool_name, error=str(exc))
        if deps.hud is not None:
            deps.hud.log(err_msg, level="error")
        loop_warn = deps.loop_guard.record_action(tool_name, args, ok=False)
        if loop_warn:
            deps.steering.pause(loop_warn)
        return err_msg
    finally:
        if is_gui_input and deps.hud is not None and not deps.config.safety.dry_run:
            deps.hud.set_click_through(False)

    style = "yellow" if res.dry_run else ("green" if res.ok else "red")
    deps.console.print(f"[{style}]Action {tool_name}:[/] {res.output}")
    if deps.hud is not None:
        deps.hud.update_state(status="running", summary=f"{tool_name}: {res.output[:80]}")
        deps.hud.log(f"{tool_name} -> {res.output[:140]}", level="action" if res.ok else "error")

    deps.audit.log(
        "action_result",
        step=deps.step,
        tool=tool_name,
        args=args,
        ok=res.ok,
        dry_run=res.dry_run,
        output=res.output[:500],
    )
    deps.action_executed = True
    deps.executed_tools.append({"name": tool_name, "args": args, "ok": res.ok, "output": res.output[:200]})

    if res.is_terminal:
        deps.terminal_tool = tool_name
        deps.terminal_output = res.output
        if tool_name == "ask_user":
            deps.steering.pause(f"Agent asks: {res.output}")
        return res.output

    loop_warn = deps.loop_guard.record_action(tool_name, args, ok=res.ok)
    if loop_warn:
        deps.audit.log("loop_guard", reason=loop_warn)
        deps.steering.pause(loop_warn)

    return res.output


def build_skydive_agent(
    config: SkydiveConfig,
    mcp_toolsets: list[MCPToolset] | None = None,
) -> Agent[SkydiveDeps, str]:
    """Construct the PydanticAI V2 Agent with typed macOS GUI/CLI tools and optional MCP toolsets."""
    from pathlib import Path

    model, settings = build_openai_model(config)
    runtime_env = (
        f"\nEnvironment:\n"
        f"- Working Directory (cwd): {Path.cwd()}\n"
        f"- Home Directory: {Path.home()}\n"
        f"- Platform: macOS (run_shell starts in cwd; do not guess non-existent paths)\n"
    )
    agent: Agent[SkydiveDeps, str] = Agent(
        model=model,
        deps_type=SkydiveDeps,
        instructions=SYSTEM_PROMPT + runtime_env,
        model_settings=settings,
        toolsets=mcp_toolsets or None,
        max_tool_concurrency=1,  # GUI actions MUST run strictly sequentially in exact order!
        retries=1,
    )

    @agent.tool
    async def click(
        ctx: RunContext[SkydiveDeps],
        element_id: int | None = None,
        label: str | None = None,
        x: float | None = None,
        y: float | None = None,
        button: Literal["left", "right"] = "left",
        clicks: Literal[1, 2] = 1,
    ) -> str:
        """Click a UI element. Prefer `element_id` + `label` from the Set-of-Mark list for exact accuracy. Fall back to normalized x, y (0..1000) only if no SoM tag covers the target."""
        args: dict[str, Any] = {"button": button, "clicks": clicks}
        if element_id is not None:
            args["element_id"] = element_id
        if label is not None:
            args["label"] = label
        if x is not None:
            args["x"] = x
        if y is not None:
            args["y"] = y
        return await _guarded_execute(ctx, "click", args)

    @agent.tool
    async def type_text(
        ctx: RunContext[SkydiveDeps],
        text: str,
        element_id: int | None = None,
        press_enter: bool = False,
    ) -> str:
        """Type text at the current cursor focus. Optionally click an `element_id` first."""
        args: dict[str, Any] = {"text": text, "press_enter": press_enter}
        if element_id is not None:
            args["element_id"] = element_id
        return await _guarded_execute(ctx, "type_text", args)

    @agent.tool
    async def hotkey(ctx: RunContext[SkydiveDeps], combo: str) -> str:
        """Send a keyboard shortcut (e.g. 'cmd+c', 'cmd+l', 'cmd+shift+p', 'return', 'escape', 'tab')."""
        return await _guarded_execute(ctx, "hotkey", {"combo": combo})

    @agent.tool
    async def scroll(
        ctx: RunContext[SkydiveDeps],
        dy: int,
        dx: int = 0,
        x: float = 500,
        y: float = 500,
    ) -> str:
        """Scroll vertically or horizontally at normalized coordinate (x, y) in 0..1000. Positive dy scrolls up, negative scrolls down."""
        return await _guarded_execute(ctx, "scroll", {"dy": dy, "dx": dx, "x": x, "y": y})

    @agent.tool
    async def drag(
        ctx: RunContext[SkydiveDeps],
        x1: float,
        y1: float,
        x2: float,
        y2: float,
    ) -> str:
        """Drag mouse from (x1, y1) to (x2, y2) in normalized 0..1000 coordinates."""
        return await _guarded_execute(ctx, "drag", {"x1": x1, "y1": y1, "x2": x2, "y2": y2})

    @agent.tool
    async def focus_app(ctx: RunContext[SkydiveDeps], app_name: str) -> str:
        """Bring a macOS application to the foreground or launch it (e.g. 'Safari', 'Google Chrome', 'Calculator', 'Notes')."""
        return await _guarded_execute(ctx, "focus_app", {"app_name": app_name})

    @agent.tool
    async def run_shell(ctx: RunContext[SkydiveDeps], command: str) -> str:
        """Run a local zsh command when CLI is faster and cleaner than GUI clicking."""
        return await _guarded_execute(ctx, "run_shell", {"command": command})

    @agent.tool
    async def wait(ctx: RunContext[SkydiveDeps], seconds: float = 1.0) -> str:
        """Wait briefly (0.2..10.0s) for a page load, animation, or background task to settle."""
        return await _guarded_execute(ctx, "wait", {"seconds": seconds})

    @agent.tool
    async def ask_user(ctx: RunContext[SkydiveDeps], question: str) -> str:
        """Pause and ask the user for clarification, login, or manual input."""
        return await _guarded_execute(ctx, "ask_user", {"question": question})

    @agent.tool
    async def done(ctx: RunContext[SkydiveDeps], summary: str) -> str:
        """Declare the task completed after visually verifying the latest screenshot matches the goal."""
        return await _guarded_execute(ctx, "done", {"summary": summary})

    return agent


class HarnessSession:
    """Manages multi-turn PydanticAI ModelMessage history, real token tracking, and /compact."""

    def __init__(self, config: SkydiveConfig) -> None:
        self.config = config
        self.history: list[ModelMessage] = []
        self.last_input_tokens: int = 0
        self.total_turns: int = 0
        self._pending_goal: str | None = None

    def start_new_goal(self, goal: str) -> None:
        self._pending_goal = goal

    def reset(self) -> None:
        self.history.clear()
        self.last_input_tokens = 0
        self.total_turns = 0
        self._pending_goal = None

    def should_auto_compact(self) -> bool:
        return (
            self.last_input_tokens >= self.config.llm.auto_compact_tokens
            or self.total_turns >= 16
        )

    def build_observation_prompt(
        self,
        screen: ScreenState,
        steering_notes: list[str] | None = None,
    ) -> list[str | BinaryContent]:
        parts: list[str] = []
        if self._pending_goal:
            parts.append(f"Goal: {self._pending_goal}")
            self._pending_goal = None
        if steering_notes:
            parts.append("\n".join(f"[USER STEERING]: {n}" for n in steering_notes))
        parts.append(f"Frame #{screen.frame_index}\n{screen.format_elements_prompt()}")
        jpeg_bytes = base64.b64decode(screen.som_jpeg_b64) if screen.som_jpeg_b64 else b""
        if jpeg_bytes:
            return ["\n\n".join(parts), BinaryContent(data=jpeg_bytes, media_type="image/jpeg")]
        return ["\n\n".join(parts)]

    async def step(
        self,
        agent: Agent[SkydiveDeps, str],
        deps: SkydiveDeps,
        steering_notes: list[str] | None = None,
    ) -> StepOutcome:
        """Execute ONE real-time visual step (1 ModelRequestNode + 1 CallToolsNode) via PydanticAI `agent.iter`."""
        user_prompt = self.build_observation_prompt(deps.screen, steering_notes=steering_notes)
        pruned_history = prune_vision_history(
            self.history,
            keep_last_images=max(0, self.config.perception.vision_window_size - 1),
        )

        start = time.perf_counter()
        text_output = ""
        updated_messages: list[ModelMessage] = list(pruned_history)
        input_tokens = 0
        output_tokens = 0

        async with agent.iter(
            user_prompt,
            message_history=pruned_history,
            deps=deps,
        ) as run:
            async for node in run:
                if Agent.is_call_tools_node(node):
                    # Execute all tool calls emitted in this turn (built-in + MCP), capture ToolReturnParts
                    # (or EndNode plain-text output if the model answered directly without tool calls),
                    # and return so our perception engine immediately captures the fresh post-action screen!
                    next_node = await run.next(node)
                    updated_messages = list(run.all_messages())
                    if Agent.is_model_request_node(next_node):
                        updated_messages.append(next_node.request)
                    elif Agent.is_end_node(next_node):
                        text_output = str(next_node.data.output or "")
                    break
                if Agent.is_end_node(node):
                    text_output = str(node.data.output or "")
                    updated_messages = list(run.all_messages())
                    break

            usage = run.usage
            input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
            output_tokens = int(getattr(usage, "output_tokens", 0) or 0)

        self.history = updated_messages
        self.last_input_tokens = input_tokens
        self.total_turns += 1
        total_ms = (time.perf_counter() - start) * 1000.0

        return StepOutcome(
            messages=updated_messages,
            text_output=text_output,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_ms=total_ms,
            tool_count=len(deps.executed_tools),
            action_executed=deps.action_executed,
            terminal_tool=deps.terminal_tool,
            terminal_output=deps.terminal_output,
            aborted=deps.aborted,
        )

    async def compact(self, keep_recent_messages: int = 8) -> str:
        """Compress older PydanticAI ModelMessages into a concise checkpoint summary."""
        if len(self.history) <= keep_recent_messages:
            return "Nothing to compact (history within recent window)."

        older = self.history[:-keep_recent_messages]
        lines: list[str] = []
        for msg in older:
            if isinstance(msg, ModelRequest):
                for part in msg.parts:
                    if isinstance(part, UserPromptPart):
                        if isinstance(part.content, str):
                            lines.append(f"USER: {part.content[:200]}")
                        else:
                            texts = [str(x)[:200] for x in part.content if isinstance(x, str)]
                            if texts:
                                lines.append("USER: " + " ".join(texts))
                    elif isinstance(part, ToolReturnPart):
                        lines.append(f"TOOL({part.tool_name}): {str(part.content)[:150]}")
            elif isinstance(msg, ModelResponse):
                for part in msg.parts:
                    if isinstance(part, TextPart) and part.content:
                        lines.append(f"ASSISTANT: {part.content[:200]}")
                    elif isinstance(part, ToolCallPart):
                        lines.append(f"CALL({part.tool_name}): {str(part.args)[:120]}")

        transcript = "\n".join(lines)[-12000:]
        model, _ = build_openai_model(self.config)
        summary_agent = Agent(
            model=model,
            instructions=(
                "Summarize this macOS Computer-Use session into a concise, factual state checkpoint "
                "(completed goals, key numbers/facts found, open apps/windows, user preferences). Max 250 words."
            ),
            model_settings=OpenAIChatModelSettings(
                max_tokens=1024,
                temperature=0.1,
                extra_body={"chat_template_kwargs": {"enable_thinking": False}},
            ),
        )
        res = await summary_agent.run(transcript)
        summary = str(res.output or "").strip() or transcript[:1000]

        checkpoint = ModelRequest(
            parts=[UserPromptPart(content=f"[Compacted Session History]\n{summary}")]
        )
        self.history = [checkpoint, *self.history[-keep_recent_messages:]]
        self.total_turns = min(self.total_turns, keep_recent_messages // 2)
        self.last_input_tokens = 0
        return summary
