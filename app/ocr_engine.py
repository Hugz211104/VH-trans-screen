from __future__ import annotations

import asyncio
import gc
import logging
import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from app.config import AppConfig
from app.win_utils import get_system_profile

if TYPE_CHECKING:
    import numpy as np

# Lazy-loaded heavy modules (keeps cold GUI startup free of numpy/cv2/PIL/rapidocr/onnxruntime)
_NP = None
_CV2 = None
_WINRT_API = None


def _get_np():
    global _NP
    if _NP is None:
        import numpy as np

        _NP = np
    return _NP


def _get_cv2():
    global _CV2
    if _CV2 is None:
        import cv2

        _CV2 = cv2
    return _CV2


def _get_winrt_api():
    global _WINRT_API
    if _WINRT_API is None:
        from winrt.windows.globalization import Language
        from winrt.windows.graphics.imaging import (
            BitmapAlphaMode,
            BitmapBufferAccessMode,
            BitmapPixelFormat,
            SoftwareBitmap,
        )
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.storage.streams import Buffer as WinRTBuffer

        _WINRT_API = (
            Language,
            BitmapAlphaMode,
            BitmapPixelFormat,
            SoftwareBitmap,
            OcrEngine,
            WinRTBuffer,
            BitmapBufferAccessMode,
        )
    return _WINRT_API


# Common 3D game HUD counters / compass / timers / noise that shouldn't trigger translation
_HUD_NOISE_PATTERNS = (
    re.compile(r"^[\d\s.,:/%+\-×x°()\[\]]+$", re.UNICODE),
    re.compile(r"^(?:\d+\s*fps|fps\s*\d+|ping\s*\d+\s*ms|\d+\s*ms)$", re.IGNORECASE),
    re.compile(r"^(?:[NSEW]{1,3}|NE|NW|SE|SW|\d{1,3}°)$"),
    re.compile(r"^\d+(?:\.\d+)?\s*(?:m|km|ft|yd|s|ms|hp|mp|xp|lv|lvl)$", re.IGNORECASE),
)
# Combined single-pass regex for hot-path HUD filtering (equivalent to _HUD_NOISE_PATTERNS)
_HUD_NOISE_RE = re.compile(
    r"^(?:"
    r"[\d\s.,:/%+\-×x°()\[\]]+"
    r"|(?i:\d+\s*fps|fps\s*\d+|ping\s*\d+\s*ms|\d+\s*ms)"
    r"|[NSEW]{1,3}|NE|NW|SE|SW|\d{1,3}°"
    r"|(?i:\d+(?:\.\d+)?\s*(?:m|km|ft|yd|s|ms|hp|mp|xp|lv|lvl))"
    r")$",
    re.UNICODE,
)
# Keep compass tokens ([NSEW]{1,2}) case-sensitive so English words like "We" are never dropped
_HUD_TOKEN_RE = re.compile(
    r"^(?:(?i:\d+(?:\.\d+)?(?:fps|ms|m|km|ft|%|°|s)?|fps|ping)|[NSEW]{1,2}|[0-9:/.,+-]+)$"
)
_NO_SPACE_BEFORE = frozenset(".,;:!?)]}%”’")
_NO_SPACE_AFTER = frozenset("([{$“‘")


def is_hud_or_noise_text(text: str, box_h: float, is_cjk: bool) -> bool:
    """Filter out 3D background artifacts, FPS counters, compasses, and pure numeric HUD."""
    stripped = text.strip()
    if not stripped or box_h < 10.0:
        return True
    if _HUD_NOISE_RE.match(stripped):
        return True
    if not is_cjk:
        # Early-exit alpha count avoids scanning entire long dialogue lines
        alpha = 0
        for ch in stripped:
            if ch.isalpha():
                alpha += 1
                if alpha >= 2:
                    break
        if alpha < 2:
            return True
        tokens = stripped.split()
        if tokens and all(_HUD_TOKEN_RE.match(tok) for tok in tokens):
            return True
    return False


@dataclass(slots=True)
class OcrBlock:
    """Detected text block (line or merged paragraph) with normalized DPI-independent bounds."""

    text: str
    nx: float
    ny: float
    nw: float
    nh: float
    bg_rgb: tuple[int, int, int] = (16, 18, 24)
    fg_rgb: tuple[int, int, int] = (255, 255, 255)
    translated: str = ""
    line_count: int = 1


@dataclass(slots=True)
class _RawLine:
    text: str
    x: float
    y: float
    w: float
    h: float

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h

    @property
    def cy(self) -> float:
        return self.y + self.h * 0.5


def get_available_ocr_languages() -> list[tuple[str, str]]:
    """Return installed Windows OCR languages plus core PP-OCRv5 game languages."""
    seen: set[str] = set()
    langs: list[tuple[str, str]] = []
    try:
        from winrt.windows.media.ocr import OcrEngine

        for lang in OcrEngine.available_recognizer_languages:
            langs.append((lang.language_tag, lang.display_name))
            seen.add(lang.language_tag.lower())
    except Exception:
        pass
    for tag, name in [
        ("en-US", "English (United States)"),
        ("ja", "Japanese (PP-OCRv5)"),
        ("zh-Hans-CN", "Chinese Simplified (PP-OCRv5)"),
        ("ko", "Korean (PP-OCRv5)"),
    ]:
        prefix = tag.split("-")[0].lower()
        if not any(s.startswith(prefix) for s in seen):
            langs.append((tag, name))
            seen.add(tag.lower())
    return langs


