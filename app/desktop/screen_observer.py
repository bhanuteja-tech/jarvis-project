"""Screen Observer with fast in-memory ``mss`` capture, frame diffing, and Set-of-Mark.

Never writes screenshots to disk unless explicitly requested via ``save_to_disk``.
Produces compact JPEG frames + deterministic perceptual/MSE frame hashes so the
Vision agent loop skips unchanged screens and respects sensitive-window guards.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.desktop.sensitive_guard import check_sensitive_screen
from app.desktop.window_controller import WindowController, default_window_controller

logger = logging.getLogger(__name__)

try:
    import mss  # type: ignore[import-untyped]
except ImportError:
    mss = None

try:
    from PIL import Image, ImageChops, ImageDraw, ImageGrab
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageChops = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageGrab = None  # type: ignore[assignment]


@dataclass
class CapturedFrame:
    """In-memory captured screen frame with diff metadata."""

    jpeg_bytes: bytes
    width: int
    height: int
    original_width: int
    original_height: int
    monitor_index: int
    frame_hash: str
    frame_changed: bool
    change_ratio: float
    elapsed_ms: float
    timestamp: float
    annotated_som: bool = False

    def to_base64(self) -> str:
        return base64.b64encode(self.jpeg_bytes).decode("ascii")

    def to_metadata_dict(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "original_width": self.original_width,
            "original_height": self.original_height,
            "monitor_index": self.monitor_index,
            "size_bytes": len(self.jpeg_bytes),
            "frame_hash": self.frame_hash,
            "frame_changed": self.frame_changed,
            "change_ratio": round(self.change_ratio, 4),
            "elapsed_ms": round(self.elapsed_ms, 1),
            "annotated_som": self.annotated_som,
            "timestamp": self.timestamp,
        }


def compute_frame_diff(prev_thumb: Any | None, curr_thumb: Any) -> tuple[bool, float]:
    """Compute normalized mean-difference ratio between two small grayscale thumbnails."""
    if prev_thumb is None or ImageChops is None:
        return True, 1.0
    if prev_thumb.size != curr_thumb.size:
        return True, 1.0
    diff = ImageChops.difference(prev_thumb, curr_thumb)
    raw = diff.tobytes()
    if not raw:
        return False, 0.0
    mean_diff = sum(raw) / (len(raw) * 255.0)
    return mean_diff >= 0.008, float(mean_diff)


def draw_set_of_mark_overlay(
    img: Any,
    elements: list[dict[str, Any]],
    *,
    monitor_left: int = 0,
    monitor_top: int = 0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    max_marks: int = 60,
) -> Any:
    """Draw numbered bounding-box badges (Set-of-Mark) onto a copy of ``img``."""
    if ImageDraw is None or not elements:
        return img
    annotated = img.copy()
    draw = ImageDraw.Draw(annotated)
    for el in elements[:max_marks]:
        rect = el.get("rect")
        eid = el.get("id")
        if not rect or len(rect) != 4 or eid is None:
            continue
        x1 = int((rect[0] - monitor_left) * scale_x)
        y1 = int((rect[1] - monitor_top) * scale_y)
        x2 = int((rect[2] - monitor_left) * scale_x)
        y2 = int((rect[3] - monitor_top) * scale_y)
        if x2 <= x1 or y2 <= y1:
            continue
        draw.rectangle([x1, y1, x2, y2], outline=(0, 210, 255), width=2)
        badge_txt = str(eid)
        bx2 = x1 + max(18, len(badge_txt) * 8 + 6)
        by2 = y1 + 16
        draw.rectangle([x1, y1, bx2, by2], fill=(0, 140, 200))
        draw.text((x1 + 3, y1 + 2), badge_txt, fill=(255, 255, 255))
    return annotated


class ScreenObserver:
    """Captures in-memory JPEG frames with diffing, SoM overlays, and privacy checks."""

    def __init__(self, window_controller: WindowController | None = None) -> None:
        self.window_controller = window_controller or default_window_controller
        self._last_thumb: Any | None = None
        self._last_hash: str | None = None

    def capture_frame_in_memory(
        self,
        *,
        monitor_index: int = 0,
        max_width: int = 1280,
        quality: int = 72,
        som_elements: list[dict[str, Any]] | None = None,
        skip_sensitive_check: bool = False,
        current_url: str | None = None,
    ) -> dict[str, Any]:
        """Capture a monitor frame purely in memory (zero disk writes)."""
        if not skip_sensitive_check:
            active_win = self.window_controller.get_active_window()
            win_title = active_win.get("title") if active_win else ""
            sens = check_sensitive_screen(window_title=win_title, url=current_url)
            if sens.blocked:
                return {
                    "success": False,
                    "action": "capture_frame",
                    "blocked": True,
                    "error": "sensitive_screen_blocked",
                    "category": sens.category,
                    "message": sens.reason or "Sensitive screen detected; capture paused.",
                }

        if Image is None:
            return {
                "success": False,
                "action": "capture_frame",
                "error": "pillow_unavailable",
                "message": "Pillow is required for in-memory screen capture.",
            }

        t0 = time.perf_counter()
        mon_left = 0
        mon_top = 0
        try:
            if mss is not None:
                with mss.mss() as sct:
                    # sct.monitors[0] is the virtual combined screen; [1..] are physical monitors
                    phys_idx = monitor_index + 1 if monitor_index + 1 < len(sct.monitors) else 1
                    mon = sct.monitors[phys_idx]
                    mon_left = int(mon.get("left", 0))
                    mon_top = int(mon.get("top", 0))
                    shot = sct.grab(mon)
                    img = Image.frombytes("RGB", shot.size, shot.rgb)
            elif ImageGrab is not None:
                img = ImageGrab.grab(all_screens=False).convert("RGB")
            else:
                return {
                    "success": False,
                    "action": "capture_frame",
                    "error": "capture_backend_unavailable",
                    "message": "Neither mss nor PIL.ImageGrab is available.",
                }
        except Exception as exc:  # noqa: BLE001
            logger.error("in-memory screen capture failed: %s", exc)
            return {
                "success": False,
                "action": "capture_frame",
                "error": str(exc),
                "message": f"Failed to capture screen: {exc}",
            }

        orig_w, orig_h = img.size
        scale_x = 1.0
        scale_y = 1.0
        if orig_w > max_width > 0:
            ratio = max_width / float(orig_w)
            new_w = max_width
            new_h = max(1, int(round(orig_h * ratio)))
            img = img.resize((new_w, new_h), Image.Resampling.BILINEAR)
            scale_x = new_w / float(orig_w)
            scale_y = new_h / float(orig_h)

        # Compute diff on a compact 160x90 grayscale thumbnail (<1ms).
        thumb = img.convert("L").resize((160, 90), Image.Resampling.NEAREST)
        frame_changed, change_ratio = compute_frame_diff(self._last_thumb, thumb)
        self._last_thumb = thumb
        frame_hash = hashlib.sha256(thumb.tobytes()).hexdigest()[:16]
        self._last_hash = frame_hash

        annotated_som = False
        out_img = img
        if som_elements:
            out_img = draw_set_of_mark_overlay(
                img,
                som_elements,
                monitor_left=mon_left,
                monitor_top=mon_top,
                scale_x=scale_x,
                scale_y=scale_y,
            )
            annotated_som = True

        buf = io.BytesIO()
        out_img.save(buf, format="JPEG", quality=max(30, min(95, int(quality))), optimize=False)
        jpeg_bytes = buf.getvalue()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        frame = CapturedFrame(
            jpeg_bytes=jpeg_bytes,
            width=out_img.width,
            height=out_img.height,
            original_width=orig_w,
            original_height=orig_h,
            monitor_index=monitor_index,
            frame_hash=frame_hash,
            frame_changed=frame_changed,
            change_ratio=change_ratio,
            elapsed_ms=elapsed_ms,
            timestamp=time.time(),
            annotated_som=annotated_som,
        )
        return {
            "success": True,
            "action": "capture_frame",
            "frame": frame,
            **frame.to_metadata_dict(),
            "message": (
                f"Captured {frame.width}×{frame.height} frame in {elapsed_ms:.0f}ms "
                f"({len(jpeg_bytes) // 1024} KB, changed={frame.frame_changed}, diff={change_ratio:.3f})."
            ),
        }

    def capture_screen(self, output_path: str | None = None) -> dict[str, Any]:
        """Capture full screen image and save to disk (explicit user request only)."""
        target = (
            Path(output_path)
            if output_path
            else (Path.cwd() / "screenshots" / f"screen_{int(time.time())}.png")
        )
        target.parent.mkdir(parents=True, exist_ok=True)

        try:
            if ImageGrab is None:
                raise RuntimeError("PIL.ImageGrab is unavailable")
            img = ImageGrab.grab(all_screens=True)
            img.save(str(target), format="PNG")
            logger.info("screenshot saved to %s", target)
            return {
                "success": True,
                "action": "capture_screen",
                "path": str(target),
                "width": img.width,
                "height": img.height,
                "message": f"Screenshot captured and saved to {target.name}.",
            }
        except Exception as exc:  # noqa: BLE001
            logger.error("error capturing screen: %s", exc)
            return {
                "success": False,
                "action": "capture_screen",
                "error": f"Failed to capture screen: {exc}",
            }

    def get_active_window_screenshot(self, output_path: str | None = None) -> dict[str, Any]:
        """Capture only the bounding box of the active window."""
        active_win = self.window_controller.get_active_window()
        if not active_win:
            return self.capture_screen(output_path)

        hwnd = active_win.get("hwnd")
        bounds = self.window_controller.get_window_bounds(hwnd) if hwnd else None
        if not bounds or bounds["width"] <= 0 or bounds["height"] <= 0:
            return self.capture_screen(output_path)

        target = (
            Path(output_path)
            if output_path
            else (Path.cwd() / "screenshots" / f"window_{int(time.time())}.png")
        )
        target.parent.mkdir(parents=True, exist_ok=True)

        bbox = (bounds["left"], bounds["top"], bounds["right"], bounds["bottom"])
        try:
            if ImageGrab is None:
                raise RuntimeError("PIL.ImageGrab is unavailable")
            img = ImageGrab.grab(bbox=bbox)
            img.save(str(target), format="PNG")
            return {
                "success": True,
                "action": "capture_window",
                "path": str(target),
                "window_title": active_win.get("title"),
                "message": f"Captured active window '{active_win.get('title')}'.",
            }
        except Exception as exc:  # noqa: BLE001
            logger.error("error capturing window: %s", exc)
            return self.capture_screen(output_path)


default_screen_observer = ScreenObserver()

__all__ = [
    "CapturedFrame",
    "ScreenObserver",
    "compute_frame_diff",
    "default_screen_observer",
    "draw_set_of_mark_overlay",
]
