from __future__ import annotations

import json
import math
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional


def get_app_dir() -> Path:
    """Return directory alongside the .exe when frozen, or project root in dev mode."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


APP_VERSION = "1.2.0"
APP_DIR = get_app_dir()
CONFIG_PATH = APP_DIR / "settings.json"
CACHE_PATH = APP_DIR / "translation_cache.json"


@dataclass
class AppConfig:
    # Capture target
    capture_mode: str = "window"  # "window" or "region"
    target_window_title: str = ""
    window_crop_preset: str = "full"  # "full", "bottom" (38%), "center_bottom" (45% center)
    region: list[int] = field(default_factory=lambda: [100, 100, 1280, 720])  # physical [x, y, w, h]

    # OCR & Speed settings
    ocr_engine: str = "rapidocr"  # "rapidocr" (PP-OCRv5 multi-font), "windows_enhanced", "windows"
    ocr_language: str = "en-US"  # Language tag (e.g., en-US, ja, zh-Hans-CN, ko)
    ocr_min_confidence: float = 0.55
    scan_interval_ms: int = 80
    ocr_max_width: int = 960  # 0 = native, 640 = ultra-fast, 960 = balanced, 1280 = sharp
    merge_lines: bool = True
    filter_hud_noise: bool = True  # Skip FPS/timers/compass/3D noise artifacts
    text_mask_diff: bool = True  # High-contrast glyph mask diff (ignores moving 3D backgrounds)
    min_text_length: int = 2
    change_threshold: float = 1.6  # Frame diff sensitivity (0.5-8.0)
    low_spec_mode: bool = False  # Cap CPU threads, lower RAM, prefer lightweight Windows OCR
    adaptive_idle_poll: bool = True  # Smoothly slow down polling when screen text is static

    # Translation API settings
    provider: str = "google_free"  # "google_free", "gemini", "openai"
    hybrid_fast_preview: bool = True  # Show ~45ms HTTP/2 preview immediately while AI refines in background
    tiered_routing: bool = True  # Route short 1-4 word UI labels to fast endpoint, long dialogue to LLM
    stream_llm: bool = True  # Stream LLM tokens live onto overlay for lowest TTFT
    target_language: str = "vi"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"
    game_context: str = (
        "Dịch văn bản game sang tiếng Việt tự nhiên, ngắn gọn, đúng văn phong game thủ, giữ tên riêng."
    )
    use_cache: bool = True

    # Overlay appearance
    adaptive_bg: bool = True
    bg_color: str = "#101218"
    bg_opacity: int = 215  # 0-255
    text_color: str = "#FFFFFF"
    font_family: str = "Segoe UI"
    min_font_size: int = 8
    max_font_size: int = 24
    padding: int = 3
    border_radius: int = 4
    show_border: bool = True
    text_shadow: bool = True
    only_when_focused: bool = False  # Only show overlay when target window is active
    show_mini_hud: bool = False  # Compact floating HUD bar when active

    # Hotkeys
    hotkey_toggle_run: str = "<alt>+t"
    hotkey_toggle_overlay: str = "<alt>+h"
    hotkey_oneshot: str = "<alt>+s"

    def save(self, path: Optional[Path] = None) -> None:
        target = path or CONFIG_PATH
        tmp = target.with_name(f"{target.name}.tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(
                json.dumps(asdict(self), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(target)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    def _sanitize(self) -> "AppConfig":
        """Clamp and normalize loaded config values so corrupted settings.json never crashes the pipeline."""
        if self.capture_mode not in ("window", "region"):
            self.capture_mode = "window"
        if self.window_crop_preset not in ("full", "bottom", "center_bottom"):
            self.window_crop_preset = "full"
        if (
            not isinstance(self.region, list)
            or len(self.region) != 4
            or not all(
                not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
                for v in self.region
            )
        ):
            self.region = [100, 100, 1280, 720]
        else:
            self.region = [int(v) for v in self.region]

        if self.ocr_engine not in ("rapidocr", "windows_enhanced", "windows"):
            self.ocr_engine = "rapidocr"
        if self.provider not in ("google_free", "gemini", "openai"):
            self.provider = "google_free"

        def _clamp_int(val: object, lo: int, hi: int, default: int) -> int:
            if isinstance(val, bool):
                return default
            try:
                f = float(val)  # type: ignore[arg-type]
                if not math.isfinite(f):
                    return default
                return max(lo, min(hi, int(f)))
            except (TypeError, ValueError):
                return default

        def _clamp_float(val: object, lo: float, hi: float, default: float) -> float:
            if isinstance(val, bool):
                return default
            try:
                f = float(val)  # type: ignore[arg-type]
                if not math.isfinite(f):
                    return default
                return max(lo, min(hi, f))
            except (TypeError, ValueError):
                return default

        self.scan_interval_ms = _clamp_int(self.scan_interval_ms, 15, 5000, 80)
        raw_w = _clamp_int(self.ocr_max_width, 0, 3840, 960)
        self.ocr_max_width = 0 if raw_w <= 0 else max(320, raw_w)
        self.ocr_min_confidence = _clamp_float(self.ocr_min_confidence, 0.0, 1.0, 0.55)
        self.change_threshold = _clamp_float(self.change_threshold, 0.1, 50.0, 1.6)
        self.min_text_length = _clamp_int(self.min_text_length, 1, 50, 2)
        self.bg_opacity = _clamp_int(self.bg_opacity, 0, 255, 215)
        self.min_font_size = _clamp_int(self.min_font_size, 6, 48, 8)
        self.max_font_size = max(
            self.min_font_size, _clamp_int(self.max_font_size, 6, 72, 24)
        )
        return self

    def apply_low_spec_defaults(self) -> "AppConfig":
        """Apply CPU/RAM-friendly defaults for 2-4 core or 4-8 GB laptops."""
        self.low_spec_mode = True
        self.ocr_engine = "windows"
        self.ocr_max_width = 640
        self.scan_interval_ms = 140
        self.text_shadow = False
        self.adaptive_idle_poll = True
        self.text_mask_diff = True
        return self

    @classmethod
    def load(cls, path: Optional[Path] = None, auto_detect: bool = True) -> "AppConfig":
        target = path or CONFIG_PATH
        if not target.exists():
            cfg = cls()
            if auto_detect:
                try:
                    from app.win_utils import get_system_profile

                    _cpus, _ram_gb, is_low_spec = get_system_profile()
                    if is_low_spec:
                        cfg.apply_low_spec_defaults()
                except Exception:
                    pass
            cfg.save(target)
            return cfg
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return cls()
            filtered = {k: v for k, v in data.items() if k in _VALID_CONFIG_FIELDS}
            return cls(**filtered)._sanitize()
        except Exception:
            return cls()


_VALID_CONFIG_FIELDS = frozenset(AppConfig.__dataclass_fields__.keys())