def _sample_box_colors_bgra(
    bgra_arr: np.ndarray, x: float, y: float, w: float, h: float
) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """Fast uint8 border median sampling directly from BGRA view (zero float64 median overhead)."""
    ih, iw = bgra_arr.shape[:2]
    if ih <= 0 or iw <= 0:
        return (16, 18, 24), (255, 255, 255)
    x0 = int(x) - 3
    if x0 < 0:
        x0 = 0
    elif x0 >= iw:
        x0 = iw - 1
    y0 = int(y) - 3
    if y0 < 0:
        y0 = 0
    elif y0 >= ih:
        y0 = ih - 1
    x1 = int(x + w) + 3
    if x1 >= iw:
        x1 = iw - 1
    if x1 < x0:
        x1 = x0
    y1 = int(y + h) + 3
    if y1 >= ih:
        y1 = ih - 1
    if y1 < y0:
        y1 = y0

    step_x = (x1 - x0) >> 3
    if step_x < 1:
        step_x = 1
    step_y = (y1 - y0) >> 2
    if step_y < 1:
        step_y = 1

    np = _NP or _get_np()
    border = np.concatenate(
        (
            bgra_arr[y0, x0 : x1 + 1 : step_x, :3],
            bgra_arr[y1, x0 : x1 + 1 : step_x, :3],
            bgra_arr[y0 : y1 + 1 : step_y, x0, :3],
            bgra_arr[y0 : y1 + 1 : step_y, x1, :3],
        ),
        axis=0,
    )
    n = border.shape[0]
    if n == 0:
        return (16, 18, 24), (255, 255, 255)

    # In-place uint8 column sort on ~24-30 pixels (~5x faster than float64 np.median)
    border.sort(axis=0)
    med = border[n >> 1]
    r, g, b = int(med[2]), int(med[1]), int(med[0])
    fg = (18, 18, 22) if (299 * r + 587 * g + 114 * b) > 155000 else (255, 255, 255)
    return (r, g, b), fg


def _join_line_fragments(parts: list[str], is_cjk: bool) -> str:
    """Join same-line fragments cleanly without inserting spaces before closing punctuation."""
    if len(parts) == 1:
        return parts[0].strip()
    if is_cjk:
        return "".join(p.strip() for p in parts if p.strip())
    out: list[str] = []
    prev = ""
    for raw in parts:
        frag = raw.strip()
        if not frag:
            continue
        if prev and frag[0] not in _NO_SPACE_BEFORE and prev[-1] not in _NO_SPACE_AFTER:
            out.append(" ")
        out.append(frag)
        prev = frag
    return "".join(out)


def _merge_same_baseline_fragments(lines: list[_RawLine], is_cjk: bool) -> list[_RawLine]:
    """Merge horizontal fragments on the same line (handles slight vertical jitter cleanly)."""
    if len(lines) <= 1:
        return lines
    # Pre-unpack geometry into plain tuples to avoid repeated @property calls during sort & scan
    ordered = sorted(
        ((l.x, l.y, l.x + l.w, l.y + l.h, l.h, l.y + l.h * 0.5, l.text) for l in lines),
        key=lambda t: (t[0], t[5]),
    )
    # Mutable entries: [parts, x0, y0, x1, y1, h, cy]
    merged: list[list] = []

    for ix0, iy0, ix1, iy1, ih, icy, itext in ordered:
        placed = False
        # Reverse scan hits the immediately preceding horizontal neighbor first
        for i in range(len(merged) - 1, -1, -1):
            cur = merged[i]
            ch = cur[5]
            avg_h = (ch + ih) * 0.5
            cy_diff = cur[6] - icy
            if cy_diff < 0.0:
                cy_diff = -cy_diff
            if cy_diff > avg_h * 0.45:
                continue
            gap = ix0 - cur[3]
            if gap < -avg_h * 0.5 or gap > avg_h * 2.4:
                continue
            lo_h = ch if ch < ih else ih
            hi_h = ih if ch < ih else ch
            if hi_h > (lo_h if lo_h > 1.0 else 1.0) * 1.65:
                continue
            if ix0 < cur[1]:
                cur[1] = ix0
            if iy0 < cur[2]:
                cur[2] = iy0
            if ix1 > cur[3]:
                cur[3] = ix1
            if iy1 > cur[4]:
                cur[4] = iy1
            nh = cur[4] - cur[2]
            cur[5] = nh
            cur[6] = cur[2] + nh * 0.5
            cur[0].append(itext)
            placed = True
            break
        if not placed:
            merged.append([[itext], ix0, iy0, ix1, iy1, ih, icy])

    return [
        _RawLine(
            text=_join_line_fragments(m[0], is_cjk),
            x=m[1],
            y=m[2],
            w=m[3] - m[1],
            h=m[4] - m[2],
        )
        for m in merged
    ]


