from __future__ import annotations

import ctypes
import sys
import threading
import time

from app.config import APP_DIR
from app.win_utils import acquire_single_instance

_INSTANCE_MUTEX: int | None = None


def _log_exception(prefix: str, exc_type, exc_value, exc_tb) -> None:
    import traceback

    tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    log_path = APP_DIR / "crash.log"
    try:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"\n--- {prefix} ({time.strftime('%Y-%m-%d %H:%M:%S')}) ---\n{tb}\n")
    except Exception:
        pass


def _install_exception_hooks() -> None:
    """Prevent PyQt6 from silently aborting on non-fatal Python exceptions and log full tracebacks."""
    def _sys_hook(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        _log_exception("Unhandled Exception", exc_type, exc_value, exc_tb)

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if issubclass(args.exc_type, SystemExit):
            return
        _log_exception(f"Thread Error ({args.thread})", args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook


def _close_splash() -> None:
    """Close PyInstaller native bootloader splash screen once GUI is ready."""
    try:
        import pyi_splash  # type: ignore
        pyi_splash.close()
    except Exception:
        pass


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def _report_fatal(exc: BaseException) -> None:
    import traceback

    _close_splash()
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    log_path = APP_DIR / "crash.log"
    try:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"\n--- Fatal Startup Error ({time.strftime('%Y-%m-%d %H:%M:%S')}) ---\n{tb}\n")
    except Exception:
        pass
    try:
        ctypes.windll.user32.MessageBoxW(
            None,
            f"Không thể khởi động VH Translator:\n\n{exc}\n\nChi tiết lỗi đã lưu tại:\n{log_path}",
            "VH Translator — Lỗi khởi động",
            0x10,
        )
    except Exception:
        pass


def _require(condition: object, message: str) -> None:
    """Runtime check preserved even under PyInstaller optimize=1 (where assert is stripped)."""
    if not condition:
        raise RuntimeError(message)


def _run_self_test() -> int:
    """Headless sanity check for dev and frozen .exe builds (PP-OCRv5 + Translation + Live Worker + Overlay)."""
    import asyncio
    import tempfile
    from pathlib import Path
    from PIL import Image, ImageDraw, ImageFont
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication
    from app.capture import RawFrame, ScreenCapturer
    from app.config import AppConfig
    from app.ocr_engine import UnifiedOcrEngine
    from app.translator import MultiApiTranslator, TranslationCache
    from app.ui.main_window import MainWindow

    def _render_frame(text: str) -> tuple[bytes, int, int]:
        img = Image.new("RGB", (760, 180), (24, 20, 18))
        draw = ImageDraw.Draw(img)
        try:
            font = ImageFont.truetype("palab.ttf", 28)
        except Exception:
            try:
                font = ImageFont.truetype("segoeui.ttf", 28)
            except Exception:
                font = ImageFont.load_default()
        draw.text((30, 60), text, fill=(246, 236, 206), font=font)
        return img.convert("RGBA").tobytes("raw", "BGRA"), img.width, img.height

    bgra1, img_w, img_h = _render_frame("Press Start to continue")
    bgra2, _, _ = _render_frame("Welcome to the tavern")
    cfg = AppConfig(provider="google_free", target_language="vi", use_cache=False, ocr_engine="rapidocr")

    with tempfile.TemporaryDirectory(prefix="vh_selftest_") as tmpdir:
        tmp_root = Path(tmpdir)

        async def _run_pipeline():
            ocr = UnifiedOcrEngine("en-US")
            blocks = await ocr.recognize_bgra_async(bgra1, img_w, img_h, cfg)
            _require(blocks, "PP-OCRv5 returned no blocks")
            tr = MultiApiTranslator(TranslationCache(path=tmp_root / "pipe_cache.json"))
            try:
                translated = await tr.translate_batch_async([b.text for b in blocks], cfg)
            finally:
                await tr.aclose()
            _require(
                translated and translated[0] != blocks[0].text,
                f"Translation failed: {translated}",
            )
            blocks[0].translated = translated[0]
            return blocks

        blocks = asyncio.run(_run_pipeline())

        app = QApplication(sys.argv)
        window = MainWindow()
        window.overlay.set_blocks((100, 100, img_w, img_h), blocks)
        app.processEvents()
        affinity_ok = window.overlay._affinity_applied

        # Verify live TranslationWorker start -> capture -> diff -> OCR -> translate -> overlay -> stop cycle
        worker_errors: list[str] = []
        worker_blocks: list[int] = []
        translated_scenes: list[str] = []
        frame_pair = [
            RawFrame(bgra=bgra1, width=img_w, height=img_h),
            RawFrame(bgra=bgra2, width=img_w, height=img_h),
        ]
        active_frame_idx = [0]
        finished_flag = [False]

        def _finish_selftest() -> None:
            if finished_flag[0]:
                return
            finished_flag[0] = True
            window.stop_translation()
            window._quit_app()

        orig_grab = ScreenCapturer.grab_raw
        orig_on_blocks = window._on_blocks_ready
        orig_on_error = window._on_error

        def _hook_blocks(rect, blks, latency_ms: int) -> None:
            orig_on_blocks(rect, blks, latency_ms)
            worker_blocks.append(len(blks))
            if blks:
                tr_text = " | ".join(b.translated for b in blks if b.translated)
                if tr_text and (not translated_scenes or translated_scenes[-1] != tr_text):
                    translated_scenes.append(tr_text)
                    if active_frame_idx[0] == 0:
                        # Switch to second scene to exercise live diff + re-translation
                        active_frame_idx[0] = 1
                    else:
                        QTimer.singleShot(80, _finish_selftest)

        def _hook_error(msg: str) -> None:
            orig_on_error(msg)
            worker_errors.append(msg)
            QTimer.singleShot(50, _finish_selftest)

        ScreenCapturer.grab_raw = lambda _self, _rect: frame_pair[active_frame_idx[0]]  # type: ignore[method-assign]
        try:
            window.config.save = lambda *a, **k: None  # type: ignore[method-assign]
            window.cache = TranslationCache(path=tmp_root / "live_cache.json")
            window.btn_mode_region.setChecked(True)
            window.config.capture_mode = "region"
            window.config.region = [0, 0, img_w, img_h]
            window._select_provider("google_free")
            window.btn_ocr_rapid.setChecked(True)
            window.txt_target_lang.setText("vi")
            window.chk_use_cache.setChecked(True)
            window.chk_only_focused.setChecked(False)
            window.sld_interval.setValue(60)
            window._on_blocks_ready = _hook_blocks  # type: ignore[method-assign]
            window._on_error = _hook_error  # type: ignore[method-assign]

            window.start_translation()
            QTimer.singleShot(10000, _finish_selftest)
            app.exec()
        finally:
            ScreenCapturer.grab_raw = orig_grab  # type: ignore[method-assign]
            window._on_blocks_ready = orig_on_blocks  # type: ignore[method-assign]
            window._on_error = orig_on_error  # type: ignore[method-assign]

        _require(not worker_errors, f"Live worker reported errors: {worker_errors}")
        _require(
            worker_blocks and max(worker_blocks) >= 1,
            f"Live worker emitted no blocks: {worker_blocks}",
        )
        _require(
            len(translated_scenes) >= 2,
            f"Live worker did not process scene change (scenes={translated_scenes})",
        )

    report = (
        f"SELF_TEST_OK\n"
        f"APP_DIR={APP_DIR}\n"
        f"OCR_ENGINE=PP-OCRv5\n"
        f"OCR={blocks[0].text}\n"
        f"TRANSLATED={blocks[0].translated}\n"
        f"WDA_EXCLUDEFROMCAPTURE={affinity_ok}\n"
        f"LIVE_WORKER_OK=True\n"
        f"LIVE_WORKER_BLOCKS={worker_blocks}\n"
        f"LIVE_SCENES_VERIFIED={len(translated_scenes)}\n"
    )
    (APP_DIR / "selftest_result.txt").write_text(report, encoding="utf-8")
    return 0


def main() -> int:
    global _INSTANCE_MUTEX
    _enable_dpi_awareness()
    _install_exception_hooks()
    if "--self-test" in sys.argv:
        _close_splash()
        return _run_self_test()

    _INSTANCE_MUTEX = acquire_single_instance()
    if _INSTANCE_MUTEX is None:
        _close_splash()
        return 0

    try:
        from PyQt6.QtWidgets import QApplication
        from app.ui.main_window import MainWindow

        app = QApplication(sys.argv)
        app.setQuitOnLastWindowClosed(False)
        window = MainWindow()
        window.show()
        window.raise_()
        window.activateWindow()
        _close_splash()
        return app.exec()
    except Exception as exc:
        _report_fatal(exc)
        return 1
    finally:
        if isinstance(_INSTANCE_MUTEX, int) and _INSTANCE_MUTEX > 1:
            try:
                from app.win_utils import kernel32

                kernel32.CloseHandle(_INSTANCE_MUTEX)
            except Exception:
                pass
            _INSTANCE_MUTEX = None


if __name__ == "__main__":
    sys.exit(main())
