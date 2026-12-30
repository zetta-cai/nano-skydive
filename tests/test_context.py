"""Unit tests for sliding vision window context manager."""

from __future__ import annotations

import unittest
from pathlib import Path

from skydive.context import SYSTEM_PROMPT, ContextManager
from skydive.perception import ScreenState


def _fake_screen(idx: int) -> ScreenState:
    return ScreenState(
        frame_index=idx,
        timestamp=float(idx),
        screen_width=1440,
        screen_height=900,
        scale=2.0,
        frontmost_app=f"App{idx}",
        bundle_id="com.test",
        window_title=f"Win{idx}",
        elements=[],
        raw_image_path=Path(f"/tmp/raw_{idx}.png"),
        som_image_path=Path(f"/tmp/som_{idx}.jpg"),
        som_jpeg_b64=f"B64_{idx}",
        diff_score=0.1,
    )


class TestContextManager(unittest.TestCase):
    def test_sliding_vision_window_folds_old_images(self) -> None:
        ctx = ContextManager(goal="Open Notes", vision_window_size=2)
        for i in range(1, 6):
            steering = ["Switch to Safari instead"] if i == 4 else None
            ctx.add_observation(_fake_screen(i), steering_notes=steering)

        msgs = ctx.build_messages()
        self.assertEqual(msgs[0]["role"], "system")
        self.assertEqual(msgs[0]["content"], SYSTEM_PROMPT)

        obs_msgs = msgs[1:]
        self.assertEqual(len(obs_msgs), 5)
        self.assertIn("Goal: Open Notes", obs_msgs[0]["content"])

        # First 3 frames should be folded text strings (no image_url)
        for idx in range(3):
            self.assertIsInstance(obs_msgs[idx]["content"], str)
            self.assertIn("image folded", obs_msgs[idx]["content"])

        # Last 2 frames should retain multimodal list with image_url
        for idx in (3, 4):
            self.assertIsInstance(obs_msgs[idx]["content"], list)
            parts = obs_msgs[idx]["content"]
            self.assertEqual(parts[1]["type"], "image_url")

        # Frame 4 should contain the steering note
        self.assertIn("[USER STEERING]: Switch to Safari instead", obs_msgs[3]["content"][0]["text"])

    def test_multi_turn_goal_and_reset(self) -> None:
        ctx = ContextManager(vision_window_size=2)
        ctx.start_new_goal("Task 1")
        ctx.add_observation(_fake_screen(1))
        ctx.start_new_goal("Task 2")
        ctx.add_observation(_fake_screen(2))

        msgs = ctx.build_messages()
        self.assertIn("Goal: Task 1", msgs[1]["content"][0]["text"])
        self.assertIn("Goal: Task 2", msgs[2]["content"][0]["text"])

        ctx.reset()
        self.assertEqual(len(ctx.turns), 0)
        self.assertEqual(ctx.compacted_summary, "")


if __name__ == "__main__":
    unittest.main()