def _suppress_overlapping_lines(lines: list[_RawLine], iou_thresh: float = 0.6) -> list[_RawLine]:
    """Drop duplicate or heavily nested OCR boxes on the same text region."""
    if len(lines) <= 1:
        return lines
    # Prefer longer text / cleaner boxes first; cache bounds & area once per box
    ordered = sorted(
        lines,
        key=lambda l: (len(l.text), l.w * l.h),
        reverse=True,
    )
    kept: list[_RawLine] = []
    # Plain tuples (x0, y0, x1, y1, area) avoid @property & area recomputation in inner loop
    kept_bounds: list[tuple[float, float, float, float, float]] = []
    for cand in ordered:
        cx0 = cand.x
        cy0 = cand.y
        cx1 = cx0 + cand.w
        cy1 = cy0 + cand.h
        c_area = cand.w * cand.h
        if c_area < 1.0:
            c_area = 1.0
        dup = False
        for kx0, ky0, kx1, ky1, k_area in kept_bounds:
            # Fast AABB rejection (guarantees ix > 0 and iy > 0 when passed)
            if cx0 >= kx1 or kx0 >= cx1 or cy0 >= ky1 or ky0 >= cy1:
                continue
            ix = (cx1 if cx1 < kx1 else kx1) - (cx0 if cx0 > kx0 else kx0)
            iy = (cy1 if cy1 < ky1 else ky1) - (cy0 if cy0 > ky0 else ky0)
            min_area = c_area if c_area < k_area else k_area
            if (ix * iy) >= iou_thresh * min_area:
                dup = True
                break
        if not dup:
            kept.append(cand)
            kept_bounds.append((cx0, cy0, cx1, cy1, c_area))
    return kept


def _merge_lines_into_blocks(
    lines: list[_RawLine], is_cjk: bool, deduplicate: bool = True
) -> list[tuple[str, float, float, float, float, int]]:
    """Group vertically adjacent lines into dialogue paragraphs using active-band pruning."""
    if not lines:
        return []

    if deduplicate:
        lines = _suppress_overlapping_lines(lines)
    lines = _merge_same_baseline_fragments(lines, is_cjk)
    sorted_lines = sorted(lines, key=lambda l: (l.y, l.x))
    sep = "" if is_cjk else " "

    # Active groups: [parts, left, top, right, bottom, last_bottom, last_h, order_idx]
    # Because h_ratio <= 1.45 bounds future h <= 1.45 * last_h, max possible v_gap is
    # 0.55 * 0.5 * (1 + 1.45) * last_h = 0.67375 * last_h. Any group past 0.7 * last_h
    # can never match future lines (sorted by y) and is retired to `finished`.
    active: list[list] = []
    finished: list[list] = []
    next_order = 0

    for line in sorted_lines:
        lx = line.x
        ly = line.y
        lw = line.w
        lh = line.h
        lright = lx + lw
        lbottom = ly + lh
        lmid_x = lx + lw * 0.5
        ltext = line.text.strip()

        placed = False
        # Reverse scan checks the vertically nearest active paragraphs first
        for idx in range(len(active) - 1, -1, -1):
            g = active[idx]
            last_bottom = g[5]
            last_h = g[6]
            v_gap = ly - last_bottom
            if v_gap > (last_h if last_h > 1.0 else 1.0) * 0.7:
                # Group is vertically out of reach for this line and all subsequent lines
                finished.append(active.pop(idx))
                continue
            avg_h = (lh + last_h) * 0.5
            # Tighter vertical gap (0.55x) so separate menu buttons don't merge into giant boxes
            if v_gap < -0.25 * avg_h or v_gap > 0.55 * avg_h:
                continue
            lo_h = lh if lh < last_h else last_h
            hi_h = last_h if lh < last_h else lh
            if hi_h > (lo_h if lo_h > 1.0 else 1.0) * 1.45:
                continue
            g_left = g[1]
            g_right = g[3]
            overlap = (g_right if g_right < lright else lright) - (
                g_left if g_left > lx else lx
            )
            if overlap <= 0.0:
                continue
            gw = g_right - g_left
            min_w = gw if gw < lw else lw
            if min_w < 1.0:
                min_w = 1.0
            left_diff = lx - g_left
            if left_diff < 0.0:
                left_diff = -left_diff
            center_diff = lmid_x - (g_left + g_right) * 0.5
            if center_diff < 0.0:
                center_diff = -center_diff
            if overlap >= 0.35 * min_w or left_diff <= avg_h * 1.5 or center_diff <= avg_h * 2.0:
                if ltext:
                    g[0].append(ltext)
                g[8] += 1
                if lx < g_left:
                    g[1] = lx
                if ly < g[2]:
                    g[2] = ly
                if lright > g_right:
                    g[3] = lright
                if lbottom > g[4]:
                    g[4] = lbottom
                g[5] = lbottom
                g[6] = lh
                placed = True
                break
        if not placed:
            parts = [ltext] if ltext else []
            active.append([parts, lx, ly, lright, lbottom, lbottom, lh, next_order, 1])
            next_order += 1

    if finished:
        all_groups = finished + active
        all_groups.sort(key=lambda g: g[7])
    else:
        all_groups = active

    return [
        (
            sep.join(g[0]),
            g[1],
            g[2],
            g[3] - g[1],
            g[4] - g[2],
            g[8],
        )
        for g in all_groups
    ]


def _build_blocks(
    raw_lines: list[_RawLine],
    orig_bgra_arr: np.ndarray,
    work_w: int,
    work_h: int,
    is_cjk: bool,
    merge_lines: bool,
    min_text_length: int,
    sample_colors: bool = True,
) -> list[OcrBlock]:
    """Shared block-merging and adaptive color sampling stage for both OCR engines."""
    if not raw_lines:
        return []
    raw_lines = _suppress_overlapping_lines(raw_lines)
    if merge_lines:
        grouped = _merge_lines_into_blocks(raw_lines, is_cjk=is_cjk, deduplicate=False)
    else:
        # Restore top-to-bottom, left-to-right reading order after longest-first suppression
        raw_lines.sort(key=lambda l: (l.y, l.x))
        grouped = [(l.text, l.x, l.y, l.w, l.h, 1) for l in raw_lines]

    ih, iw = orig_bgra_arr.shape[:2]
    inv_w = 1.0 / work_w
    inv_h = 1.0 / work_h
    sx, sy = iw * inv_w, ih * inv_h

    blocks: list[OcrBlock] = []
    for text, x, y, w, h, line_count in grouped:
        if len(text.strip()) < min_text_length:
            continue
        if sample_colors:
            bg_rgb, fg_rgb = _sample_box_colors_bgra(
                orig_bgra_arr, x * sx, y * sy, w * sx, h * sy
            )
        else:
            bg_rgb, fg_rgb = (16, 18, 24), (255, 255, 255)
        blocks.append(
            OcrBlock(
                text=text,
                nx=x * inv_w,
                ny=y * inv_h,
                nw=w * inv_w,
                nh=h * inv_h,
                bg_rgb=bg_rgb,
                fg_rgb=fg_rgb,
                line_count=line_count,
            )
        )
    return blocks


