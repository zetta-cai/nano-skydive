"""Screen perception, incremental frame diffing, and Set-of-Mark (SoM) annotator."""

from __future__ import annotations

import asyncio
import base64
import io
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from skydive.config import PerceptionConfig
from skydive.mac_bridge import MacBridge


@dataclass(slots=True)
class UIElement:
    id: int
    role: str
    label: str
    title: str
    value: str
    x: int
    y: int
    width: int
    height: int
    focused: bool = False
    is_password: bool = False

    @property
    def center(self) -> tuple[int, int]:
        return (self.x + self.width // 2, self.y + self.height // 2)

    def to_compact_line(self) -> str:
        tag = f"[P{self.id}]" if self.is_password else f"[{self.id}]"
        short_role = self.role.removeprefix("AX")
        text = self.label or self.title or self.value
        text_part = f' "{text}"' if text else ""
        focus_part = " *focused*" if self.focused else ""
        pwd_part = " [PASSWORD-PROTECTED]" if self.is_password else ""
        return (
            f"{tag} {short_role}{text_part} "
            f"@({self.x},{self.y} {self.width}x{self.height}){focus_part}{pwd_part}"
        )


@dataclass
class ScreenState:
    frame_index: int
    timestamp: float
    screen_width: int
    screen_height: int
    scale: float
    frontmost_app: str
    bundle_id: str
    window_title: str
    elements: list[UIElement]
    raw_image_path: Path
    som_image_path: Path
    som_jpeg_b64: str
    diff_score: float
    cursor: tuple[int, int] = field(default=(0, 0))

    def get_element(self, element_id: int) -> UIElement | None:
        for elem in self.elements:
            if elem.id == element_id:
                return elem
        return None

    def normalized_to_logical(self, nx: float, ny: float) -> tuple[int, int]:
        """Convert normalized 0..1000 coordinates to logical macOS screen points."""
        clamped_x = max(0.0, min(1000.0, float(nx)))
        clamped_y = max(0.0, min(1000.0, float(ny)))
        lx = int(round(clamped_x / 1000.0 * self.screen_width))
        ly = int(round(clamped_y / 1000.0 * self.screen_height))
        return (lx, ly)

    def format_elements_prompt(self) -> str:
        header = (
            f"Active App: {self.frontmost_app or 'Unknown'}"
            + (f" | Window: {self.window_title}" if self.window_title else "")
            + f" | Screen: {self.screen_width}x{self.screen_height} (logical)"
            + f" | Frame diff: {self.diff_score:.3f}"
        )
        if not self.elements:
            return header + "\nInteractive Elements: (none detected via Accessibility; use normalized x,y 0..1000)"
        lines = [header, "Interactive Elements (Set-of-Mark IDs):"]
        lines.extend(el.to_compact_line() for el in self.elements)
        return "\n".join(lines)


# High-contrast color palette for SoM overlays
_SOM_COLORS = [
    (220, 38, 38),    # red
    (37, 99, 235),    # blue
    (5, 150, 105),    # emerald
    (217, 119, 6),    # amber
    (124, 58, 237),   # violet
    (219, 39, 119),   # pink
]


def filter_and_index_elements(
    raw_elements: list[dict[str, Any]],
    screen_width: int,
    screen_height: int,
    max_elements: int = 60,
) -> list[UIElement]:
    """Filter, deduplicate, sort top-to-bottom/left-to-right, and assign 1-based SoM IDs."""
    cleaned: list[dict[str, Any]] = []
    seen_centers: list[tuple[int, int, str]] = []

    for item in raw_elements:
        x = int(item.get("x", 0))
        y = int(item.get("y", 0))
        w = int(item.get("width", 0))
        h = int(item.get("height", 0))
        if w < 6 or h < 6:
            continue
        if x + w <= 0 or y + h <= 0 or x >= screen_width or y >= screen_height:
            continue
        # Skip giant full-window containers that clutter SoM
        if w > screen_width * 0.92 and h > screen_height * 0.85:
            continue

        cx = x + w // 2
        cy = y + h // 2
        role = str(item.get("role", "AXElement"))

        duplicate = False
        for sx, sy, srole in seen_centers:
            if abs(cx - sx) <= 6 and abs(cy - sy) <= 6 and srole == role:
                duplicate = True
                break
        if duplicate:
            continue

        seen_centers.append((cx, cy, role))
        cleaned.append(item)

    # Sort in reading order (16px vertical bands, then left-to-right)
    cleaned.sort(key=lambda e: (int(e.get("y", 0)) // 16, int(e.get("x", 0))))
    cleaned = cleaned[:max_elements]

    result: list[UIElement] = []
    for idx, item in enumerate(cleaned, start=1):
        result.append(
            UIElement(
                id=idx,
                role=str(item.get("role", "AXElement")),
                label=str(item.get("label", "")),
                title=str(item.get("title", "")),
                value=str(item.get("value", "")),
                x=int(item.get("x", 0)),
                y=int(item.get("y", 0)),
                width=int(item.get("width", 0)),
                height=int(item.get("height", 0)),
                focused=bool(item.get("focused", False)),
                is_password=bool(item.get("is_password", False)),
            )
        )
    return result


def render_som_image(
    image: Image.Image,
    elements: list[UIElement],
    screen_width: int,
    screen_height: int,
    max_width: int = 1280,
    jpeg_quality: int = 82,
) -> tuple[Image.Image, bytes]:
    """Resize screenshot and draw Set-of-Mark bounding boxes and numbered badges."""
    rgb = image.convert("RGB")
    orig_w, orig_h = rgb.size
    if orig_w > max_width:
        ratio = max_width / float(orig_w)
        new_size = (max_width, max(1, int(round(orig_h * ratio))))
        rgb = rgb.resize(new_size, Image.Resampling.BILINEAR)

    img_w, img_h = rgb.size
    sx = img_w / float(max(1, screen_width))
    sy = img_h / float(max(1, screen_height))

    draw = ImageDraw.Draw(rgb)
    font = ImageFont.load_default()

    for elem in elements:
        x1 = max(0, int(round(elem.x * sx)))
        y1 = max(0, int(round(elem.y * sy)))
        x2 = min(img_w - 1, int(round((elem.x + elem.width) * sx)))
        y2 = min(img_h - 1, int(round((elem.y + elem.height) * sy)))
        if x2 <= x1 or y2 <= y1:
            continue

        color = (185, 28, 28) if elem.is_password else _SOM_COLORS[(elem.id - 1) % len(_SOM_COLORS)]
        draw.rectangle([x1, y1, x2, y2], outline=color, width=2)

        badge_text = f"P{elem.id}" if elem.is_password else str(elem.id)
        text_bbox = draw.textbbox((0, 0), badge_text, font=font)
        tw = text_bbox[2] - text_bbox[0]
        th = text_bbox[3] - text_bbox[1]
        pad_x, pad_y = 4, 2
        bx1 = x1
        by1 = max(0, y1 - th - pad_y * 2)
        bx2 = min(img_w - 1, bx1 + tw + pad_x * 2)
        by2 = min(img_h - 1, by1 + th + pad_y * 2)

        draw.rectangle([bx1, by1, bx2, by2], fill=color)
        draw.text((bx1 + pad_x, by1 + pad_y), badge_text, fill=(255, 255, 255), font=font)

    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return rgb, buf.getvalue()


class FrameDiffDetector:
    """Fast downscaled L1 pixel diff detector to skip redundant VLM calls."""

    def __init__(self, thumb_size: tuple[int, int] = (160, 90)) -> None:
        self.thumb_size = thumb_size
        self._prev_thumb: np.ndarray | None = None

    def compute_diff(self, image: Image.Image) -> float:
        gray = image.convert("L").resize(self.thumb_size, Image.Resampling.BILINEAR)
        arr = np.asarray(gray, dtype=np.float32) / 255.0
        if self._prev_thumb is None:
            self._prev_thumb = arr
            return 1.0
        diff = float(np.mean(np.abs(arr - self._prev_thumb)))
        self._prev_thumb = arr
        return diff

    def reset(self) -> None:
        self._prev_thumb = None


class PerceptionEngine:
    """Captures screen + macOS Accessibility tree and produces SoM-annotated ScreenState."""

    def __init__(
        self,
        bridge: MacBridge,
        config: PerceptionConfig,
        frames_dir: Path,
    ) -> None:
        self.bridge = bridge
        self.config = config
        self.frames_dir = frames_dir
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.diff_detector = FrameDiffDetector()
        self._frame_counter = 0

    async def observe(self) -> ScreenState:
        self._frame_counter += 1
        idx = self._frame_counter
        raw_path = self.frames_dir / f"frame_{idx:04d}_raw.jpg"
        som_path = self.frames_dir / f"frame_{idx:04d}_som.jpg"

        async def _safe_ax() -> dict[str, Any]:
            try:
                return await self.bridge.ax_tree(max_nodes=self.config.max_som_elements * 2)
            except Exception:
                return {"elements": [], "window_title": ""}

        cap_info, ax_info = await asyncio.gather(self.bridge.capture(raw_path), _safe_ax())

        screen = cap_info.get("screen", {})
        screen_w = int(screen.get("width", 1440))
        screen_h = int(screen.get("height", 900))
        scale = float(screen.get("scale", 2.0))
        cursor_info = cap_info.get("cursor", {})
        cursor = (int(cursor_info.get("x", 0)), int(cursor_info.get("y", 0)))

        with Image.open(raw_path) as img:
            diff_score = self.diff_detector.compute_diff(img)
            elements = filter_and_index_elements(
                ax_info.get("elements", []),
                screen_width=screen_w,
                screen_height=screen_h,
                max_elements=self.config.max_som_elements,
            )
            _, jpeg_bytes = render_som_image(
                img,
                elements=elements,
                screen_width=screen_w,
                screen_height=screen_h,
                max_width=self.config.max_image_width,
                jpeg_quality=self.config.jpeg_quality,
            )

        som_path.write_bytes(jpeg_bytes)
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")

        return ScreenState(
            frame_index=idx,
            timestamp=time.time(),
            screen_width=screen_w,
            screen_height=screen_h,
            scale=scale,
            frontmost_app=str(cap_info.get("frontmost_app", "")),
            bundle_id=str(cap_info.get("bundle_id", "")),
            window_title=str(ax_info.get("window_title", "")),
            elements=elements,
            raw_image_path=raw_path,
            som_image_path=som_path,
            som_jpeg_b64=b64,
            diff_score=diff_score,
            cursor=cursor,
        )
