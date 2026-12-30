"""Unit tests for the PydanticAI V2 Harness, vision history pruning, and MCP config."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path

from pydantic_ai import BinaryContent
from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.models.test import TestModel
from rich.console import Console

from skydive.actions import ActionExecutor
from skydive.config import MCPServerConfig, SkydiveConfig
from skydive.harness import (
    HarnessSession,
    SkydiveDeps,
    build_skydive_agent,
    prune_vision_history,
)
from skydive.mac_bridge import MacBridge
from skydive.perception import ScreenState, UIElement
from skydive.safety import AuditLogger, LoopGuard, SafetyGate
from skydive.steering import SteeringController


def _make_screen() -> ScreenState:
    return ScreenState(
        frame_index=1,
        timestamp=0.0,
        screen_width=1440,
        screen_height=900,
        scale=2.0,
        frontmost_app="Safari",
        bundle_id="com.apple.Safari",
        window_title="Test",
        elements=[
            UIElement(
                id=1,
                role="AXSecureTextField",
                label="Password",
                title="",
                value="<REDACTED>",
                x=100,
                y=100,
                width=200,
                height=30,
                focused=True,
                is_password=True,
            )
        ],
        raw_image_path=Path("/tmp/raw.jpg"),
        som_image_path=Path("/tmp/som.jpg"),
        som_jpeg_b64="",
        diff_score=1.0,
    )


class TestPydanticAIHarness(unittest.TestCase):
    def test_prune_vision_history_keeps_only_recent_images(self) -> None:
        msgs = [
            ModelRequest(parts=[UserPromptPart(content=[f"Frame {i}", BinaryContent(data=b"img", media_type="image/jpeg")])])
            for i in range(5)
        ]
        pruned = prune_vision_history(msgs, keep_last_images=2)
        self.assertEqual(len(pruned), 5)

        # First 3 should have BinaryContent replaced with string placeholder
        for idx in range(3):
            content = pruned[idx].parts[0].content
            self.assertFalse(any(isinstance(x, BinaryContent) for x in content))

        # Last 2 should retain BinaryContent
        for idx in (3, 4):
            content = pruned[idx].parts[0].content
            self.assertTrue(any(isinstance(x, BinaryContent) for x in content))

    def test_harness_step_executes_dry_run_and_records_tool_return(self) -> None:
        async def _scenario() -> None:
            cfg = SkydiveConfig()
            cfg.safety.dry_run = True
            agent = build_skydive_agent(cfg)
            session = HarnessSession(cfg)
            session.start_new_goal("Wait briefly")

            deps = SkydiveDeps(
                config=cfg,
                screen=_make_screen(),
                safety_gate=SafetyGate(cfg.safety),
                loop_guard=LoopGuard(),
                executor=ActionExecutor(MacBridge(), cfg.runtime),
                steering=SteeringController(cfg),
                audit=AuditLogger(Path("/tmp/skydive_test_audit.jsonl")),
                console=Console(quiet=True),
                step=1,
            )

            with agent.override(model=TestModel(call_tools=["wait"])):
                outcome = await session.step(agent, deps=deps)

            self.assertEqual(outcome.tool_count, 1)
            self.assertTrue(outcome.action_executed)
            self.assertEqual(session.total_turns, 1)
            # Complete sequence: UserPrompt -> ToolCall -> ToolReturn
            self.assertEqual(len(session.history), 3)

        asyncio.run(_scenario())

    def test_harness_step_captures_plain_text_end_node(self) -> None:
        async def _scenario() -> None:
            cfg = SkydiveConfig()
            agent = build_skydive_agent(cfg)
            session = HarnessSession(cfg)
            session.start_new_goal("What is on screen?")

            deps = SkydiveDeps(
                config=cfg,
                screen=_make_screen(),
                safety_gate=SafetyGate(cfg.safety),
                loop_guard=LoopGuard(),
                executor=ActionExecutor(MacBridge(), cfg.runtime),
                steering=SteeringController(cfg),
                audit=AuditLogger(Path("/tmp/skydive_test_audit2.jsonl")),
                console=Console(quiet=True),
                step=1,
            )

            with agent.override(model=TestModel(call_tools=[], custom_output_text="Safari is open.")):
                outcome = await session.step(agent, deps=deps)

            self.assertEqual(outcome.tool_count, 0)
            self.assertEqual(outcome.text_output, "Safari is open.")

        asyncio.run(_scenario())

    def test_mcp_server_config_model(self) -> None:
        cfg = SkydiveConfig(
            mcp_servers=[
                MCPServerConfig(
                    name="chrome-devtools",
                    transport="stdio",
                    command="npx",
                    args=["-y", "chrome-devtools-mcp@latest"],
                    enabled=True,
                )
            ]
        )
        self.assertEqual(len(cfg.mcp_servers), 1)
        self.assertEqual(cfg.mcp_servers[0].name, "chrome-devtools")


if __name__ == "__main__":
    unittest.main()