def _compute_windows_ocr_target_size(
    iw: int,
    ih: int,
    max_width: int,
    enhance_font: bool,
    low_spec_mode: bool,
) -> tuple[int, int]:
    """Compute target (work_w, work_h) for Windows OCR preprocessing."""
    if enhance_font:
        if low_spec_mode:
            cap_w = max_width if max_width > 0 else 960
            if iw > cap_w:
                return cap_w, max(16, int(round(ih * (cap_w / iw))))
            return iw, ih
        if ih <= 480 and iw <= 1600:
            return int(round(iw * 1.25)), int(round(ih * 1.25))
        if max_width > 0 and iw > max(max_width, 1600):
            return 1600, max(16, int(round(ih * (1600 / iw))))
        return iw, ih
    if max_width > 0 and iw > max_width:
        return max_width, max(16, int(round(ih * (max_width / iw))))
    return iw, ih


def _preprocess_windows_ocr_bgra(
    orig_arr: np.ndarray,
    iw: int,
    ih: int,
    max_width: int,
    enhance_font: bool,
    low_spec_mode: bool,
) -> tuple[np.ndarray, int, int]:
    """Fast, low-RAM OpenCV/NumPy preprocessing directly on BGRA (replaces 5-copy PIL chain)."""
    work_w, work_h = _compute_windows_ocr_target_size(
        iw, ih, max_width, enhance_font, low_spec_mode
    )
    work = orig_arr
    if work_w != iw or work_h != ih:
        cv2 = _CV2 or _get_cv2()
        work = cv2.resize(orig_arr, (work_w, work_h), interpolation=cv2.INTER_LINEAR)

    if enhance_font:
        cv2 = _CV2 or _get_cv2()
        # Explicit 5x5 AVX2 Gaussian kernel captures >96% of sigma=1.2 energy (~30% faster than 9x9)
        blur = cv2.GaussianBlur(work, (5, 5), sigmaX=1.2)
        cv2.addWeighted(work, 1.18 * 2.55, blur, -1.18 * 1.55, -23.04, dst=blur)
        return blur, work_w, work_h

    return work, work_w, work_h


def _build_windows_ocr_bitmap_gray(
    orig_arr: np.ndarray,
    iw: int,
    ih: int,
    max_width: int,
    enhance_font: bool,
    low_spec_mode: bool,
    SoftwareBitmap,
    BitmapPixelFormat,
    BitmapAlphaMode,
    BitmapBufferAccessMode,
):
    """Preprocess to 1-channel GRAY8 and write straight into a locked WinRT SoftwareBitmap.

    Eliminates WinRTBuffer allocation, create_copy_from_buffer copy, 4-channel sharpen overhead,
    and Windows OCR's internal BGRA->Gray conversion.
    """
    np = _NP or _get_np()
    cv2 = _CV2 or _get_cv2()
    work_w, work_h = _compute_windows_ocr_target_size(
        iw, ih, max_width, enhance_font, low_spec_mode
    )

    # Convert to 1-channel gray on the smaller side (downscale before cvtColor, upscale after cvtColor)
    src_bgra = orig_arr
    gray: Optional[np.ndarray] = None
    if work_w < iw or work_h < ih:
        src_bgra = cv2.resize(orig_arr, (work_w, work_h), interpolation=cv2.INTER_LINEAR)
    elif work_w > iw or work_h > ih:
        small_gray = cv2.cvtColor(orig_arr, cv2.COLOR_BGRA2GRAY)
        gray = cv2.resize(small_gray, (work_w, work_h), interpolation=cv2.INTER_LINEAR)

    bitmap = SoftwareBitmap(
        BitmapPixelFormat.GRAY8, work_w, work_h, BitmapAlphaMode.IGNORE
    )
    try:
        with bitmap.lock_buffer(BitmapBufferAccessMode.WRITE) as buf:
            plane = buf.get_plane_description(0)
            stride = plane.stride
            start = plane.start_index
            with buf.create_reference() as ref:
                with memoryview(ref) as mv:
                    nbytes = work_h * work_w
                    if stride == work_w and len(mv) >= start + nbytes:
                        dst = np.frombuffer(
                            mv, dtype=np.uint8, count=nbytes, offset=start
                        ).reshape((work_h, work_w))
                        if enhance_font:
                            if gray is None:
                                gray = cv2.cvtColor(src_bgra, cv2.COLOR_BGRA2GRAY)
                            blur = cv2.GaussianBlur(gray, (5, 5), sigmaX=1.2)
                            cv2.addWeighted(
                                gray, 1.18 * 2.55, blur, -1.18 * 1.55, -23.04, dst=dst
                            )
                        elif gray is not None:
                            np.copyto(dst, gray)
                        else:
                            cv2.cvtColor(src_bgra, cv2.COLOR_BGRA2GRAY, dst=dst)
                        del dst
                    else:
                        # Strided WIC layout (e.g., odd widths where final row omits trailing pad bytes)
                        if gray is None:
                            gray = cv2.cvtColor(src_bgra, cv2.COLOR_BGRA2GRAY)
                        if enhance_font:
                            blur = cv2.GaussianBlur(gray, (5, 5), sigmaX=1.2)
                            cv2.addWeighted(
                                gray, 1.18 * 2.55, blur, -1.18 * 1.55, -23.04, dst=blur
                            )
                            gray = blur
                        flat_dst = np.frombuffer(mv, dtype=np.uint8)
                        if work_h > 1:
                            head_end = start + (work_h - 1) * stride
                            flat_dst[start:head_end].reshape(
                                (work_h - 1, stride)
                            )[:, :work_w] = gray[:-1]
                        last_start = start + (work_h - 1) * stride
                        flat_dst[last_start : last_start + work_w] = gray[-1]
                        del flat_dst
        return bitmap, work_w, work_h
    except Exception:
        try:
            bitmap.close()
        except Exception:
            pass
        raise


