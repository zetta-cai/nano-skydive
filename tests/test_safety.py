"""Unit tests for 4-layer safety policy and loop guard."""

from __future__ import annotations

import unittest
from pathlib import Path

from skydive.config import SafetyConfig
from skydive.perception import ScreenState, UIElement
from skydive.safety import LoopGuard, SafetyGate


def _make_screen(
    app: str = "Safari",
    elements: list[UIElement] | None = None,
    cursor: tuple[int, int] = (400, 400),
) -> ScreenState:
    return ScreenState(
        frame_index=1,
        timestamp=0.0,
        screen_width=1440,
        screen_height=900,
        scale=2.0,
        frontmost_app=app,
        bundle_id="com.apple.Safari",
        window_title="Test",
        elements=elements or [],
        raw_image_path=Path("/tmp/raw.png"),
        som_image_path=Path("/tmp/som.jpg"),
        som_jpeg_b64="",
        diff_score=1.0,
        cursor=cursor,
    )


class TestSafetyGate(unittest.TestCase):
    def test_catastrophic_shell_blocked(self) -> None:
        gate = SafetyGate(SafetyConfig(mode="auto"))
        for cmd in ["rm -rf /", "rm -fr ~", "mkfs /dev/disk1", "shutdown -h now", "dd if=/dev/zero of=/dev/disk0"]:
            dec = gate.evaluate("run_shell", {"command": cmd})
            self.assertFalse(dec.allowed, f"Expected blocked for: {cmd}")
            self.assertEqual(dec.risk, "blocked")

    def test_high_risk_shell_requires_confirm(self) -> None:
        gate = SafetyGate(SafetyConfig(mode="confirm"))
        for cmd in ["sudo ls", "rm old.txt", "git push origin main", "cat ~/.ssh/id_rsa"]:
            dec = gate.evaluate("run_shell", {"command": cmd})
            self.assertTrue(dec.allowed)
            self.assertTrue(dec.needs_confirmation, f"Expected confirm for: {cmd}")
            self.assertEqual(dec.risk, "high")

    def test_password_field_hard_blocked(self) -> None:
        pwd_elem = UIElement(
            id=3,
            role="AXSecureTextField",
            label="Password",
            title="",
            value="<REDACTED>",
            x=200,
            y=200,
            width=200,
            height=30,
            focused=True,
            is_password=True,
        )
        screen = _make_screen(elements=[pwd_elem])
        gate = SafetyGate(SafetyConfig(mode="auto", block_password_fields=True))

        dec_click = gate.evaluate("click", {"element_id": 3}, screen=screen)
        self.assertFalse(dec_click.allowed)
        self.assertEqual(dec_click.risk, "blocked")

        dec_type = gate.evaluate("type_text", {"text": "secret123"}, screen=screen)
        self.assertFalse(dec_type.allowed)
        self.assertEqual(dec_type.risk, "blocked")

    def test_sensitive_ui_button_requires_confirm(self) -> None:
        pay_btn = UIElement(
            id=7,
            role="AXButton",
            label="立即支付 ¥199",
            title="立即支付",
            value="",
            x=300,
            y=400,
            width=120,
            height=36,
        )
        screen = _make_screen(elements=[pay_btn])
        gate = SafetyGate(SafetyConfig(mode="confirm"))
        dec = gate.evaluate("click", {"element_id": 7}, screen=screen)
        self.assertTrue(dec.allowed)
        self.assertTrue(dec.needs_confirmation)
        self.assertEqual(dec.risk, "high")

    def test_sensitive_app_requires_confirm(self) -> None:
        screen = _make_screen(app="1Password")
        gate = SafetyGate(SafetyConfig(mode="confirm"))
        dec = gate.evaluate("click", {"x": 500, "y": 500}, screen=screen)
        self.assertTrue(dec.allowed)
        self.assertTrue(dec.needs_confirmation)
        self.assertEqual(dec.risk, "high")

    def test_failsafe_corner_blocks_action(self) -> None:
        screen = _make_screen(cursor=(2, 3))
        gate = SafetyGate(SafetyConfig(mode="auto", failsafe_corner_px=5))
        dec = gate.evaluate("click", {"x": 500, "y": 500}, screen=screen)
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.risk, "blocked")

    def test_strict_mode_confirms_normal_click(self) -> None:
        btn = UIElement(id=1, role="AXButton", label="Search", title="Search", value="", x=50, y=50, width=80, height=30)
        screen = _make_screen(elements=[btn])
        gate = SafetyGate(SafetyConfig(mode="strict"))
        dec = gate.evaluate("click", {"element_id": 1}, screen=screen)
        self.assertTrue(dec.allowed)
        self.assertTrue(dec.needs_confirmation)

    def test_loop_guard_detects_repetition_and_errors(self) -> None:
        guard = LoopGuard(max_same=3, max_errors=2)
        self.assertIsNone(guard.record_action("click", {"element_id": 1}, ok=True))
        self.assertIsNone(guard.record_action("click", {"element_id": 1}, ok=True))
        warn = guard.record_action("click", {"element_id": 1}, ok=True)
        self.assertIsNotNone(warn)
        self.assertIn("Loop detected", warn or "")

        guard.reset()
        self.assertIsNone(guard.record_action("click", {"element_id": 1}, ok=False))
        err_warn = guard.record_action("click", {"element_id": 2}, ok=False)
        self.assertIsNotNone(err_warn)
        self.assertIn("Error limit", err_warn or "")


if __name__ == "__main__":
    unittest.main()
