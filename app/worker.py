from __future__ import annotations

import asyncio
import threading
import time
import traceback
from collections import OrderedDict
from dataclasses import replace
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Optional

from PyQt6.QtCore import QThread, pyqtSignal

from app.capture import apply_window_crop_preset
from app.config import APP_DIR, AppConfig
from app.translator import MultiApiTranslator, TranslationCache, is_short_ui_text
from app.win_utils import (
    find_window_by_title,
    get_foreground_window,
    get_window_client_rect_screen,
    is_window_minimized,
    is_window_valid,
)

if TYPE_CHECKING:
    from app.capture import RawFrame
    from app.ocr_engine import OcrBlock

try:
    from rapidfuzz import fuzz as _rf_fuzz
except Exception:
    _rf_fuzz = None  # type: ignore

_rf_ratio = getattr(_rf_fuzz, "ratio", None)
_SENTENCE_ENDINGS = (".", "?", "!", "…", "。", "？", "！", '"', "”", "'", ")")
_SESSION_REUSE_CAP = 96


def _normalize_text(text: str) -> str:
    return " ".join(text.strip().split())


def _text_similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    if _rf_ratio is not None:
        return _rf_ratio(a, b) / 100.0
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def _is_same_scene(
    new_texts: tuple[str, ...], old_texts: Optional[tuple[str, ...]], threshold: float = 0.91
) -> bool:
    """Fast C++ rapidfuzz check with exact length-bound & score_cutoff early exit."""
    if old_texts is None:
        return False
    if new_texts == old_texts:
        return True
    if len(new_texts) != len(old_texts):
        return False
    cutoff = threshold * 100.0
    rf_ratio = _rf_ratio
    for a, b in zip(new_texts, old_texts):
        if a == b:
            continue
        # Typewriter dialogue growing -> genuine change
        if len(a) > len(b) + 2:
            return False
        la, lb = a.lower(), b.lower()
        if la == lb:
            continue
        na, nb = len(la), len(lb)
        if not na or not nb:
            return False
        # Mathematical upper bound of Indel/SequenceMatcher ratio: 2*min / (na+nb)
        if (na if na < nb else nb) * 2 < threshold * (na + nb):
            return False
        if rf_ratio is not None:
            if cutoff > 0.0 and rf_ratio(la, lb, score_cutoff=cutoff) < cutoff:
                return False
        elif SequenceMatcher(None, la, lb, autojunk=False).ratio() < threshold:
            return False
    return True


def _is_typewriter_growing(
    new_texts: tuple[str, ...], prev_texts: Optional[tuple[str, ...]]
) -> bool:
    """True when dialogue is actively typing out (prefix growth without full scene switch)."""
    if not prev_texts or len(new_texts) != len(prev_texts):
        return False
    grew = False
    rf_ratio = _rf_ratio
    for a, b in zip(new_texts, prev_texts):
        if a == b:
            continue
        la, lb = a.lower().strip(), b.lower().strip()
        if la == lb:
            continue
        diff = len(la) - len(lb)
        if diff >= 2:
            # Allow 2-char fuzzy tail tolerance for OCR jitter at the typing cursor
            prefix = lb[:-2] if len(lb) > 4 else lb
            if prefix and la.startswith(prefix):
                grew = True
                continue
        elif diff == 1:
            # Catch 1-char typewriter steps (CJK glyphs, fast 60ms scans, slow RPG crawl)
            if lb and la.startswith(lb):
                grew = True
                continue
        elif -2 <= diff <= 0 and min(len(la), len(lb)) >= 4:
            # Tolerate minor 1-2 char OCR jitter on an otherwise static sibling block (e.g. speaker name)
            if rf_ratio is not None:
                if rf_ratio(la, lb, score_cutoff=91.0) >= 91.0:
                    continue
            elif SequenceMatcher(None, la, lb, autojunk=False).ratio() >= 0.91:
                continue
        return False
    return grew


def _ends_with_sentence_punct(texts: tuple[str, ...]) -> bool:
    for t in reversed(texts):
        s = t.strip()
        if s:
            return s.endswith(_SENTENCE_ENDINGS)
    return False


def _compute_poll_interval_ms(cfg: AppConfig, idle_seconds: float) -> float:
    """Compute effective capture poll interval (ms) with smooth adaptive idle backoff."""
    low_spec = bool(getattr(cfg, "low_spec_mode", False))
    base_ms = (
        max(float(cfg.scan_interval_ms), 140.0)
        if low_spec
        else max(15.0, float(cfg.scan_interval_ms))
    )
    if not getattr(cfg, "adaptive_idle_poll", True):
        return base_ms
    idle_target_ms = max(base_ms, 320.0 if low_spec else 220.0)
    if idle_seconds < 1.5:
        return base_ms
    if idle_seconds < 2.5:
        ratio = (idle_seconds - 1.5) / 1.0
        return base_ms + (idle_target_ms - base_ms) * ratio
    return idle_target_ms