class WindowsOcrEngine:
    """Fast local Windows 10/11 OCR engine with low-RAM OpenCV font-sharpening enhancer."""

    def __init__(self, language_tag: str = "en-US") -> None:
        self._language_tag = ""
        self._engine = None
        self.set_language(language_tag)

    def set_language(self, language_tag: str) -> None:
        if language_tag == self._language_tag and self._engine is not None:
            return
        self._language_tag = language_tag
        Language, _, _, _, OcrEngine, _, _ = _get_winrt_api()
        try:
            lang = Language(language_tag)
            if OcrEngine.is_language_supported(lang):
                self._engine = OcrEngine.try_create_from_language(lang)
                if self._engine is not None:
                    return
        except Exception:
            pass
        self._engine = OcrEngine.try_create_from_user_profile_languages()

    async def recognize_bgra_async(
        self,
        bgra: bytes | bytearray,
        iw: int,
        ih: int,
        merge_lines: bool = True,
        min_text_length: int = 2,
        max_width: int = 1280,
        filter_hud_noise: bool = True,
        enhance_font: bool = False,
        low_spec_mode: bool = False,
        sample_colors: bool = True,
    ) -> list[OcrBlock]:
        if self._engine is None or iw <= 0 or ih <= 0:
            return []
        expected_bytes = iw * ih * 4
        if len(bgra) < expected_bytes:
            return []

        np = _NP or _get_np()
        (
            _,
            BitmapAlphaMode,
            BitmapPixelFormat,
            SoftwareBitmap,
            _,
            WinRTBuffer,
            BitmapBufferAccessMode,
        ) = _get_winrt_api()

        orig_arr = np.frombuffer(bgra, dtype=np.uint8, count=expected_bytes).reshape((ih, iw, 4))

        try:
            bitmap, work_w, work_h = _build_windows_ocr_bitmap_gray(
                orig_arr,
                iw,
                ih,
                max_width,
                enhance_font,
                low_spec_mode,
                SoftwareBitmap,
                BitmapPixelFormat,
                BitmapAlphaMode,
                BitmapBufferAccessMode,
            )
        except Exception:
            # Safe BGRA8 fallback if GRAY8/lock_buffer is unavailable on a host build
            work_arr, work_w, work_h = _preprocess_windows_ocr_bgra(
                orig_arr, iw, ih, max_width, enhance_font, low_spec_mode
            )
            flat = work_arr.reshape(-1)
            winrt_buf = WinRTBuffer(flat.nbytes)
            winrt_buf.length = flat.nbytes
            memoryview(winrt_buf)[:] = flat
            work_arr = None
            bitmap = SoftwareBitmap.create_copy_from_buffer(
                winrt_buf,
                BitmapPixelFormat.BGRA8,
                work_w,
                work_h,
                BitmapAlphaMode.IGNORE,
            )
            winrt_buf = None

        try:
            result = await self._engine.recognize_async(bitmap)
        finally:
            try:
                bitmap.close()
            except Exception:
                pass

        is_cjk = self._language_tag.lower().startswith(("ja", "zh", "ko"))
        sep = "" if is_cjk else " "
        scale_y = ih / work_h
        raw_lines: list[_RawLine] = []
        for line in result.lines:
            words = line.words
            if not words:
                continue
            parts: list[str] = []
            x0 = y0 = float("inf")
            x1 = y1 = 0.0
            for w in words:
                parts.append(w.text)
                rect = w.bounding_rect
                rx = rect.x
                ry = rect.y
                rx2 = rx + rect.width
                ry2 = ry + rect.height
                if rx < x0:
                    x0 = rx
                if ry < y0:
                    y0 = ry
                if rx2 > x1:
                    x1 = rx2
                if ry2 > y1:
                    y1 = ry2
            text = sep.join(parts).strip()
            if len(text) < min_text_length:
                continue
            bh = y1 - y0
            if filter_hud_noise and is_hud_or_noise_text(text, bh * scale_y, is_cjk):
                continue
            raw_lines.append(_RawLine(text=text, x=x0, y=y0, w=x1 - x0, h=bh))

        return _build_blocks(
            raw_lines,
            orig_arr,
            work_w,
            work_h,
            is_cjk,
            merge_lines,
            min_text_length,
            sample_colors=sample_colors,
        )


