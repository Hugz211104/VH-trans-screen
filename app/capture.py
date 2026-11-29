from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    import mss
    import numpy as np

_NP = None


def _get_np():
    """Lazy-import NumPy once on first capture diff so GUI cold startup stays lightweight."""
    global _NP
    if _NP is None:
        import numpy as np

        _NP = np
    return _NP


@dataclass(slots=True)
class RawFrame:
    """Zero-copy raw BGRA frame from mss for ultra-fast OCR and diffing."""

    bgra: bytes | bytearray
    width: int
    height: int


def apply_window_crop_preset(
    rect: tuple[int, int, int, int], preset: str
) -> tuple[int, int, int, int]:
    """Crop a window client rect before BitBlt so capture & OCR only touch dialogue zones."""
    x, y, w, h = rect
    if preset == "bottom":
        ch = max(40, int(h * 0.38))
        return (x, y + (h - ch), w, ch)
    if preset == "center_bottom":
        cw = max(80, int(w * 0.76))
        ch = max(40, int(h * 0.44))
        return (x + (w - cw) // 2, y + (h - ch), cw, ch)
    return rect


class ScreenCapturer:
    """Cropped ROI physical-pixel screen capturer with <0.15ms zero-alloc 3D-resistant Text-Mask Diff."""

    def __init__(self) -> None:
        self._sct: Optional[mss.MSS] = None
        self._monitor_rect: Optional[tuple[int, int, int, int]] = None
        self._monitor_dict: Optional[dict[str, int]] = None
        self._last_thumb: Optional[np.ndarray] = None
        self._thumb_diff_buf: Optional[np.ndarray] = None
        self._last_mask: Optional[np.ndarray] = None
        self._last_mask_dil: Optional[np.ndarray] = None
        self._last_rect: Optional[tuple[int, int, int, int]] = None
        self._last_mode: Optional[bool] = None
        # Pre-allocated contiguous scratch buffers reused across steady-state frames
        self._scratch_g_shape: Optional[tuple[int, int]] = None
        self._g_pack: Optional[tuple] = None
        self._prev_g_pack: Optional[tuple] = None
        self._has_prev_g: bool = False
        self._prev_g_threshold: float = -1.0
        self._g_buf: Optional[np.ndarray] = None
        self._tmp_u8_a: Optional[np.ndarray] = None
        self._tmp_bool_a: Optional[np.ndarray] = None
        self._tmp_bool_b: Optional[np.ndarray] = None
        self._mask_curr_full: Optional[np.ndarray] = None
        self._last_mask_full: Optional[np.ndarray] = None
        self._mask_curr: Optional[np.ndarray] = None
        self._dil_h: Optional[np.ndarray] = None
        self._dil_h_full: Optional[np.ndarray] = None
        self._curr_dil_full: Optional[np.ndarray] = None
        self._last_mask_dil_full: Optional[np.ndarray] = None
        self._curr_dil: Optional[np.ndarray] = None
        self._diff_tmp_full: Optional[np.ndarray] = None
        self._diff_tmp: Optional[np.ndarray] = None

    def _ensure_sct(self) -> mss.MSS:
        if self._sct is None:
            import mss

            cls = getattr(mss, "MSS", mss.mss)
            self._sct = cls()
        return self._sct

    def close(self) -> None:
        if self._sct is not None:
            try:
                self._sct.close()
            except Exception:
                pass
            self._sct = None
        self._monitor_rect = None
        self._monitor_dict = None
        self.reset_diff()

    def reset_diff(self) -> None:
        self._last_thumb = None
        self._thumb_diff_buf = None
        self._last_mask = None
        self._last_mask_dil = None
        self._last_rect = None
        self._last_mode = None
        self._scratch_g_shape = None
        self._g_pack = None
        self._prev_g_pack = None
        self._has_prev_g = False
        self._prev_g_threshold = -1.0
        self._g_buf = None
        self._tmp_u8_a = None
        self._tmp_bool_a = None
        self._tmp_bool_b = None
        self._mask_curr_full = None
        self._last_mask_full = None
        self._mask_curr = None
        self._dil_h = None
        self._dil_h_full = None
        self._curr_dil_full = None
        self._last_mask_dil_full = None
        self._curr_dil = None
        self._diff_tmp_full = None
        self._diff_tmp = None

    @staticmethod
    def _make_g_pack(np, gh: int, gw: int) -> tuple:
        g = np.empty((gh, gw), dtype=np.uint8)
        gf = g.ravel()
        return (
            g,
            gf,
            gf[gw:-gw],
            gf[: -2 * gw],
            gf[2 * gw :],
            gf[gw - 1 : -gw - 1],
            gf[gw + 1 : -gw + 1],
        )

    def _ensure_mask_scratch(self, gh: int, gw: int) -> None:
        shape = (gh, gw)
        if self._scratch_g_shape == shape:
            return
        np = _get_np()
        self._scratch_g_shape = shape
        mh, mw = gh - 2, gw - 2
        n_mid = mh * gw
        self._g_pack = self._make_g_pack(np, gh, gw)
        self._prev_g_pack = self._make_g_pack(np, gh, gw)
        self._has_prev_g = False
        self._prev_g_threshold = -1.0
        self._g_buf = self._g_pack[0]
        self._tmp_u8_a = np.empty(n_mid, dtype=np.uint8)
        self._tmp_bool_a = np.empty(n_mid, dtype=np.bool_)
        self._tmp_bool_b = np.empty(n_mid, dtype=np.bool_)
        self._mask_curr_full = np.empty((mh, gw), dtype=np.bool_)
        self._last_mask_full = None
        self._mask_curr = self._mask_curr_full[:, 1:-1]
        self._last_mask = None
        self._last_mask_dil = None
        self._last_mask_dil_full = None
        if mh >= 3 and mw >= 3:
            self._dil_h = np.empty((mh, mw - 2), dtype=np.bool_)
            self._dil_h_full = np.empty((mh, gw), dtype=np.bool_)
            self._curr_dil_full = np.empty((mh - 2, gw), dtype=np.bool_)
            self._curr_dil = self._curr_dil_full[:, 2:-2]
            self._diff_tmp_full = np.empty((mh - 2, gw), dtype=np.bool_)
            self._diff_tmp = self._diff_tmp_full[:, 2:-2]
        else:
            self._dil_h = None
            self._dil_h_full = None
            self._curr_dil_full = None
            self._curr_dil = None
            self._diff_tmp_full = None
            self._diff_tmp = None

    def grab_raw(self, rect: tuple[int, int, int, int]) -> Optional[RawFrame]:
        """Capture ONLY the cropped ROI physical rect (never full screen) directly as BGRA buffer."""
        x, y, w, h = rect
        iw, ih = int(w), int(h)
        if iw <= 2 or ih <= 2:
            return None
        sct = self._sct
        if sct is None:
            sct = self._ensure_sct()
        ix, iy = int(x), int(y)
        norm_rect = (ix, iy, iw, ih)
        if self._monitor_rect != norm_rect or self._monitor_dict is None:
            self._monitor_rect = norm_rect
            self._monitor_dict = {"left": ix, "top": iy, "width": iw, "height": ih}
        try:
            raw = sct.grab(self._monitor_dict)
        except Exception:
            # Reset GDI DC handle on UAC / resolution switch / fullscreen transition so next tick recovers
            self.close()
            return None
        # Use mss's per-grab owned bytearray directly (raw.raw) to avoid a redundant 4-8 MB bytes() copy
        raw_buf = getattr(raw, "raw", None)
        if isinstance(raw_buf, (bytes, bytearray)):
            bgra: bytes | bytearray = raw_buf
        else:
            bgra = raw.bgra if isinstance(raw.bgra, (bytes, bytearray)) else bytes(raw.bgra)
        return RawFrame(bgra=bgra, width=raw.width, height=raw.height)

    @staticmethod
    def _extract_text_mask(arr: np.ndarray) -> np.ndarray:
        """Build 1/4-scale binary text-stroke mask (<0.2ms), invariant to moving 3D backgrounds."""
        np = _NP or _get_np()
        h, w = arr.shape[:2]
        if h <= 0 or w <= 0:
            return np.empty((0, 0), dtype=np.bool_)
        sy = 4 if h >= 120 else (2 if h >= 40 else 1)
        sx = 4 if w >= 240 else (2 if w >= 80 else 1)
        # Copy strided green channel once into contiguous L2-resident buffer for single-pass 1D SIMD
        g = np.ascontiguousarray(arr[::sy, ::sx, 1])
        gh, gw = g.shape
        if gh < 3 or gw < 3:
            return g >= 180
        gf = g.ravel()
        c = gf[gw:-gw]
        up, dn = gf[: -2 * gw], gf[2 * gw :]
        lt, rt = gf[gw - 1 : -gw - 1], gf[gw + 1 : -gw + 1]

        # Light subtitles on dark/3D bg (ignores smooth bright sky/sun glare and dark ocean waves)
        nbr = np.minimum(up, dn)
        np.minimum(nbr, lt, out=nbr)
        np.minimum(nbr, rt, out=nbr)
        mask = c >= 178
        tmp_b = nbr <= 142
        np.logical_and(mask, tmp_b, out=mask)

        # Dark ink on bright parchment/UI panels (ignores moving dark shadows over 3D ocean)
        np.maximum(up, dn, out=nbr)
        np.maximum(nbr, lt, out=nbr)
        np.maximum(nbr, rt, out=nbr)
        dark = c <= 82
        np.greater_equal(nbr, 148, out=tmp_b)
        np.logical_and(dark, tmp_b, out=dark)
        np.logical_or(mask, dark, out=mask)
        return mask.reshape((gh - 2, gw))[:, 1:-1]

    def _compute_text_mask_from_g_pack(self, np) -> np.ndarray:
        """Run 1D contiguous SIMD text-stroke extraction on current self._g_pack into self._mask_curr_full."""
        g_pack = self._g_pack
        tmp_a = self._tmp_u8_a
        bool_a = self._tmp_bool_a
        bool_b = self._tmp_bool_b
        mask_full = self._mask_curr_full
        assert (
            g_pack is not None
            and tmp_a is not None
            and bool_a is not None
            and bool_b is not None
            and mask_full is not None
        )
        _, _, c, up, dn, lt, rt = g_pack
        mask_flat = mask_full.ravel()

        # Light subtitles on dark/3D bg
        np.minimum(up, dn, out=tmp_a)
        np.minimum(tmp_a, lt, out=tmp_a)
        np.minimum(tmp_a, rt, out=tmp_a)
        np.greater_equal(c, 178, out=mask_flat)
        np.less_equal(tmp_a, 142, out=bool_b)
        np.logical_and(mask_flat, bool_b, out=mask_flat)

        # Dark ink on bright parchment/UI panels
        np.maximum(up, dn, out=tmp_a)
        np.maximum(tmp_a, lt, out=tmp_a)
        np.maximum(tmp_a, rt, out=tmp_a)
        np.less_equal(c, 82, out=bool_a)
        np.greater_equal(tmp_a, 148, out=bool_b)
        np.logical_and(bool_a, bool_b, out=bool_a)

        np.logical_or(mask_flat, bool_a, out=mask_flat)
        return self._mask_curr  # type: ignore[return-value]

    def _extract_text_mask_into(self, arr: np.ndarray) -> Optional[np.ndarray]:
        """Zero-allocation buffered text-stroke mask into self._mask_curr; returns None for tiny rects."""
        np = _NP or _get_np()
        h, w = arr.shape[:2]
        sy = 4 if h >= 120 else (2 if h >= 40 else 1)
        sx = 4 if w >= 240 else (2 if w >= 80 else 1)
        g_view = arr[::sy, ::sx, 1]
        gh, gw = g_view.shape
        if gh < 3 or gw < 3:
            return None

        self._ensure_mask_scratch(gh, gw)
        assert self._g_pack is not None
        np.copyto(self._g_pack[0], g_view)
        return self._compute_text_mask_from_g_pack(np)

    def _dilate_3x3_into(self, src: np.ndarray, dst: np.ndarray) -> None:
        np = _NP or _get_np()
        dil_h = self._dil_h
        assert dil_h is not None
        np.logical_or(src[:, :-2], src[:, 1:-1], out=dil_h)
        np.logical_or(dil_h, src[:, 2:], out=dil_h)
        np.logical_or(dil_h[:-2, :], dil_h[1:-1, :], out=dst)
        np.logical_or(dst, dil_h[2:, :], out=dst)

    def _dilate_3x3_full_into(self, src_full: np.ndarray, dst_full: np.ndarray, np) -> None:
        """1D contiguous 3x3 dilation on padded (mh, gw) mask -> (mh-2, gw) dst (valid cols 2:-2)."""
        dil_h_full = self._dil_h_full
        assert dil_h_full is not None
        gw = src_full.shape[1]
        sf = src_full.ravel()
        dh = dil_h_full.ravel()
        df = dst_full.ravel()
        dh_inner = dh[1:-1]
        np.logical_or(sf[:-2], sf[1:-1], out=dh_inner)
        np.logical_or(dh_inner, sf[2:], out=dh_inner)
        np.logical_or(dh[: -2 * gw], dh[gw:-gw], out=df)
        np.logical_or(df, dh[2 * gw :], out=df)

    def has_changed(
        self,
        frame: RawFrame,
        rect: tuple[int, int, int, int],
        threshold: float = 1.6,
        use_text_mask: bool = True,
    ) -> bool:
        """Detect real text changes while ignoring 3D background motion (<0.15ms vectorized NumPy)."""
        iw, ih = frame.width, frame.height
        if iw <= 0 or ih <= 0:
            return False
        expected_bytes = iw * ih * 4
        if len(frame.bgra) < expected_bytes:
            return False

        np = _NP or _get_np()
        arr = np.frombuffer(frame.bgra, dtype=np.uint8, count=expected_bytes).reshape(
            (ih, iw, 4)
        )
        if self._last_mode != use_text_mask or self._last_rect != rect:
            self.reset_diff()
            self._last_mode = use_text_mask
            self._last_rect = rect

        if use_text_mask:
            sy = 4 if ih >= 120 else (2 if ih >= 40 else 1)
            sx = 4 if iw >= 240 else (2 if iw >= 80 else 1)
            g_view = arr[::sy, ::sx, 1]
            gh, gw = g_view.shape
            if gh < 3 or gw < 3:
                # Tiny rect fallback (< 3x3 subsampled): never crashes
                self._has_prev_g = False
                self._last_mask_full = None
                self._last_mask_dil_full = None
                tiny_mask = self._extract_text_mask(arr)
                if self._last_mask is None or self._last_mask.shape != tiny_mask.shape:
                    self._last_mask = tiny_mask
                    self._last_mask_dil = None
                    return True
                diff_px = int(np.count_nonzero(tiny_mask ^ self._last_mask))
                min_px = max(1, min(6, tiny_mask.size))
                if diff_px >= min_px:
                    self._last_mask = tiny_mask
                    return True
                return False

            self._ensure_mask_scratch(gh, gw)
            assert self._g_pack is not None and self._prev_g_pack is not None
            np.copyto(self._g_pack[0], g_view)

            # Fast path for identical consecutive frames: single C memcmp skips all mask & diff work.
            # Safe whenever current threshold >= previous frame's threshold (or previous frame committed).
            if (
                self._has_prev_g
                and threshold >= self._prev_g_threshold
                and np.array_equal(self._g_pack[0], self._prev_g_pack[0])
            ):
                return False

            mask = self._compute_text_mask_from_g_pack(np)
            mask_full = self._mask_curr_full
            assert mask_full is not None
            mh, mw = mask.shape
            min_px = max(6, int(mask.size * max(0.3, threshold) * 0.0003))

            if mh >= 3 and mw >= 3:
                curr_dil_full = self._curr_dil_full
                diff_full = self._diff_tmp_full
                assert curr_dil_full is not None and diff_full is not None

                if (
                    self._last_mask_full is None
                    or self._last_mask_full.shape != mask_full.shape
                    or self._last_mask_dil_full is None
                ):
                    self._dilate_3x3_full_into(mask_full, curr_dil_full, np)
                    self._last_mask_full = mask_full.copy()
                    self._last_mask = self._last_mask_full[:, 1:-1]
                    self._last_mask_dil_full = curr_dil_full.copy()
                    self._last_mask_dil = self._last_mask_dil_full[:, 2:-2]
                    self._g_pack, self._prev_g_pack = self._prev_g_pack, self._g_pack
                    self._g_buf = self._g_pack[0]
                    self._has_prev_g = True
                    self._prev_g_threshold = -1.0
                    return True

                m_mid_flat = mask_full[1:-1, :].ravel()
                p_mid_flat = self._last_mask_full[1:-1, :].ravel()
                prev_dil_flat = self._last_mask_dil_full.ravel()
                diff_flat = diff_full.ravel()

                # Single ufunc for (mask_inner & ~prev_dil): a > b on bool arrays
                np.greater(m_mid_flat, prev_dil_flat, out=diff_flat)
                diff_full[:, :2] = False
                diff_full[:, -2:] = False
                added = int(np.count_nonzero(diff_flat))

                if added >= min_px:
                    # Already exceeded threshold: skip removed check, only compute curr_dil for state swap
                    self._dilate_3x3_full_into(mask_full, curr_dil_full, np)
                    self._last_mask_full, self._mask_curr_full = self._mask_curr_full, self._last_mask_full
                    self._last_mask = self._last_mask_full[:, 1:-1]
                    self._mask_curr = self._mask_curr_full[:, 1:-1]
                    self._last_mask_dil_full, self._curr_dil_full = (
                        self._curr_dil_full,
                        self._last_mask_dil_full,
                    )
                    self._last_mask_dil = self._last_mask_dil_full[:, 2:-2]
                    self._curr_dil = self._curr_dil_full[:, 2:-2]
                    self._g_pack, self._prev_g_pack = self._prev_g_pack, self._g_pack
                    self._g_buf = self._g_pack[0]
                    self._has_prev_g = True
                    self._prev_g_threshold = -1.0
                    return True

                # Upper-bound check before dilation: since mask ⊆ curr_dil,
                # removed = count(prev & ~curr_dil) <= count(prev & ~mask).
                # Skips 3x3 dilation completely on almost all unchanged / animated-bg frames!
                np.greater(p_mid_flat, m_mid_flat, out=diff_flat)
                diff_full[:, :2] = False
                diff_full[:, -2:] = False
                raw_removed = int(np.count_nonzero(diff_flat))
                if added + raw_removed < min_px:
                    self._g_pack, self._prev_g_pack = self._prev_g_pack, self._g_pack
                    self._g_buf = self._g_pack[0]
                    self._has_prev_g = True
                    self._prev_g_threshold = threshold
                    return False

                # Only dilate current mask when raw removal could potentially exceed threshold
                self._dilate_3x3_full_into(mask_full, curr_dil_full, np)
                np.greater(p_mid_flat, curr_dil_full.ravel(), out=diff_flat)
                diff_full[:, :2] = False
                diff_full[:, -2:] = False
                removed = int(np.count_nonzero(diff_flat))
                if added + removed >= min_px:
                    self._last_mask_full, self._mask_curr_full = self._mask_curr_full, self._last_mask_full
                    self._last_mask = self._last_mask_full[:, 1:-1]
                    self._mask_curr = self._mask_curr_full[:, 1:-1]
                    self._last_mask_dil_full, self._curr_dil_full = (
                        self._curr_dil_full,
                        self._last_mask_dil_full,
                    )
                    self._last_mask_dil = self._last_mask_dil_full[:, 2:-2]
                    self._curr_dil = self._curr_dil_full[:, 2:-2]
                    self._g_pack, self._prev_g_pack = self._prev_g_pack, self._g_pack
                    self._g_buf = self._g_pack[0]
                    self._has_prev_g = True
                    self._prev_g_threshold = -1.0
                    return True

                self._g_pack, self._prev_g_pack = self._prev_g_pack, self._g_pack
                self._g_buf = self._g_pack[0]
                self._has_prev_g = True
                self._prev_g_threshold = threshold
                return False

            # Small mask path (mh < 3 or mw < 3, >= 1x1)
            if self._last_mask_full is None or self._last_mask_full.shape != mask_full.shape:
                self._last_mask_full = mask_full.copy()
                self._last_mask = self._last_mask_full[:, 1:-1]
                self._last_mask_dil = None
                self._last_mask_dil_full = None
                self._g_pack, self._prev_g_pack = self._prev_g_pack, self._g_pack
                self._g_buf = self._g_pack[0]
                self._has_prev_g = True
                self._prev_g_threshold = -1.0
                return True
            assert self._tmp_bool_a is not None
            xor_2d = self._tmp_bool_a.reshape(mask_full.shape)
            np.logical_xor(mask_full, self._last_mask_full, out=xor_2d)
            xor_2d[:, 0] = False
            xor_2d[:, -1] = False
            diff_px = int(np.count_nonzero(xor_2d))
            if diff_px >= min_px:
                self._last_mask_full, self._mask_curr_full = self._mask_curr_full, self._last_mask_full
                self._last_mask = self._last_mask_full[:, 1:-1]
                self._mask_curr = self._mask_curr_full[:, 1:-1]
                self._g_pack, self._prev_g_pack = self._prev_g_pack, self._g_pack
                self._g_buf = self._g_pack[0]
                self._has_prev_g = True
                self._prev_g_threshold = -1.0
                return True
            self._g_pack, self._prev_g_pack = self._prev_g_pack, self._g_pack
            self._g_buf = self._g_pack[0]
            self._has_prev_g = True
            self._prev_g_threshold = threshold
            return False

        sy = max(1, ih // 45)
        sx = max(1, iw // 80)
        thumb_u8 = arr[::sy, ::sx, 1]
        if self._last_thumb is None or self._last_thumb.shape != thumb_u8.shape:
            self._last_thumb = thumb_u8.astype(np.int16)
            self._thumb_diff_buf = np.empty_like(self._last_thumb)
            return True
        diff_buf = self._thumb_diff_buf
        if diff_buf is None or diff_buf.shape != thumb_u8.shape:
            diff_buf = np.empty_like(self._last_thumb)
            self._thumb_diff_buf = diff_buf
        np.subtract(thumb_u8, self._last_thumb, out=diff_buf, casting="unsafe")
        np.abs(diff_buf, out=diff_buf)
        mean_diff = float(diff_buf.mean())
        if mean_diff >= threshold:
            np.copyto(self._last_thumb, thumb_u8, casting="unsafe")
            return True
        return False
