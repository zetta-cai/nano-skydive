"""Unit tests for perception, frame diffing, and Set-of-Mark rendering."""

from __future__ import annotations

import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from skydive.perception import (
    FrameDiffDetector,
    ScreenState,
    filter_and_index_elements,
    render_som_image,
)


class TestPerception(unittest.TestCase):
    def test_filter_dedup_and_reading_order(self) -> None:
        raw = [
            {"role": "AXButton", "label": "Bottom", "x": 100, "y": 400, "width": 80, "height": 30},
            {"role": "AXButton", "label": "TopRight", "x": 500, "y": 20, "width": 80, "height": 30},
            {"role": "AXButton", "label": "TopLeft", "x": 50, "y": 22, "width": 80, "height": 30},
            # Duplicate near TopLeft
            {"role": "AXButton", "label": "TopLeftDup", "x": 52, "y": 23, "width": 80, "height": 30},
            # Off-screen
            {"role": "AXButton", "label": "Offscreen", "x": 2000, "y": 20, "width": 80, "height": 30},
            # Oversized container
            {"role": "AXGroup", "label": "Container", "x": 0, "y": 0, "width": 1440, "height": 900},
        ]
        elems = filter_and_index_elements(raw, screen_width=1440, screen_height=900, max_elements=20)
        self.assertEqual([e.label for e in elems], ["TopLeft", "TopRight", "Bottom"])
        self.assertEqual([e.id for e in elems], [1, 2, 3])

    def test_som_render_scales_retina_image(self) -> None:
        img = Image.new("RGB", (2880, 1800), color=(240, 240, 240))
        elems = filter_and_index_elements(
            [
                {"role": "AXButton", "label": "OK", "x": 100, "y": 100, "width": 100, "height": 40},
                {"role": "AXSecureTextField", "label": "Pwd", "x": 100, "y": 200, "width": 200, "height": 30, "is_password": True},
            ],
            screen_width=1440,
            screen_height=900,
        )
        som_img, jpeg_bytes = render_som_image(img, elems, screen_width=1440, screen_height=900, max_width=1280)
        self.assertEqual(som_img.size, (1280, 800))
        self.assertGreater(len(jpeg_bytes), 500)

    def test_frame_diff_detector(self) -> None:
        det = FrameDiffDetector()
        img1 = Image.new("RGB", (640, 360), color=(100, 100, 100))
        self.assertEqual(det.compute_diff(img1), 1.0)
        self.assertAlmostEqual(det.compute_diff(img1), 0.0, places=5)

        img2 = img1.copy()
        draw = ImageDraw.Draw(img2)
        draw.rectangle([100, 50, 400, 300], fill=(255, 255, 255))
        diff = det.compute_diff(img2)
        self.assertGreater(diff, 0.05)

    def test_normalized_to_logical(self) -> None:
        state = ScreenState(
            frame_index=1,
            timestamp=0.0,
            screen_width=1440,
            screen_height=900,
            scale=2.0,
            frontmost_app="Finder",
            bundle_id="com.apple.finder",
            window_title="",
            elements=[],
            raw_image_path=Path("/tmp/r.png"),
            som_image_path=Path("/tmp/s.jpg"),
            som_jpeg_b64="",
            diff_score=0.0,
        )
        self.assertEqual(state.normalized_to_logical(500, 500), (720, 450))
        self.assertEqual(state.normalized_to_logical(-50, 1500), (0, 900))


if __name__ == "__main__":
    unittest.main()
