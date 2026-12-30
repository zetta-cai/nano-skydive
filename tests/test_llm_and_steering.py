"""Unit tests for SSE parsing and async Mid-flight Steering preemption."""

from __future__ import annotations

import asyncio
import unittest

from skydive.config import SkydiveConfig
from skydive.llm import assemble_tool_calls, parse_sse_data_line
from skydive.steering import SteeringController


class TestLLMAndSteering(unittest.TestCase):
    def test_parse_sse_and_assemble_tool_calls(self) -> None:
        self.assertIsNone(parse_sse_data_line(""))
        self.assertIsNone(parse_sse_data_line("data: [DONE]"))
        parsed = parse_sse_data_line('data: {"choices": [{"delta": {"content": "hi"}}]}')
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["choices"][0]["delta"]["content"], "hi")

        calls = assemble_tool_calls(
            {
                0: {"id": "call_1", "name": "click", "arguments": '{"element_id": 5}'},
            }
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].name, "click")
        self.assertEqual(calls[0].arguments, {"element_id": 5})

    def test_midflight_steering_aborts_inflight_task(self) -> None:
        async def _scenario() -> None:
            cfg = SkydiveConfig()
            ctrl = SteeringController(cfg)

            async def fake_llm_stream() -> None:
                await asyncio.sleep(10.0)

            task = asyncio.create_task(fake_llm_stream())
            ctrl.set_inflight_task(task)
            await asyncio.sleep(0.01)

            # User steers mid-flight -> must cancel in-flight task immediately
            ctrl.handle_user_line("别点那个，改为打开 Safari")

            with self.assertRaises(asyncio.CancelledError):
                await task

            notes = ctrl.drain_steering()
            self.assertEqual(notes, ["别点那个，改为打开 Safari"])

        asyncio.run(_scenario())

    def test_confirmation_prompt_variants(self) -> None:
        async def _scenario() -> None:
            cfg = SkydiveConfig()
            ctrl = SteeringController(cfg)

            # Approve
            t1 = asyncio.create_task(ctrl.request_confirmation("Run rm foo?"))
            await asyncio.sleep(0.01)
            ctrl.handle_user_line("y")
            res1 = await t1
            self.assertTrue(res1.approved)

            # Deny with steering
            t2 = asyncio.create_task(ctrl.request_confirmation("Click Delete?"))
            await asyncio.sleep(0.01)
            ctrl.handle_user_line("不要删除，改为归档")
            res2 = await t2
            self.assertFalse(res2.approved)
            self.assertEqual(res2.steering_note, "不要删除，改为归档")

            # Live mode switch & dryrun command
            ctrl.handle_user_line("/mode strict")
            self.assertEqual(cfg.safety.mode, "strict")
            ctrl.handle_user_line("/dryrun on")
            self.assertTrue(cfg.safety.dry_run)

            # Emergency stop
            ctrl.trigger_stop("killswitch")
            self.assertTrue(ctrl.is_stopped)

        asyncio.run(_scenario())

    def test_hud_command_routing(self) -> None:
        async def _scenario() -> None:
            cfg = SkydiveConfig()
            ctrl = SteeringController(cfg)

            ctrl.handle_hud_command({"cmd": "pause"})
            self.assertTrue(ctrl.is_paused)

            ctrl.handle_hud_command({"cmd": "steer", "text": "改为打开 Notes"})
            self.assertFalse(ctrl.is_paused)
            self.assertEqual(ctrl.drain_steering(), ["改为打开 Notes"])

            ctrl.handle_hud_command({"cmd": "toggle_dryrun"})
            self.assertTrue(cfg.safety.dry_run)

            t_conf = asyncio.create_task(ctrl.request_confirmation("High risk?"))
            await asyncio.sleep(0.01)
            ctrl.handle_hud_command({"cmd": "confirm_response", "approved": True})
            res = await t_conf
            self.assertTrue(res.approved)

            ctrl.handle_hud_command({"cmd": "stop"})
            self.assertTrue(ctrl.is_stopped)

        asyncio.run(_scenario())

    def test_live_session_idle_and_quit_routing(self) -> None:
        from skydive.live import LiveSession

        async def _scenario() -> None:
            cfg = SkydiveConfig()
            sess = LiveSession(cfg)

            sess._on_hud_command({"cmd": "steer", "text": "/mode strict"})
            self.assertEqual(cfg.safety.mode, "strict")

            sess._on_hud_command({"cmd": "steer", "text": "打开计算器算 29*37"})
            queued = await asyncio.wait_for(sess._task_queue.get(), timeout=1.0)
            self.assertEqual(queued, "打开计算器算 29*37")

            sess._on_hud_command({"cmd": "quit_app"})
            self.assertTrue(sess._quit_event.is_set())

        asyncio.run(_scenario())


if __name__ == "__main__":
    unittest.main()