def _find_bundled_model(filename: str) -> Optional[str]:
    """Locate pre-bundled PP-OCRv5 ONNX model in frozen exe or dev site-packages."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "rapidocr_models" / filename)
        candidates.append(Path(meipass) / "rapidocr" / "models" / filename)
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "models" / filename)
    try:
        import rapidocr

        candidates.append(Path(rapidocr.__file__).resolve().parent / "models" / filename)
    except Exception:
        pass
    for p in candidates:
        if p.exists():
            return str(p)
    return None


def _compute_onnx_intra_threads(low_spec_mode: bool) -> int:
    """Adapt ONNX intra-op thread count to host CPU cores (never oversubscribe 2-4 core laptops)."""
    cpus, _ram_gb, _is_low_spec = get_system_profile()
    if low_spec_mode:
        return min(2, max(1, cpus // 2))
    return min(4, max(1, cpus // 2 if cpus <= 6 else 4))


def _optimize_rapid_engine(engine) -> None:
    """Eagerly load ONNX sessions and install float32 SIMD OpenCV preprocessors.

    Safe no-op fallback on any attribute change in future RapidOCR versions.
    """
    cv2 = _CV2 or _get_cv2()
    np = _NP or _get_np()

    det = engine._load_det_model() if hasattr(engine, "_load_det_model") else None
    rec = engine._load_rec_model() if hasattr(engine, "_load_rec_model") else None

    for comp in (det, rec):
        sess = getattr(comp, "session", None)
        if sess is not None and hasattr(sess, "get_input_names") and hasattr(sess, "get_output_names"):
            try:
                in_names = sess.get_input_names()
                out_names = sess.get_output_names()
                sess.get_input_names = lambda _n=in_names: _n
                sess.get_output_names = lambda _n=out_names: _n
            except Exception:
                pass

    if (
        det is not None
        and hasattr(det, "get_preprocess")
        and hasattr(det, "limit_side_len")
        and hasattr(det, "limit_type")
        and hasattr(det, "mean")
        and hasattr(det, "std")
    ):
        try:
            std_vals = [float(s) for s in det.std]
            mean_vals = [float(m) * 255.0 for m in det.mean]
            if (
                len(std_vals) == 3
                and len(mean_vals) == 3
                and std_vals[0] > 0.0
                and std_vals[0] == std_vals[1] == std_vals[2]
            ):
                limit_side = int(det.limit_side_len)
                limit_type = det.limit_type
                scale = 1.0 / (255.0 * std_vals[0])
                mean_tuple = (mean_vals[0], mean_vals[1], mean_vals[2])

                def _fast_det_preprocess(im):
                    h, w = im.shape[:2]
                    if limit_type == "max":
                        m = h if h > w else w
                        ratio = (limit_side / m) if m > limit_side else 1.0
                    else:
                        m = h if h < w else w
                        ratio = (limit_side / m) if m < limit_side else 1.0
                    rh = int(round((h * ratio) / 32.0) * 32)
                    rw = int(round((w * ratio) / 32.0) * 32)
                    if rw <= 0 or rh <= 0:
                        return None
                    resized = (
                        im
                        if (rw == w and rh == h)
                        else cv2.resize(im, (rw, rh), interpolation=cv2.INTER_LINEAR)
                    )
                    return cv2.dnn.blobFromImage(
                        resized,
                        scalefactor=scale,
                        mean=mean_tuple,
                        swapRB=False,
                        crop=False,
                    )

                det.get_preprocess = lambda _fn=_fast_det_preprocess: _fn
        except Exception:
            pass

    if rec is not None and hasattr(rec, "resize_norm_img") and hasattr(rec, "rec_image_shape"):
        try:
            img_c, img_h = int(rec.rec_image_shape[0]), int(rec.rec_image_shape[1])
            if img_c == 3 and img_h > 0:
                def _fast_rec_resize_norm(im, max_wh_ratio: float):
                    img_w = max(1, int(img_h * max_wh_ratio))
                    h, w = im.shape[:2]
                    if h <= 0 or w <= 0:
                        return np.zeros((3, img_h, img_w), dtype=np.float32)
                    rw = (img_h * w + h - 1) // h
                    if rw > img_w:
                        rw = img_w
                    elif rw < 1:
                        rw = 1
                    resized = cv2.resize(im, (rw, img_h), interpolation=cv2.INTER_LINEAR)
                    blob = cv2.dnn.blobFromImage(
                        resized,
                        scalefactor=1.0 / 127.5,
                        mean=(127.5, 127.5, 127.5),
                        swapRB=False,
                        crop=False,
                    )[0]
                    if rw == img_w:
                        return blob
                    pad = np.zeros((3, img_h, img_w), dtype=np.float32)
                    pad[:, :, :rw] = blob
                    return pad

                rec.resize_norm_img = _fast_rec_resize_norm
        except Exception:
            pass


class RapidOcrGameEngine:
    """Neural PP-OCRv5 ONNX engine built for stylized/pirate/fantasy/cursive game fonts."""

    def __init__(self, language_tag: str = "en-US") -> None:
        self._language_tag = language_tag
        self._limit_side = 960
        self._intra_threads = 0
        self._low_spec_mode = False
        self._engine = None
        self._lock = threading.Lock()

    @property
    def is_loaded(self) -> bool:
        return self._engine is not None

    def release(self) -> None:
        """Safely release the underlying ONNX Runtime session under lock."""
        with self._lock:
            self._engine = None

    @staticmethod
    def _lang_bucket(language_tag: str) -> str:
        low = language_tag.lower()
        if low.startswith("ja"):
            return "ja"
        if low.startswith("zh"):
            return "zh"
        if low.startswith("ko"):
            return "ko"
        return "latin"

    def _ensure_engine_locked(
        self, language_tag: str, max_width: int, low_spec_mode: bool = False
    ) -> None:
        bucket = self._lang_bucket(language_tag)
        target_side = 1280 if max_width == 0 else max(640, min(1280, int(max_width)))
        if low_spec_mode:
            target_side = min(target_side, 640)
        intra_threads = _compute_onnx_intra_threads(low_spec_mode)

        if (
            self._engine is not None
            and self._lang_bucket(self._language_tag) == bucket
            and self._limit_side == target_side
            and self._intra_threads == intra_threads
            and self._low_spec_mode == low_spec_mode
        ):
            return

        # Free previous session first so reloading never doubles peak RAM on 4-8 GB laptops
        if self._engine is not None:
            self._engine = None
            gc.collect()

        self._language_tag = language_tag
        self._limit_side = target_side
        self._intra_threads = intra_threads
        self._low_spec_mode = low_spec_mode
        logging.getLogger("RapidOCR").setLevel(logging.ERROR)

        from rapidocr import LangDet, LangRec, ModelType, OCRVersion, RapidOCR

        rec_lang_map = {
            "latin": LangRec.LATIN,
            "ja": LangRec.JAPAN,
            "zh": LangRec.CH,
            "ko": LangRec.KOREAN,
        }
        params: dict = {
            "Det.ocr_version": OCRVersion.PPOCRV5,
            "Det.lang_type": LangDet.CH,
            "Det.model_type": ModelType.MOBILE,
            "Det.limit_type": "max",
            "Det.limit_side_len": target_side,
            "Det.unclip_ratio": 1.25,
            "Rec.ocr_version": OCRVersion.PPOCRV5,
            "Rec.lang_type": rec_lang_map[bucket],
            "Rec.model_type": ModelType.MOBILE,
            # Batch=1 + 128px min width floor avoids SVTR width-padding blowup on mixed-length lines
            "Rec.rec_batch_num": 1,
            "Rec.rec_img_shape": [3, 48, 128],
            "Global.use_cls": False,
            "Global.use_preprocess_img": False,
            "Global.log_level": "error",
            "EngineConfig.onnxruntime.intra_op_num_threads": intra_threads,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            # Arena (with kSameAsRequested) avoids per-layer malloc/free on normal PCs; off on low-spec
            "EngineConfig.onnxruntime.enable_cpu_mem_arena": not low_spec_mode,
        }

        det_path = _find_bundled_model("ch_PP-OCRv5_det_mobile.onnx")
        if det_path:
            params["Det.model_path"] = det_path
        if bucket == "latin":
            rec_path = _find_bundled_model("latin_PP-OCRv5_rec_mobile.onnx")
            if rec_path:
                params["Rec.model_path"] = rec_path

        engine = RapidOCR(params=params)
        _optimize_rapid_engine(engine)
        self._engine = engine

    def _ensure_engine(
        self, language_tag: str, max_width: int, low_spec_mode: bool = False
    ) -> None:
        with self._lock:
            self._ensure_engine_locked(language_tag, max_width, low_spec_mode=low_spec_mode)

    def _recognize_sync(
        self,
        bgra: bytes | bytearray,
        iw: int,
        ih: int,
        language_tag: str,
        merge_lines: bool,
        min_text_length: int,
        max_width: int,
        filter_hud_noise: bool,
        min_confidence: float,
        low_spec_mode: bool = False,
        sample_colors: bool = True,
    ) -> list[OcrBlock]:
        if iw <= 0 or ih <= 0:
            return []
        expected_bytes = iw * ih * 4
        if len(bgra) < expected_bytes:
            return []

        np = _NP or _get_np()
        cv2 = _CV2 or _get_cv2()
        bgra_arr = np.frombuffer(bgra, dtype=np.uint8, count=expected_bytes).reshape((ih, iw, 4))

        with self._lock:
            self._ensure_engine_locked(language_tag, max_width, low_spec_mode=low_spec_mode)
            if self._engine is None:
                return []

            work_arr = bgra_arr
            work_w, work_h = iw, ih
            max_dim = iw if iw > ih else ih
            if max_dim > self._limit_side:
                scale = self._limit_side / max_dim
                work_w = max(16, int(round(iw * scale)))
                work_h = max(16, int(round(ih * scale)))
                work_arr = cv2.resize(bgra_arr, (work_w, work_h), interpolation=cv2.INTER_LINEAR)

            # SIMD-accelerated OpenCV BGRA -> BGR conversion on compact frame
            bgr = cv2.cvtColor(work_arr, cv2.COLOR_BGRA2BGR)
            work_arr = None
            out = self._engine(bgr)
            bgr = None

        if out is None or out.boxes is None or not out.txts:
            return []

        is_cjk = self._lang_bucket(language_tag) in ("ja", "zh", "ko")
        f_work_w = float(work_w)
        f_work_h = float(work_h)
        scale_y = ih / work_h
        boxes_list = out.boxes.tolist() if hasattr(out.boxes, "tolist") else out.boxes
        raw_lines: list[_RawLine] = []
        for box, txt, score in zip(boxes_list, out.txts, out.scores):
            if float(score) < min_confidence:
                continue
            text = str(txt).strip()
            if len(text) < min_text_length:
                continue
            p0, p1, p2, p3 = box[0], box[1], box[2], box[3]
            x0 = min(p0[0], p1[0], p2[0], p3[0])
            x1 = max(p0[0], p1[0], p2[0], p3[0])
            y0 = min(p0[1], p1[1], p2[1], p3[1])
            y1 = max(p0[1], p1[1], p2[1], p3[1])
            if x0 < 0.0:
                x0 = 0.0
            if x1 > f_work_w:
                x1 = f_work_w
            if y0 < 0.0:
                y0 = 0.0
            if y1 > f_work_h:
                y1 = f_work_h
            bw, bh = x1 - x0, y1 - y0
            if bw <= 2.0 or bh <= 2.0:
                continue
            if filter_hud_noise and is_hud_or_noise_text(text, bh * scale_y, is_cjk):
                continue
            raw_lines.append(_RawLine(text=text, x=x0, y=y0, w=bw, h=bh))

        return _build_blocks(
            raw_lines,
            bgra_arr,
            work_w,
            work_h,
            is_cjk,
            merge_lines,
            min_text_length,
            sample_colors=sample_colors,
        )

    async def recognize_bgra_async(
        self,
        bgra: bytes | bytearray,
        iw: int,
        ih: int,
        language_tag: str = "en-US",
        merge_lines: bool = True,
        min_text_length: int = 2,
        max_width: int = 1280,
        filter_hud_noise: bool = True,
        min_confidence: float = 0.55,
        low_spec_mode: bool = False,
        sample_colors: bool = True,
    ) -> list[OcrBlock]:
        return await asyncio.to_thread(
            self._recognize_sync,
            bgra,
            iw,
            ih,
            language_tag,
            merge_lines,
            min_text_length,
            max_width,
            filter_hud_noise,
            min_confidence,
            low_spec_mode,
            sample_colors,
        )


_SHARED_RAPID_LOCK = threading.Lock()
_SHARED_RAPID_ENGINE: Optional[RapidOcrGameEngine] = None


def _get_shared_rapid(language_tag: str) -> RapidOcrGameEngine:
    """Reuse loaded PP-OCRv5 ONNX session across Start/Stop and one-shot cycles (~0 ms restart)."""
    global _SHARED_RAPID_ENGINE
    with _SHARED_RAPID_LOCK:
        if _SHARED_RAPID_ENGINE is None:
            _SHARED_RAPID_ENGINE = RapidOcrGameEngine(language_tag)
        return _SHARED_RAPID_ENGINE


def release_shared_rapid_engine() -> None:
    """Safely free the shared RapidOCR ONNX session and run GC to reclaim ~120-180 MB RAM."""
    global _SHARED_RAPID_ENGINE
    with _SHARED_RAPID_LOCK:
        engine = _SHARED_RAPID_ENGINE
        _SHARED_RAPID_ENGINE = None
    if engine is not None:
        engine.release()
        engine = None
    gc.collect()


class UnifiedOcrEngine:
    """Lazy-initialized facade supporting PP-OCRv5, Windows OCR Enhanced, and Windows OCR Fast."""

    def __init__(self, language_tag: str = "en-US") -> None:
        self._default_lang = language_tag
        self._win: Optional[WindowsOcrEngine] = None

    def _get_win(self, language_tag: str) -> WindowsOcrEngine:
        if self._win is None:
            self._win = WindowsOcrEngine(language_tag)
        else:
            self._win.set_language(language_tag)
        return self._win

    def _get_rapid(self, language_tag: str) -> RapidOcrGameEngine:
        return _get_shared_rapid(language_tag)

    def is_rapid_ready(self) -> bool:
        engine = _SHARED_RAPID_ENGINE
        return engine is not None and engine.is_loaded

    def release_rapid_engine(self) -> None:
        """Free shared RapidOCR ONNX session to reclaim RAM when switching engines or stopping."""
        release_shared_rapid_engine()

    async def warmup_async(self, config: AppConfig) -> None:
        """Pre-load ONNX or WinRT OCR session on worker startup so first subtitle has zero init lag."""
        low_spec = bool(getattr(config, "low_spec_mode", False))
        try:
            if config.ocr_engine == "rapidocr":
                rapid = self._get_rapid(config.ocr_language)
                await asyncio.to_thread(
                    rapid._ensure_engine,
                    config.ocr_language,
                    config.ocr_max_width,
                    low_spec,
                )
            else:
                self._get_win(config.ocr_language)
        except Exception:
            pass

    async def recognize_bgra_async(
        self,
        bgra: bytes | bytearray,
        iw: int,
        ih: int,
        config: AppConfig,
    ) -> list[OcrBlock]:
        low_spec = bool(getattr(config, "low_spec_mode", False))
        sample_colors = bool(getattr(config, "adaptive_bg", True))
        if config.ocr_engine == "rapidocr":
            try:
                return await self._get_rapid(config.ocr_language).recognize_bgra_async(
                    bgra,
                    iw,
                    ih,
                    language_tag=config.ocr_language,
                    merge_lines=config.merge_lines,
                    min_text_length=config.min_text_length,
                    max_width=config.ocr_max_width,
                    filter_hud_noise=config.filter_hud_noise,
                    min_confidence=config.ocr_min_confidence,
                    low_spec_mode=low_spec,
                    sample_colors=sample_colors,
                )
            except Exception:
                pass

        return await self._get_win(config.ocr_language).recognize_bgra_async(
            bgra,
            iw,
            ih,
            merge_lines=config.merge_lines,
            min_text_length=config.min_text_length,
            max_width=config.ocr_max_width,
            filter_hud_noise=config.filter_hud_noise,
            enhance_font=(config.ocr_engine == "windows_enhanced"),
            low_spec_mode=low_spec,
            sample_colors=sample_colors,
        )