class _LatestFrameSlot:
    """1-slot Drop-Oldest buffer: producer always overwrites stale frames so lag never queues up."""

    def __init__(self) -> None:
        self._item: Optional[tuple[tuple[int, int, int, int], RawFrame, float, float]] = None
        self._ready = asyncio.Event()
        self._closed = False

    @property
    def has_pending(self) -> bool:
        return self._item is not None

    def put(self, item: tuple[tuple[int, int, int, int], RawFrame, float, float]) -> None:
        self._item = item
        self._ready.set()

    def close(self) -> None:
        self._closed = True
        self._item = None
        self._ready.set()

    async def get(self) -> Optional[tuple[tuple[int, int, int, int], RawFrame, float, float]]:
        while True:
            if self._item is not None:
                item = self._item
                self._item = None
                self._ready.clear()
                return item
            if self._closed:
                return None
            await self._ready.wait()


class TranslationWorker(QThread):
    """Low-latency non-blocking pipeline:
    Cropped ROI Capture -> Text-Mask Diff -> 1-Slot Drop-Oldest -> OCR
    -> Smart Typewriter Trigger -> Incremental Block Reuse -> Preemptible Parallel Hybrid & Streaming Translation.
    """

    blocks_ready = pyqtSignal(object, object, int)
    overlay_geometry_changed = pyqtSignal(object, bool)
    status_changed = pyqtSignal(str)
    metrics_updated = pyqtSignal(int, int, int, int, str)
    # Per-stage profiler: capture_ms, diff_ms, ocr_ms, ttft_ms, total_tr_ms
    stage_profiled = pyqtSignal(float, float, int, int, int)
    error_occurred = pyqtSignal(str)

    def __init__(
        self,
        config: AppConfig,
        cache: TranslationCache,
        target_hwnd: Optional[int] = None,
        one_shot: bool = False,
    ) -> None:
        super().__init__()
        self._config = replace(config)
        self._cache = cache
        self._target_hwnd = target_hwnd
        self._one_shot = one_shot
        self._running = True
        self._force_rescan = True
        self._wake_seq = 0
        self._manual_rescan_seq = 0
        self._state_lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._wake_event: Optional[asyncio.Event] = None
        self._current_poll_ms: float = float(config.scan_interval_ms)

    def _signal_event_threadsafe(
        self, loop: Optional[asyncio.AbstractEventLoop], ev: Optional[asyncio.Event]
    ) -> None:
        if loop is None or ev is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(ev.set)
        except RuntimeError:
            # Event loop closed concurrently during QThread shutdown
            pass

    def update_config(self, config: AppConfig, target_hwnd: Optional[int] = None) -> None:
        with self._state_lock:
            self._config = replace(config)
            if target_hwnd is not None:
                self._target_hwnd = target_hwnd
            self._force_rescan = True
            self._wake_seq += 1
            loop = self._loop
            wake_event = self._wake_event
        self._signal_event_threadsafe(loop, wake_event)

    def trigger_rescan(self) -> None:
        with self._state_lock:
            self._force_rescan = True
            self._wake_seq += 1
            self._manual_rescan_seq += 1
            loop = self._loop
            wake_event = self._wake_event
        self._signal_event_threadsafe(loop, wake_event)

    def stop(self) -> None:
        with self._state_lock:
            self._running = False
            loop = self._loop
            stop_event = self._stop_event
            wake_event = self._wake_event
        self._signal_event_threadsafe(loop, stop_event)
        self._signal_event_threadsafe(loop, wake_event)

    def _resolve_capture_rect(
        self, cfg: Optional[AppConfig] = None
    ) -> tuple[Optional[tuple[int, int, int, int]], bool]:
        with self._state_lock:
            eff_cfg = cfg if cfg is not None else self._config
            hwnd = self._target_hwnd
            orig_hwnd = hwnd

        if eff_cfg.capture_mode == "region":
            x, y, w, h = eff_cfg.region
            return ((int(x), int(y), int(w), int(h)), True) if w > 10 and h > 10 else (None, False)

        if not hwnd or not is_window_valid(hwnd):
            hwnd = find_window_by_title(eff_cfg.target_window_title)
            with self._state_lock:
                if self._target_hwnd == orig_hwnd:
                    self._target_hwnd = hwnd

        if not hwnd or not is_window_valid(hwnd) or is_window_minimized(hwnd):
            return None, False

        rect = get_window_client_rect_screen(hwnd)
        if rect is None:
            return None, False

        rect = apply_window_crop_preset(rect, eff_cfg.window_crop_preset)
        if eff_cfg.only_when_focused and get_foreground_window() != hwnd:
            return rect, False
        return rect, True

    def run(self) -> None:
        try:
            asyncio.run(self._run_async())
        except Exception as exc:
            try:
                tb = traceback.format_exc()
                with (APP_DIR / "crash.log").open("a", encoding="utf-8") as fh:
                    fh.write(f"\n--- Worker error ({time.strftime('%Y-%m-%d %H:%M:%S')}) ---\n{tb}\n")
            except Exception:
                pass
            self.error_occurred.emit(f"Lỗi luồng dịch: {exc}")

    async def _run_async(self) -> None:
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()
        wake_event = asyncio.Event()
        with self._state_lock:
            self._loop = loop
            self._stop_event = stop_event
            self._wake_event = wake_event
            if not self._running:
                stop_event.set()
                wake_event.set()
                self._loop = None
                self._stop_event = None
                self._wake_event = None
                return

        from app.capture import ScreenCapturer
        from app.ocr_engine import UnifiedOcrEngine

        if getattr(self._config, "low_spec_mode", False):
            set_cap = getattr(self._cache, "set_max_entries", None)
            if callable(set_cap):
                set_cap(6000)

        capturer = ScreenCapturer()
        ocr = UnifiedOcrEngine(self._config.ocr_language)
        translator = MultiApiTranslator(self._cache)

        def _release_rapid_if_loaded() -> None:
            if not ocr.is_rapid_ready():
                return
            release_fn = getattr(ocr, "release_rapid_engine", None)
            if callable(release_fn):
                try:
                    release_fn()
                except Exception:
                    pass

        if self._config.ocr_engine != "rapidocr":
            _release_rapid_if_loaded()

        warmup_task: Optional[asyncio.Task] = None
        if not self._one_shot:
            # Pre-warm HTTP/2 TLS connections asynchronously while OCR initializes on first frame
            warmup_task = asyncio.create_task(translator.warmup_async(self._config))
        if self._config.ocr_engine == "rapidocr" and not ocr.is_rapid_ready():
            self.status_changed.emit("Đang nạp mô hình OCR đa font (chỉ 1 lần)...")

        slot = _LatestFrameSlot()
        scene_seq = 0
        active_translate_tasks: set[asyncio.Task] = set()
        debounce_task: Optional[asyncio.Task] = None

        # Incremental block reuse across partially unchanged scenes (bounded LRU, works even with use_cache=False)
        session_reuse: OrderedDict[str, str] = OrderedDict()
        session_reuse_key: Optional[tuple] = None
        last_scene_pairs: list[tuple[str, str]] = []

        def _reuse_cfg_key(cfg: AppConfig) -> tuple:
            return (
                cfg.provider,
                cfg.ocr_language,
                cfg.target_language,
                cfg.game_context,
                cfg.gemini_model if cfg.provider == "gemini" else "",
                cfg.openai_model if cfg.provider == "openai" else "",
                cfg.openai_base_url if cfg.provider == "openai" else "",
                cfg.tiered_routing,
            )

        def _sync_session_reuse(cfg: AppConfig) -> None:
            nonlocal session_reuse_key
            key = _reuse_cfg_key(cfg)
            if key != session_reuse_key:
                session_reuse.clear()
                last_scene_pairs.clear()
                session_reuse_key = key

        async def _shutdown_resources() -> None:
            capturer.close()
            aclose_ok = False
            try:
                await translator.aclose()
                aclose_ok = True
            except Exception:
                pass
            if not aclose_ok:
                save_fn = getattr(self._cache, "save", None)
                if callable(save_fn):
                    try:
                        save_fn(force=True)
                    except Exception:
                        pass
            if getattr(self._config, "low_spec_mode", False) or self._config.ocr_engine != "rapidocr":
                _release_rapid_if_loaded()
            with self._state_lock:
                self._loop = None
                self._stop_event = None
                self._wake_event = None

        async def _translate_scene(
            expected_seq: int,
            rect: tuple[int, int, int, int],
            blocks: list[OcrBlock],
            cfg: AppConfig,
            cap_ms: float,
            diff_ms: float,
            ocr_ms: int,
        ) -> None:
            if not self._running or expected_seq != scene_seq:
                return
            base_pre_ms = int(cap_ms + diff_ms) + ocr_ms
            n = len(blocks)
            norm_texts = [_normalize_text(b.text) for b in blocks]
            resolved: list[Optional[str]] = [None] * n
            unresolved_indices: list[int] = []
            has_reused_hit = False
            has_cache_hit = False
            fast_emitted = False

            try:
                _sync_session_reuse(cfg)
                if cfg.use_cache and session_reuse and len(self._cache) == 0:
                    session_reuse.clear()
                    last_scene_pairs.clear()

                # Phase 1: O(1) incremental reuse from recent blocks in this session
                if session_reuse:
                    for i, norm in enumerate(norm_texts):
                        if not norm:
                            resolved[i] = blocks[i].text
                            continue
                        hit = session_reuse.get(norm)
                        if hit is not None:
                            session_reuse.move_to_end(norm)
                            resolved[i] = hit
                            has_reused_hit = True
                        else:
                            unresolved_indices.append(i)
                else:
                    unresolved_indices = list(range(n))

                # Fuzzy fallback against immediately preceding scene when persistent cache is disabled
                if not cfg.use_cache and last_scene_pairs and unresolved_indices:
                    still_unresolved: list[int] = []
                    rf_ratio = _rf_ratio
                    for i in unresolved_indices:
                        norm = norm_texts[i]
                        nlen = len(norm)
                        matched_tr: Optional[str] = None
                        if nlen >= 8:
                            low = norm.lower()
                            for prev_norm, prev_tr in last_scene_pairs:
                                if abs(nlen - len(prev_norm)) > 2:
                                    continue
                                plow = prev_norm.lower()
                                if rf_ratio is not None:
                                    if rf_ratio(low, plow, score_cutoff=93.0) >= 93.0:
                                        matched_tr = prev_tr
                                        break
                                elif _text_similarity(low, plow) >= 0.93:
                                    matched_tr = prev_tr
                                    break
                        if matched_tr is not None:
                            resolved[i] = matched_tr
                            has_reused_hit = True
                        else:
                            still_unresolved.append(i)
                    unresolved_indices = still_unresolved

                # Phase 2: Single persistent 2-tier cache check for remaining unresolved blocks
                missing_unique: dict[str, list[int]] = {}
                if unresolved_indices:
                    unres_texts = [blocks[i].text for i in unresolved_indices]
                    cached_sub, missing_sub = translator.check_cache(unres_texts, cfg)
                    for sub_i, orig_i in enumerate(unresolved_indices):
                        tr = cached_sub[sub_i]
                        if tr is not None:
                            resolved[orig_i] = tr
                            orig_text = blocks[orig_i].text
                            if tr != orig_text or any(ch.isalpha() for ch in orig_text):
                                has_cache_hit = True
                    for norm_k, sub_idxs in missing_sub.items():
                        orig_idxs = [unresolved_indices[si] for si in sub_idxs]
                        missing_unique.setdefault(norm_k, []).extend(orig_idxs)

                missing_keys = list(missing_unique.keys())

                def _merge_missing(tr_list: list[str]) -> list[str]:
                    out = [r if r is not None else b.text for r, b in zip(resolved, blocks)]
                    for k, dst in zip(missing_keys, tr_list):
                        val = dst if dst else k
                        for orig_i in missing_unique[k]:
                            out[orig_i] = val
                    return out

                def _remember_scene(full_translated: list[str]) -> None:
                    if _reuse_cfg_key(cfg) != session_reuse_key:
                        return
                    pairs: list[tuple[str, str]] = []
                    for norm, tr in zip(norm_texts, full_translated):
                        if not norm or not tr:
                            continue
                        tr_norm = _normalize_text(tr)
                        # Never lock untranslated fallback strings into session_reuse
                        if not tr_norm or tr_norm == norm:
                            continue
                        session_reuse[norm] = tr
                        session_reuse.move_to_end(norm)
                        if len(session_reuse) > _SESSION_REUSE_CAP:
                            session_reuse.popitem(last=False)
                        pairs.append((norm, tr))
                    last_scene_pairs[:] = pairs

                # Fast path: 100% resolved from session reuse + persistent cache (0ms network)
                if not missing_keys:
                    if not self._running or expected_seq != scene_seq:
                        return
                    final_texts = [r or b.text for r, b in zip(resolved, blocks)]
                    for b, tr in zip(blocks, final_texts):
                        b.translated = tr
                    _remember_scene(final_texts)
                    self.blocks_ready.emit(rect, blocks, base_pre_ms)
                    self.stage_profiled.emit(cap_ms, diff_ms, ocr_ms, 0, 0)
                    self.metrics_updated.emit(ocr_ms, 0, base_pre_ms, len(self._cache), "Cache")
                    self.status_changed.emit(
                        f"Cache: {n} cụm — chụp {cap_ms:.1f}ms, OCR {ocr_ms}ms"
                    )
                    return

                # Phase 3: Instant pre-network emission for already-cached / reused blocks
                last_emitted_texts: Optional[list[str]] = None
                if has_reused_hit or has_cache_hit:
                    if not self._running or expected_seq != scene_seq:
                        return
                    partial_texts = [r if r is not None else b.text for r, b in zip(resolved, blocks)]
                    partial_blocks = [
                        replace(b, translated=tr) for b, tr in zip(blocks, partial_texts)
                    ]
                    last_emitted_texts = partial_texts
                    self.blocks_ready.emit(rect, partial_blocks, base_pre_ms)

                # Phase 4a: Google Translate free endpoint (translate ONLY missing_keys)
                if cfg.provider == "google_free":
                    t_tr = time.perf_counter()
                    translated_missing = await translator.translate_batch_async(missing_keys, cfg)
                    if not self._running or expected_seq != scene_seq:
                        return
                    tr_ms = int((time.perf_counter() - t_tr) * 1000)
                    full_translated = _merge_missing(translated_missing)
                    _remember_scene(full_translated)
                    if last_emitted_texts is None:
                        for b, tr in zip(blocks, full_translated):
                            b.translated = tr
                        final_blocks = blocks
                    else:
                        final_blocks = [
                            replace(b, translated=tr) for b, tr in zip(blocks, full_translated)
                        ]
                    total_ms = base_pre_ms + tr_ms
                    self.blocks_ready.emit(rect, final_blocks, total_ms)
                    self.stage_profiled.emit(cap_ms, diff_ms, ocr_ms, tr_ms, tr_ms)
                    self.metrics_updated.emit(ocr_ms, tr_ms, total_ms, len(self._cache), "HTTP/2")
                    self.status_changed.emit(
                        f"Đã dịch {n} cụm — OCR {ocr_ms}ms, dịch {tr_ms}ms"
                    )
                    return

                # Phase 4b: LLM providers (Gemini / OpenAI-compatible)
                # Check if Tiered Routing handles all uncached items on Tier-1 fast HTTP/2
                has_long_llm = (
                    not cfg.tiered_routing
                    or any(not is_short_ui_text(k) for k in missing_keys)
                )

                stream_ttft_reported = False
                first_stream_ttft = 0
                ai_stream_started = False
                last_partial_emit_t = 0.0
                partial_min_interval = (
                    0.070 if getattr(cfg, "low_spec_mode", False) else 0.040
                )

                def _on_partial(partial_missing: list[str], ttft_ms: int) -> None:
                    nonlocal stream_ttft_reported, first_stream_ttft, ai_stream_started, last_partial_emit_t, last_emitted_texts
                    if not self._running or expected_seq != scene_seq:
                        return
                    full_partial = _merge_missing(partial_missing)
                    if full_partial == last_emitted_texts:
                        return
                    now_t = time.perf_counter()
                    is_first_ttft = ttft_ms > 0 and not stream_ttft_reported
                    if (
                        last_partial_emit_t > 0.0
                        and not is_first_ttft
                        and (now_t - last_partial_emit_t) < partial_min_interval
                    ):
                        return
                    if ttft_ms > 0:
                        ai_stream_started = True
                    last_partial_emit_t = now_t
                    last_emitted_texts = full_partial
                    stream_blocks = [
                        replace(b, translated=tr) for b, tr in zip(blocks, full_partial)
                    ]
                    emit_ms = base_pre_ms + ttft_ms if ttft_ms > 0 else base_pre_ms
                    self.blocks_ready.emit(rect, stream_blocks, emit_ms)
                    if is_first_ttft:
                        stream_ttft_reported = True
                        first_stream_ttft = ttft_ms
                        self.stage_profiled.emit(cap_ms, diff_ms, ocr_ms, ttft_ms, ttft_ms)
                        self.metrics_updated.emit(
                            ocr_ms, ttft_ms, base_pre_ms + ttft_ms, len(self._cache), "Stream"
                        )

                def _emit_fast_preview(fast_tr: list[str], t_ref: float) -> None:
                    nonlocal fast_emitted, last_emitted_texts
                    fast_ms = int((time.perf_counter() - t_ref) * 1000)
                    full_fast = _merge_missing(fast_tr)
                    if full_fast == last_emitted_texts:
                        fast_emitted = True
                        return
                    last_emitted_texts = full_fast
                    preview_blocks = [
                        replace(b, translated=tr) for b, tr in zip(blocks, full_fast)
                    ]
                    total_fast = base_pre_ms + fast_ms
                    self.blocks_ready.emit(rect, preview_blocks, total_fast)
                    self.stage_profiled.emit(cap_ms, diff_ms, ocr_ms, fast_ms, fast_ms)
                    self.metrics_updated.emit(
                        ocr_ms, fast_ms, total_fast, len(self._cache), "Hybrid"
                    )
                    self.status_changed.emit(
                        f"Hiện nhanh {n} cụm ({fast_ms}ms), AI đang cập nhật..."
                    )
                    fast_emitted = True

                t_ai = time.perf_counter()
                on_partial_cb = _on_partial if cfg.stream_llm else None
                ai_last_ttft = 0
                ai_last_model = ""

                # Parallel Hybrid: fire ~45ms Google fast preview AND LLM simultaneously so AI TTFT never stalls
                if cfg.hybrid_fast_preview and has_long_llm:
                    fast_task = asyncio.create_task(
                        translator.translate_fast_google_async(missing_keys, cfg)
                    )
                    ai_task = asyncio.create_task(
                        translator.translate_batch_async(
                            missing_keys, cfg, on_partial=on_partial_cb
                        )
                    )
                    try:
                        done, _ = await asyncio.wait(
                            {fast_task, ai_task}, return_when=asyncio.FIRST_COMPLETED
                        )
                        if fast_task in done:
                            try:
                                fast_tr = fast_task.result()
                                ai_failed = (
                                    ai_task.done()
                                    and not ai_task.cancelled()
                                    and ai_task.exception() is not None
                                )
                                if (
                                    self._running
                                    and expected_seq == scene_seq
                                    and not ai_stream_started
                                    and (not ai_task.done() or ai_failed)
                                ):
                                    _emit_fast_preview(fast_tr, t_ai)
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                pass
                            translated_missing = await ai_task
                            ai_last_ttft = translator.last_ttft_ms
                            ai_last_model = translator.last_used_model
                        else:
                            ai_exc = ai_task.exception() if not ai_task.cancelled() else None
                            if ai_exc is not None:
                                # Salvage in-flight fast preview when AI fails early
                                try:
                                    fast_tr = await fast_task
                                    if self._running and expected_seq == scene_seq:
                                        _emit_fast_preview(fast_tr, t_ai)
                                except asyncio.CancelledError:
                                    raise
                                except Exception:
                                    pass
                                raise ai_exc
                            translated_missing = ai_task.result()
                            ai_last_ttft = translator.last_ttft_ms
                            ai_last_model = translator.last_used_model
                            if not fast_task.done():
                                fast_task.cancel()
                    finally:
                        sub_pending = [t for t in (fast_task, ai_task) if not t.done()]
                        for t in sub_pending:
                            t.cancel()
                        if sub_pending:
                            await asyncio.gather(*sub_pending, return_exceptions=True)
                        for t in (fast_task, ai_task):
                            if t.done() and not t.cancelled():
                                try:
                                    t.exception()
                                except Exception:
                                    pass
                else:
                    translated_missing = await translator.translate_batch_async(
                        missing_keys, cfg, on_partial=on_partial_cb
                    )
                    ai_last_ttft = translator.last_ttft_ms
                    ai_last_model = translator.last_used_model

                if not self._running or expected_seq != scene_seq:
                    return
                ai_ms = int((time.perf_counter() - t_ai) * 1000)
                ttft_ms = first_stream_ttft or ai_last_ttft or ai_ms
                full_translated = _merge_missing(translated_missing)
                _remember_scene(full_translated)
                final_blocks = [
                    replace(b, translated=tr) for b, tr in zip(blocks, full_translated)
                ]
                total_ms = base_pre_ms + ai_ms
                self.blocks_ready.emit(rect, final_blocks, total_ms)
                model_tag = ai_last_model or cfg.provider
                self.stage_profiled.emit(cap_ms, diff_ms, ocr_ms, ttft_ms, ai_ms)
                self.metrics_updated.emit(
                    ocr_ms, ai_ms, total_ms, len(self._cache), f"AI / {model_tag}"
                )
                if ttft_ms < ai_ms - 40:
                    self.status_changed.emit(
                        f"AI ({model_tag}): {n} cụm — TTFT {ttft_ms}ms / tổng {ai_ms}ms"
                    )
                else:
                    self.status_changed.emit(
                        f"AI ({model_tag}): {n} cụm — OCR {ocr_ms}ms, dịch {ai_ms}ms"
                    )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                if self._running and expected_seq == scene_seq:
                    if fast_emitted and cfg.provider != "google_free":
                        self.status_changed.emit(f"Giữ bản dịch nhanh (AI bận: {exc})")
                    else:
                        self.error_occurred.emit(f"Lỗi dịch ({cfg.provider}): {exc}")

        def _on_translate_task_done(task: asyncio.Task) -> None:
            active_translate_tasks.discard(task)
            if not task.cancelled():
                try:
                    task.exception()
                except Exception:
                    pass

        def _cancel_active_translation() -> bool:
            cancelled_any = False
            for t in list(active_translate_tasks):
                if not t.done():
                    t.cancel()
                    cancelled_any = True
            return cancelled_any

        def _dispatch_translation(
            rect: tuple[int, int, int, int],
            blocks: list[OcrBlock],
            cfg: AppConfig,
            cap_ms: float,
            diff_ms: float,
            ocr_ms: int,
        ) -> asyncio.Task:
            nonlocal scene_seq
            scene_seq += 1
            _cancel_active_translation()
            blocks_snap = [replace(b) for b in blocks]
            cfg_snap = replace(cfg)
            task = asyncio.create_task(
                _translate_scene(scene_seq, rect, blocks_snap, cfg_snap, cap_ms, diff_ms, ocr_ms)
            )
            active_translate_tasks.add(task)
            task.add_done_callback(_on_translate_task_done)
            return task

        # One-shot mode: capture 1 frame -> OCR -> translate -> done
        if self._one_shot:
            stop_waiter: Optional[asyncio.Task] = None
            try:
                if not self._running:
                    return
                with self._state_lock:
                    cfg = self._config
                rect, visible = self._resolve_capture_rect(cfg)
                self.overlay_geometry_changed.emit(rect, visible)
                if rect is None or not visible:
                    self.error_occurred.emit("Không tìm thấy cửa sổ game hoặc vùng chọn hợp lệ.")
                    return
                warmup_task = asyncio.create_task(translator.warmup_async(cfg))
                t_c = time.perf_counter()
                frame = capturer.grab_raw(rect)
                cap_ms = (time.perf_counter() - t_c) * 1000.0
                if frame is None or not self._running:
                    frame = None
                    return
                t_o = time.perf_counter()
                blocks = await ocr.recognize_bgra_async(frame.bgra, frame.width, frame.height, cfg)
                frame = None  # Drop ~8 MB BGRA buffer immediately after OCR
                ocr_ms = int((time.perf_counter() - t_o) * 1000)
                if not self._running:
                    return
                if not blocks:
                    self.blocks_ready.emit(rect, [], ocr_ms)
                    self.status_changed.emit("Không phát hiện chữ trong vùng chọn")
                    return
                task = _dispatch_translation(rect, blocks, cfg, cap_ms, 0.0, ocr_ms)
                stop_waiter = asyncio.create_task(stop_event.wait())
                done, _ = await asyncio.wait(
                    {task, stop_waiter}, return_when=asyncio.FIRST_COMPLETED
                )
                if task not in done:
                    task.cancel()
            finally:
                pending_oneshot = [
                    t
                    for t in (warmup_task, stop_waiter, *active_translate_tasks)
                    if t is not None and not t.done()
                ]
                for t in pending_oneshot:
                    t.cancel()
                if pending_oneshot:
                    await asyncio.gather(*pending_oneshot, return_exceptions=True)
                await _shutdown_resources()
            return

        # Continuous mode: decoupled producer (Drop-Oldest 1-slot) + consumer (OCR + Typewriter + Preemptible AI)
        async def _capture_loop() -> None:
            last_rect: Optional[tuple[int, int, int, int]] = None
            last_visible: Optional[bool] = None
            last_change_t = time.perf_counter()
            try:
                while self._running:
                    t0 = time.perf_counter()
                    with self._state_lock:
                        cfg = self._config
                        wake_seq = self._wake_seq

                    rect, visible = self._resolve_capture_rect(cfg)
                    if rect != last_rect or visible != last_visible:
                        self.overlay_geometry_changed.emit(rect, visible)
                        last_rect, last_visible = rect, visible
                        capturer.reset_diff()
                        last_change_t = t0

                    if rect is None or not visible:
                        self._current_poll_ms = 500.0
                        await self._sleep_ms(
                            500.0, wake_on_rescan=True, expected_wake_seq=wake_seq
                        )
                        continue

                    t_cap = time.perf_counter()
                    frame = capturer.grab_raw(rect)
                    cap_ms = (time.perf_counter() - t_cap) * 1000.0
                    if frame is None:
                        fallback_ms = 500.0 if getattr(cfg, "low_spec_mode", False) else 300.0
                        self._current_poll_ms = fallback_ms
                        await self._sleep_ms(
                            fallback_ms, wake_on_rescan=True, expected_wake_seq=wake_seq
                        )
                        continue

                    t_diff = time.perf_counter()
                    with self._state_lock:
                        forced = self._force_rescan
                        self._force_rescan = False
                        post_wake_seq = self._wake_seq
                    # Always seed/update capturer diff baseline even on forced scans so the next static frame skips OCR
                    diff_changed = capturer.has_changed(
                        frame,
                        rect,
                        threshold=cfg.change_threshold,
                        use_text_mask=cfg.text_mask_diff,
                    )
                    changed = forced or diff_changed
                    diff_ms = (time.perf_counter() - t_diff) * 1000.0
                    if changed:
                        last_change_t = time.perf_counter()
                        slot.put((rect, frame, cap_ms, diff_ms))
                    # Drop ~8 MB BGRA reference before sleeping so unchanged frames free RAM immediately
                    frame = None

                    now = time.perf_counter()
                    idle_s = now - last_change_t
                    poll_ms = _compute_poll_interval_ms(cfg, idle_s)
                    self._current_poll_ms = poll_ms
                    elapsed_ms = (now - t0) * 1000.0
                    remain_ms = max(5.0, poll_ms - elapsed_ms)
                    await self._sleep_ms(
                        remain_ms, wake_on_rescan=True, expected_wake_seq=post_wake_seq
                    )
            finally:
                slot.close()

        async def _process_loop() -> None:
            nonlocal scene_seq, debounce_task
            last_committed_sig: Optional[tuple[str, ...]] = None
            last_committed_rect: Optional[tuple[int, int, int, int]] = None
            last_seen_sig: Optional[tuple[str, ...]] = None
            last_handled_wake_seq = -1
            last_handled_manual_seq = 0
            applied_low_spec: Optional[bool] = None
            typewriter_started_at = 0.0
            empty_streak = 0

            def _cancel_debounce() -> None:
                nonlocal debounce_task
                if debounce_task is not None and not debounce_task.done():
                    debounce_task.cancel()
                    debounce_task = None

            while self._running:
                item = await slot.get()
                if item is None or not self._running:
                    item = None
                    break
                rect, frame, cap_ms, diff_ms = item
                item = None  # Drop tuple reference holding BGRA frame immediately
                with self._state_lock:
                    cfg = self._config
                    cur_wake_seq = self._wake_seq
                    cur_manual_seq = self._manual_rescan_seq

                is_forced = cur_wake_seq != last_handled_wake_seq
                is_manual_rescan = cur_manual_seq != last_handled_manual_seq
                last_handled_wake_seq = cur_wake_seq
                last_handled_manual_seq = cur_manual_seq

                low_spec = bool(getattr(cfg, "low_spec_mode", False))
                if low_spec != applied_low_spec:
                    set_cap = getattr(self._cache, "set_max_entries", None)
                    if callable(set_cap):
                        set_cap(6000 if low_spec else 12000)
                    applied_low_spec = low_spec

                if cfg.ocr_engine != "rapidocr":
                    _release_rapid_if_loaded()

                t_ocr = time.perf_counter()
                try:
                    blocks = await ocr.recognize_bgra_async(
                        frame.bgra, frame.width, frame.height, cfg
                    )
                except Exception as exc:
                    frame = None
                    self.error_occurred.emit(f"Lỗi OCR: {exc}")
                    await self._sleep_ms(250.0)
                    continue
                frame = None  # Drop ~8 MB BGRA buffer immediately after OCR
                if not self._running:
                    break
                ocr_ms = int((time.perf_counter() - t_ocr) * 1000)

                texts_sig = tuple(b.text for b in blocks)
                if (
                    not is_forced
                    and rect == last_committed_rect
                    and _is_same_scene(texts_sig, last_committed_sig)
                ):
                    _cancel_debounce()
                    typewriter_started_at = 0.0
                    last_seen_sig = texts_sig
                    continue

                if not blocks:
                    empty_streak += 1
                    # 2 consecutive empty frames required to clear subtitles (anti-blink hysteresis)
                    if not is_forced and last_committed_sig and empty_streak < 2:
                        continue
                    _cancel_debounce()
                    _cancel_active_translation()
                    scene_seq += 1
                    last_committed_sig = ()
                    last_committed_rect = rect
                    last_seen_sig = ()
                    typewriter_started_at = 0.0
                    total_ms = int(cap_ms + diff_ms) + ocr_ms
                    self.blocks_ready.emit(rect, [], total_ms)
                    self.stage_profiled.emit(cap_ms, diff_ms, ocr_ms, 0, 0)
                    self.metrics_updated.emit(ocr_ms, 0, total_ms, len(self._cache), "Chờ chữ")
                    self.status_changed.emit("Đang quét (không thấy chữ)")
                    continue

                empty_streak = 0
                if is_manual_rescan and not cfg.use_cache:
                    session_reuse.clear()
                    last_scene_pairs.clear()

                now = time.perf_counter()

                # Smart Typewriter Trigger:
                # - Forced rescan / sentence-ending punct / full session hit -> fire immediately (0ms wait)
                # - Actively growing mid-sentence -> poll-adaptive debounce (85-150ms), strictly capped at 360ms
                # - Full new scene / menu -> fire immediately + preemptively cancel stale request
                growing = (not is_forced) and _is_typewriter_growing(texts_sig, last_seen_sig)
                last_seen_sig = texts_sig

                if growing and not _ends_with_sentence_punct(texts_sig):
                    all_reused = (
                        _reuse_cfg_key(cfg) == session_reuse_key
                        and bool(session_reuse)
                        and all(
                            (not norm or norm in session_reuse)
                            for norm in (_normalize_text(t) for t in texts_sig)
                        )
                    )
                    if not all_reused:
                        if typewriter_started_at == 0.0:
                            typewriter_started_at = now
                        elapsed_tw = now - typewriter_started_at
                        max_tw_s = 0.36
                        if elapsed_tw < max_tw_s:
                            # Preempt any still-running translation for an earlier incomplete prefix;
                            # if that prior scene never finished, clear last_committed_sig so a flicker back still emits
                            if _cancel_active_translation():
                                last_committed_sig = None
                                last_committed_rect = None
                            scene_seq += 1
                            _cancel_debounce()
                            base_poll = max(15.0, float(cfg.scan_interval_ms))
                            debounce_ms = min(150.0, max(85.0, base_poll + 20.0))
                            wait_ms = min(debounce_ms, max(15.0, (max_tw_s - elapsed_tw) * 1000.0))
                            async def _debounced_fire(
                                sleep_target_ms: float = wait_ms,
                                d_rect: tuple[int, int, int, int] = rect,
                                d_blocks: list[OcrBlock] = blocks,
                                d_cfg: AppConfig = replace(cfg),
                                d_sig: tuple[str, ...] = texts_sig,
                                d_cap: float = cap_ms,
                                d_diff: float = diff_ms,
                                d_ocr: int = ocr_ms,
                            ) -> None:
                                nonlocal last_committed_sig, last_committed_rect, typewriter_started_at
                                try:
                                    await self._sleep_ms(sleep_target_ms)
                                    if not self._running:
                                        return
                                    last_committed_sig = d_sig
                                    last_committed_rect = d_rect
                                    typewriter_started_at = 0.0
                                    _dispatch_translation(
                                        d_rect,
                                        d_blocks,
                                        d_cfg,
                                        d_cap,
                                        d_diff,
                                        d_ocr,
                                    )
                                except asyncio.CancelledError:
                                    return

                            debounce_task = asyncio.create_task(_debounced_fire())
                            continue

                _cancel_debounce()
                typewriter_started_at = 0.0
                last_committed_sig = texts_sig
                last_committed_rect = rect
                _dispatch_translation(rect, blocks, cfg, cap_ms, diff_ms, ocr_ms)

        cap_task = asyncio.create_task(_capture_loop())
        proc_task = asyncio.create_task(_process_loop())
        try:
            await asyncio.gather(cap_task, proc_task)
        finally:
            slot.close()
            pending = [
                t
                for t in (
                    cap_task,
                    proc_task,
                    debounce_task,
                    warmup_task,
                    *active_translate_tasks,
                )
                if t is not None and not t.done()
            ]
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await _shutdown_resources()

    async def _sleep_ms(
        self,
        duration_ms: float,
        wake_on_rescan: bool = False,
        expected_wake_seq: Optional[int] = None,
    ) -> None:
        """Zero-polling event-driven sleep: wakes instantly on stop() (and rescan if requested)."""
        if not self._running:
            return
        timeout = max(0.005, duration_ms / 1000.0)
        with self._state_lock:
            if not self._running:
                return
            if self._stop_event is None:
                # Allow standalone async tests to call _sleep_ms() directly outside _run_async()
                self._loop = asyncio.get_running_loop()
                self._stop_event = asyncio.Event()
                self._wake_event = asyncio.Event()
            stop_event = self._stop_event
            wake_event = self._wake_event
            if stop_event.is_set():
                return
            if wake_on_rescan and wake_event is not None:
                if expected_wake_seq is not None:
                    if self._wake_seq != expected_wake_seq:
                        return
                elif self._force_rescan:
                    return
                wake_event.clear()
                wait_ev = wake_event
            else:
                wait_ev = stop_event
        try:
            await asyncio.wait_for(wait_ev.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
