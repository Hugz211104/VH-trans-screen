from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import math
import os
import re
import threading
import time
import weakref
from collections import OrderedDict
from pathlib import Path
from typing import Awaitable, Callable, Optional

import httpx

from app.config import CACHE_PATH, AppConfig

_SKIP_PATTERN = re.compile(r"^[\d\s\W_]+$", re.UNICODE)
_LINE_PAIR_RE = re.compile(r"^\s*(\d+)\s*\|\s*(.+?)\s*$")
_PARTIAL_PREFIX_RE = re.compile(r"^\d+\s*\|?$")
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_THINK_OPEN_RE = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)
_CJK_RE = re.compile(r"[\u3000-\u9fff\uac00-\ud7af]")
_CJK_PUNCT_RE = re.compile(r"[。？！：…]")

_DEFAULT_GAME_CONTEXT_NORM = (
    "Dịch văn bản game sang tiếng Việt tự nhiên, ngắn gọn, đúng văn phong game thủ, giữ tên riêng."
)

GEMINI_FALLBACK_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.1-flash-lite",
    "gemini-3.8-flash",
)

try:
    import h2 as _h2  # noqa: F401
    _HTTP2_AVAILABLE = True
except Exception:
    _HTTP2_AVAILABLE = False

try:
    from rapidfuzz import fuzz as _rf_fuzz, process as _rf_process
    try:
        from rapidfuzz.distance import Indel as _rf_indel
        _rf_indel_dist = _rf_indel.distance
    except Exception:
        _rf_indel_dist = None
    _RAPIDFUZZ_AVAILABLE = True
except Exception:
    _rf_fuzz = None  # type: ignore
    _rf_process = None  # type: ignore
    _rf_indel_dist = None
    _RAPIDFUZZ_AVAILABLE = False

PartialCallback = Callable[[dict[str, str], int], None]

_ACTIVE_CACHES: weakref.WeakSet[TranslationCache] = weakref.WeakSet()


def _flush_all_caches() -> None:
    for cache in list(_ACTIVE_CACHES):
        try:
            cache.save(force=True)
        except Exception:
            pass


atexit.register(_flush_all_caches)


def _should_skip_text(text: str) -> bool:
    stripped = text.strip()
    return not stripped or bool(_SKIP_PATTERN.match(stripped))


def _normalize_text(text: str) -> str:
    return " ".join(text.split())


def _strip_think_tags(raw: str) -> str:
    """Remove Qwen/DeepSeek <think>...</think> reasoning sections (complete or in-progress)."""
    if "<" not in raw or "<think>" not in raw.lower():
        return raw
    cleaned = _THINK_BLOCK_RE.sub("", raw)
    return _THINK_OPEN_RE.sub("", cleaned)


def _parse_pipe_line(line: str) -> Optional[tuple[str, str]]:
    """Fast zero-backtrack parser for 'idx|translated text' lines."""
    bar = line.find("|")
    if bar <= 0:
        return None
    idx_s = line[:bar].strip()
    if not idx_s or not idx_s.isascii() or not idx_s.isdigit():
        return None
    val = line[bar + 1 :].strip()
    if not val:
        return None
    return idx_s, val


def is_short_ui_text(text: str) -> bool:
    """Detect short 1-4 word UI labels/buttons/items suitable for fast Tier-1 routing."""
    norm = _normalize_text(text)
    if not norm:
        return True
    if len(norm) > 32:
        return False
    # CJK scripts without spaces: treat <= 7 chars without sentence punctuation as UI label
    if _CJK_RE.search(norm):
        return len(norm) <= 7 and not _CJK_PUNCT_RE.search(norm)
    if ":" in norm or ";" in norm:
        return False
    # Normalized text has single ASCII spaces between words -> <= 4 words iff <= 3 spaces
    return norm.count(" ") <= 3


def _ocr_lang_to_google_sl(language_tag: str) -> str:
    low = (language_tag or "").lower()
    if low.startswith("en"):
        return "en"
    if low.startswith("ja"):
        return "ja"
    if low.startswith("ko"):
        return "ko"
    if low.startswith("zh-hant") or low.startswith("zh-tw") or low.startswith("zh-hk"):
        return "zh-TW"
    if low.startswith("zh"):
        return "zh-CN"
    return "auto"


def _build_compact_system_prompt(config: AppConfig, is_qwen3: bool = False) -> str:
    """Fixed static prompt (<65 tokens) optimized for KV-Cache & LLM prefix caching."""
    lang = (config.target_language or "vi").strip() or "vi"
    ctx = _normalize_text(config.game_context or "")
    if len(ctx) > 160:
        ctx = ctx[:157].rstrip() + "..."
    if not ctx or (lang.lower() == "vi" and ctx == _DEFAULT_GAME_CONTEXT_NORM):
        prompt = (
            f"Dịch game sang {lang} ngắn gọn, tự nhiên, đúng văn phong game thủ, giữ tên riêng. "
            "Tự sửa lỗi nhỏ OCR. Chỉ trả từng dòng 'số|bản dịch', không giải thích."
        )
    else:
        prompt = (
            f"Dịch game sang {lang} ngắn gọn, tự nhiên. "
            f"Tự sửa lỗi nhỏ OCR. Chỉ trả từng dòng 'số|bản dịch', không giải thích. {ctx}"
        )
    if is_qwen3:
        prompt += " /no_think"
    return prompt


def _extract_json_object(raw: str) -> dict[str, str]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        text = text[start : end + 1]
    data = json.loads(text)
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _parse_pipe_or_json(raw: str, count: int) -> dict[str, str]:
    cleaned = _strip_think_tags(raw)
    mapping: dict[str, str] = {}
    for line in cleaned.splitlines():
        pair = _parse_pipe_line(line)
        if pair is not None:
            mapping[pair[0]] = pair[1]
    if mapping:
        return mapping
    try:
        return _extract_json_object(cleaned)
    except Exception:
        pass
    if count == 1 and cleaned.strip():
        first = cleaned.strip().splitlines()[0].strip()
        if first and not first.startswith("{"):
            return {"0": first}
    return {}


def _format_api_error(resp: httpx.Response, prefix: str, body_text: Optional[str] = None) -> str:
    raw = body_text if body_text is not None else resp.text
    detail = raw[:260]
    try:
        ej = json.loads(raw)
        if isinstance(ej, dict) and isinstance(ej.get("error"), dict):
            e = ej["error"]
            status = e.get("status", "")
            msg = e.get("message", detail)
            detail = f"{status} - {msg}" if status else str(msg)
    except Exception:
        pass
    return f"HTTP {resp.status_code} ({prefix}): {detail}"


def _parse_retry_after(resp: httpx.Response, default: float = 0.4, cap: float = 1.5) -> float:
    raw = resp.headers.get("retry-after")
    if raw:
        try:
            val = float(raw.strip())
            if val > 0:
                return min(val, cap)
        except Exception:
            pass
    return default


def resolve_openai_base_url(config: AppConfig) -> str:
    """Resolve OpenAI-compatible base URL, auto-routing Groq gsk_ and Cerebras csk- keys."""
    base = (config.openai_base_url.strip() or "https://api.openai.com/v1").rstrip("/")
    key = config.openai_api_key.strip()
    if "api.openai.com" in base:
        if key.startswith("gsk_"):
            return "https://api.groq.com/openai/v1"
        if key.startswith("csk-"):
            return "https://api.cerebras.ai/v1"
    return base


def _estimate_query_bytes(text: str) -> int:
    """Fast conservative upper bound of '&q=...' URL-encoded byte length."""
    if text.isascii():
        return len(text) + text.count(" ") * 2 + 6
    return len(text.encode("utf-8")) * 3 + 6


def _pack_google_chunks(
    texts: list[str], max_items: int = 28, max_encoded_bytes: int = 1800
) -> list[list[str]]:
    """Greedily pack texts into URL-safe chunks to minimize HTTP round-trips without HTTP 414."""
    if not texts:
        return []
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_bytes = 0
    for text in texts:
        item_bytes = _estimate_query_bytes(text)
        if cur and (len(cur) >= max_items or cur_bytes + item_bytes > max_encoded_bytes):
            chunks.append(cur)
            cur = [text]
            cur_bytes = item_bytes
        else:
            cur.append(text)
            cur_bytes += item_bytes
    if cur:
        chunks.append(cur)
    return chunks


def _parse_google_t_response(data: object, chunk: list[str]) -> Optional[list[str]]:
    """Parse clients5.google.com/translate_a/t JSON response across list and dict shapes."""
    n = len(chunk)
    if isinstance(data, list):
        if len(data) == n:
            out: list[str] = []
            for item, orig in zip(data, chunk):
                if isinstance(item, list) and item and isinstance(item[0], str):
                    out.append(item[0])
                elif isinstance(item, str):
                    out.append(item)
                else:
                    out.append(orig)
            return out
        if n == 1 and data:
            first = data[0]
            if isinstance(first, list) and first and isinstance(first[0], str):
                return [first[0]]
            if isinstance(first, str):
                return [first]
    elif n == 1 and isinstance(data, dict):
        sentences = data.get("sentences")
        if isinstance(sentences, list):
            joined = "".join(
                s.get("trans", "") for s in sentences if isinstance(s, dict) and s.get("trans")
            )
            if joined:
                return [joined]
    return None


class _IncrementalStreamParser:
    """O(N) streaming SSE parser: drops <think>...</think> on the fly and parses 'idx|text' lines."""

    __slots__ = (
        "_count",
        "_in_think",
        "_tag_buf",
        "_line_buf",
        "_parsed_lines",
        "_visible_chunks",
        "_has_visible",
        "_has_any_input",
        "_dirty",
    )

    def __init__(self, count: int) -> None:
        self._count = count
        self._in_think = False
        self._tag_buf = ""
        self._line_buf: list[str] = []
        self._parsed_lines: dict[str, str] = {}
        self._visible_chunks: list[str] = []
        self._has_visible = False
        self._has_any_input = False
        self._dirty = False

    @property
    def has_visible(self) -> bool:
        return self._has_visible

    @property
    def has_any_input(self) -> bool:
        return self._has_any_input

    @property
    def is_dirty(self) -> bool:
        return self._dirty

    def _parse_completed_line(self, line: str) -> None:
        pair = _parse_pipe_line(line)
        if pair is not None:
            if not self._parsed_lines and self._visible_chunks:
                self._visible_chunks.clear()
            self._parsed_lines[pair[0]] = pair[1]

    def _emit_visible(self, text: str) -> None:
        if not text:
            return
        if not self._parsed_lines:
            self._visible_chunks.append(text)
        if not self._has_visible and text.strip():
            self._has_visible = True
        self._dirty = True
        if "\n" not in text:
            self._line_buf.append(text)
            return
        parts = text.split("\n")
        if self._line_buf:
            self._line_buf.append(parts[0])
            self._parse_completed_line("".join(self._line_buf))
            self._line_buf.clear()
        else:
            self._parse_completed_line(parts[0])
        for mid in parts[1:-1]:
            self._parse_completed_line(mid)
        if parts[-1]:
            self._line_buf.append(parts[-1])

    def feed(self, chunk: str) -> bool:
        """Ingest next SSE delta in O(len(chunk)). Returns True once visible text has appeared."""
        if not chunk:
            return self._has_visible
        self._has_any_input = True
        # Fast path: no buffered partial tag and no '<' anywhere in chunk
        if not self._tag_buf and "<" not in chunk:
            if not self._in_think:
                self._emit_visible(chunk)
            return self._has_visible

        data = self._tag_buf + chunk if self._tag_buf else chunk
        self._tag_buf = ""
        pos = 0
        n = len(data)
        while pos < n:
            if not self._in_think:
                lt = data.find("<", pos)
                if lt == -1:
                    self._emit_visible(data[pos:])
                    break
                if lt > pos:
                    self._emit_visible(data[pos:lt])
                rem_len = n - lt
                tag_low = data[lt : lt + 7].lower()
                if tag_low == "<think>":
                    self._in_think = True
                    pos = lt + 7
                elif rem_len < 7 and "<think>".startswith(tag_low):
                    self._tag_buf = data[lt:]
                    break
                else:
                    self._emit_visible("<")
                    pos = lt + 1
            else:
                lt = data.find("<", pos)
                if lt == -1:
                    # Discard reasoning text immediately so long traces never bloat memory
                    break
                rem_len = n - lt
                tag_low = data[lt : lt + 8].lower()
                if tag_low == "</think>":
                    self._in_think = False
                    pos = lt + 8
                elif rem_len < 8 and "</think>".startswith(tag_low):
                    self._tag_buf = data[lt:]
                    break
                else:
                    pos = lt + 1
        return self._has_visible

    def get_partial(self) -> dict[str, str]:
        """Return current line mapping in O(current_line_len); call only when throttled."""
        if not self._dirty:
            return {}
        self._dirty = False
        mapping = dict(self._parsed_lines)
        cur_line = ""
        if self._line_buf:
            if len(self._line_buf) == 1:
                cur_line = self._line_buf[0]
            else:
                cur_line = "".join(self._line_buf)
                self._line_buf = [cur_line]
            pair = _parse_pipe_line(cur_line)
            if pair is not None:
                mapping[pair[0]] = pair[1]
        if mapping:
            return mapping
        if self._count == 1 and self._has_visible:
            cur = cur_line.strip() if cur_line else ""
            if not cur and self._visible_chunks:
                first_lines = "".join(self._visible_chunks).strip().splitlines()
                cur = first_lines[0].strip() if first_lines else ""
            if (
                cur
                and not cur.startswith(("{", "[", "```"))
                and not _PARTIAL_PREFIX_RE.match(cur)
            ):
                return {"0": cur}
        return {}

    def finalize(self) -> dict[str, str]:
        """Flush buffered state, return final mapping, and release temporary chunk buffers."""
        if not self._in_think and self._tag_buf:
            self._emit_visible(self._tag_buf)
        self._tag_buf = ""
        if self._line_buf:
            self._parse_completed_line("".join(self._line_buf))
            self._line_buf.clear()
        if self._parsed_lines:
            out = dict(self._parsed_lines)
            self.clear()
            return out
        raw_visible = "".join(self._visible_chunks)
        self.clear()
        if not raw_visible.strip():
            return {}
        try:
            return _extract_json_object(raw_visible)
        except Exception:
            pass
        if self._count == 1:
            first = raw_visible.strip().splitlines()[0].strip()
            if first and not first.startswith("{"):
                return {"0": first}
        return {}

    def clear(self) -> None:
        self._tag_buf = ""
        self._line_buf.clear()
        self._parsed_lines.clear()
        self._visible_chunks.clear()


class TranslationCache:
    """2-tier thread-safe persistent LRU cache: L1 exact O(1) hash + L2 exact-length rapidfuzz (>=93%)."""

    _MISS_CACHE_LIMIT = 256
    _SAVE_DEBOUNCE_S = 2.5

    def __init__(
        self,
        path: Path = CACHE_PATH,
        max_entries: int = 12000,
        fuzzy_threshold: float = 93.0,
        low_spec_mode: bool = False,
    ) -> None:
        self._path = Path(path)
        self._max_entries = min(max_entries, 6000) if low_spec_mode else max_entries
        self._fuzzy_threshold = fuzzy_threshold
        # Lock order: ALWAYS _io_lock -> _lock, NEVER _lock -> _io_lock
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._data: OrderedDict[str, str] = OrderedDict()
        # L2 index: (provider, target_lang) -> {exact_len: {norm_text: translated}}
        self._fuzzy_buckets: dict[tuple[str, str], dict[int, dict[str, str]]] = {}
        # Bounded negative-miss cache invalidated on new puts to (provider, target_lang)
        self._miss_cache: dict[tuple[str, str, float], set[str]] = {}
        self._generation = 0
        self._saved_generation = 0
        self._dirty = False
        self._last_save = time.monotonic()
        self._save_timer: Optional[threading.Timer] = None
        self.load()
        _ACTIVE_CACHES.add(self)

    def set_max_entries(self, max_entries: int) -> None:
        """Adjust cache entry cap dynamically (e.g., 6000 in low-spec mode) and trim excess entries."""
        cap = max(500, int(max_entries))
        with self._lock:
            self._max_entries = cap
            evicted = False
            while len(self._data) > self._max_entries:
                evicted_k, _ = self._data.popitem(last=False)
                self._unindex_entry_locked(evicted_k)
                evicted = True
            if evicted:
                self._generation += 1
                self._dirty = True

    def _index_entry_locked(self, full_key: str, val: str) -> None:
        parts = full_key.split("|", 2)
        if len(parts) == 3:
            norm_text = parts[2]
            nlen = len(norm_text)
            if nlen >= 8:
                lang_buckets = self._fuzzy_buckets.setdefault((parts[0], parts[1]), {})
                bucket = lang_buckets.setdefault(nlen, {})
                bucket[norm_text] = val

    def _unindex_entry_locked(self, full_key: str) -> None:
        parts = full_key.split("|", 2)
        if len(parts) == 3:
            norm_text = parts[2]
            nlen = len(norm_text)
            if nlen >= 8:
                lkey = (parts[0], parts[1])
                lang_buckets = self._fuzzy_buckets.get(lkey)
                if lang_buckets is not None:
                    bucket = lang_buckets.get(nlen)
                    if bucket is not None:
                        bucket.pop(norm_text, None)
                        if not bucket:
                            lang_buckets.pop(nlen, None)
                    if not lang_buckets:
                        self._fuzzy_buckets.pop(lkey, None)

    def _invalidate_miss_cache_locked(self, provider: str, target_lang: str) -> None:
        if not self._miss_cache:
            return
        stale = [k for k in self._miss_cache if k[0] == provider and k[1] == target_lang]
        for k in stale:
            self._miss_cache.pop(k, None)

    def load(self) -> None:
        if not self._path.exists():
            return
        try:
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                items = list(loaded.items())
                if len(items) > self._max_entries:
                    items = items[-self._max_entries :]
                with self._lock:
                    self._data = OrderedDict((str(k), str(v)) for k, v in items)
                    self._fuzzy_buckets.clear()
                    self._miss_cache.clear()
                    for k, v in self._data.items():
                        self._index_entry_locked(k, v)
                    self._dirty = False
                    self._saved_generation = self._generation
        except Exception:
            with self._lock:
                self._data.clear()
                self._fuzzy_buckets.clear()
                self._miss_cache.clear()
                self._dirty = False
                self._saved_generation = self._generation

    def _schedule_bg_save_locked(self) -> None:
        if self._save_timer is not None:
            return
        timer = threading.Timer(self._SAVE_DEBOUNCE_S, self._flush_background)
        timer.daemon = True
        self._save_timer = timer
        timer.start()

    def _flush_background(self) -> None:
        with self._lock:
            self._save_timer = None
        self._persist_sync(reschedule_if_dirty=True)

    def _write_atomic(self, data_copy: dict[str, str]) -> bool:
        snapshot = json.dumps(data_copy, ensure_ascii=False, separators=(",", ":"))
        tmp = self._path.with_name(
            f"{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(snapshot, encoding="utf-8")
            for attempt in range(3):
                try:
                    os.replace(tmp, self._path)
                    return True
                except PermissionError:
                    if attempt == 2:
                        raise
                    time.sleep(0.02 * (attempt + 1))
            return True
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            return False

    def _persist_sync(self, reschedule_if_dirty: bool = False) -> None:
        with self._io_lock:
            for _ in range(2):
                with self._lock:
                    if not self._dirty and self._generation == self._saved_generation:
                        return
                    while len(self._data) > self._max_entries:
                        evicted_k, _ = self._data.popitem(last=False)
                        self._unindex_entry_locked(evicted_k)
                    gen = self._generation
                    # Shallow dict copy preserves LRU order in O(N) C speed; json.dumps runs unlocked
                    data_copy = dict(self._data)

                ok = self._write_atomic(data_copy)
                now = time.monotonic()
                with self._lock:
                    if ok:
                        if gen > self._saved_generation:
                            self._saved_generation = gen
                        self._last_save = now
                        self._dirty = self._generation != self._saved_generation
                    if not self._dirty or not ok:
                        return
                    if reschedule_if_dirty:
                        self._schedule_bg_save_locked()
                        return

    def save(self, force: bool = True) -> None:
        """Persist cache atomically. force=False schedules non-blocking debounced background write."""
        if not force:
            with self._lock:
                if not self._dirty and self._generation == self._saved_generation:
                    return
                self._schedule_bg_save_locked()
            return
        with self._lock:
            timer = self._save_timer
            self._save_timer = None
        if timer is not None:
            timer.cancel()
        self._persist_sync(reschedule_if_dirty=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._fuzzy_buckets.clear()
            self._miss_cache.clear()
            self._generation += 1
            self._dirty = True
        self.save(force=True)

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)

    @staticmethod
    def _make_key(provider: str, target_lang: str, norm_text: str) -> str:
        return f"{provider}|{target_lang}|{norm_text}"

    def _get_normalized(self, provider: str, target_lang: str, norm: str) -> Optional[str]:
        if not norm:
            return None
        key = f"{provider}|{target_lang}|{norm}"
        with self._lock:
            # Tier 1: O(1) exact hash lookup
            val = self._data.get(key)
            if val is not None:
                self._data.move_to_end(key)
                return val
            trimmed = norm.strip(".,:;!?•·|\"' ")
            if trimmed and trimmed != norm:
                tkey = f"{provider}|{target_lang}|{trimmed}"
                val = self._data.get(tkey)
                if val is not None:
                    self._data.move_to_end(tkey)
                    return val

            # Tier 2: Exact-length partitioned C++ rapidfuzz lookup with branch-and-bound pruning
            nlen = len(norm)
            if not _RAPIDFUZZ_AVAILABLE or nlen < 8:
                return None
            lang_buckets = self._fuzzy_buckets.get((provider, target_lang))
            if not lang_buckets:
                return None

            miss_key = (provider, target_lang, self._fuzzy_threshold)
            miss_set = self._miss_cache.get(miss_key)
            if miss_set is not None and norm in miss_set:
                return None

            t = max(1.0, min(99.9, self._fuzzy_threshold))
            min_l = max(8, math.ceil(nlen * t / (200.0 - t) - 1e-9))
            max_l = math.floor(nlen * (200.0 - t) / t + 1e-9)
            max_off = max(nlen - min_l, max_l - nlen)

            best_val: Optional[str] = None
            best_key: Optional[str] = None
            best_score = t
            use_indel = _rf_indel_dist is not None

            for off in range(0, max_off + 1):
                if best_key is not None:
                    # Upper bound of Indel ratio at length delta off is 200*nlen / (2*nlen + off)
                    if (200.0 * nlen) / (2 * nlen + off) <= best_score:
                        break
                lens = (nlen,) if off == 0 else (nlen - off, nlen + off)
                for clen in lens:
                    if clen < min_l or clen > max_l:
                        continue
                    bucket = lang_buckets.get(clen)
                    if not bucket:
                        continue
                    cutoff = best_score + 1e-6 if best_key is not None else best_score
                    if use_indel:
                        tot = nlen + clen
                        max_d = int(math.floor(tot * (1.0 - cutoff / 100.0) + 1e-9))
                        if max_d < off:
                            continue
                        match = _rf_process.extractOne(
                            norm,
                            bucket.keys(),
                            scorer=_rf_indel_dist,
                            score_cutoff=max_d,
                        )
                        if match is not None:
                            score = 100.0 * (tot - match[1]) / tot
                            if score >= cutoff:
                                best_score = score
                                best_key = match[0]
                                best_val = bucket.get(best_key)
                                if best_score >= 99.5:
                                    break
                    else:
                        match = _rf_process.extractOne(
                            norm,
                            bucket.keys(),
                            scorer=_rf_fuzz.ratio,
                            score_cutoff=cutoff,
                        )
                        if match is not None:
                            best_score = match[1]
                            best_key = match[0]
                            best_val = bucket.get(best_key)
                            if best_score >= 99.5:
                                break
                if best_score >= 99.5:
                    break

            if best_val is not None and best_key is not None:
                mkey = f"{provider}|{target_lang}|{best_key}"
                if mkey in self._data:
                    self._data.move_to_end(mkey)
                return best_val

            if miss_set is None:
                miss_set = set()
                self._miss_cache[miss_key] = miss_set
            elif len(miss_set) >= self._MISS_CACHE_LIMIT:
                miss_set.clear()
            miss_set.add(norm)
        return None

    def get(self, provider: str, target_lang: str, text: str) -> Optional[str]:
        return self._get_normalized(provider, target_lang, _normalize_text(text))

    def put(self, provider: str, target_lang: str, text: str, translated: str) -> None:
        norm = _normalize_text(text)
        if not norm:
            return
        key = f"{provider}|{target_lang}|{norm}"
        with self._lock:
            existing = self._data.get(key)
            if existing == translated:
                self._data.move_to_end(key)
                return
            is_new = existing is None
            self._data[key] = translated
            self._data.move_to_end(key)
            self._index_entry_locked(key, translated)
            if is_new:
                self._invalidate_miss_cache_locked(provider, target_lang)
            while len(self._data) > self._max_entries:
                evicted_k, _ = self._data.popitem(last=False)
                self._unindex_entry_locked(evicted_k)
            self._generation += 1
            self._dirty = True


async def list_gemini_models_async(api_key: str) -> list[str]:
    key = api_key.strip()
    if not key:
        raise ValueError("Chưa nhập Gemini API Key.")
    async with httpx.AsyncClient(http2=_HTTP2_AVAILABLE, timeout=15.0) as client:
        resp = await client.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": key},
        )
        if resp.status_code != 200:
            raise RuntimeError(_format_api_error(resp, "Gemini Models"))
        data = resp.json()

    skip_tags = ("tts", "image", "embedding", "aqa", "robotics", "computer-use")
    models = [
        name
        for item in data.get("models", [])
        if "generateContent" in item.get("supportedGenerationMethods", [])
        and (name := item.get("name", "").replace("models/", ""))
        and not any(s in name.lower() for s in skip_tags)
    ]
    models.sort(key=lambda m: (0 if "flash-lite" in m else (1 if "flash" in m else 2), m))
    return models


class _InFlightGroup:
    __slots__ = ("task", "done_future", "entries")

    def __init__(
        self, done_future: asyncio.Future[list[str]], entries: list[_InFlightEntry]
    ) -> None:
        self.task: Optional[asyncio.Task] = None
        self.done_future = done_future
        self.entries = entries


class _InFlightEntry:
    __slots__ = ("key", "index", "waiters", "group")

    def __init__(self, key: tuple, index: int) -> None:
        self.key = key
        self.index = index
        self.waiters = 0
        self.group: Optional[_InFlightGroup] = None


class MultiApiTranslator:
    """HTTP/2 Keep-Alive deduplicated translator with Tiered Routing + SSE Streaming."""

    _GOOGLE_MAX_CONCURRENCY = 6
    _STICKY_HINT_TTL_S = 600.0

    def __init__(self, cache: Optional[TranslationCache] = None) -> None:
        # Use explicit None check because empty TranslationCache has len(cache) == 0 (falsy)
        self.cache = cache if cache is not None else TranslationCache()
        self.last_used_model: str = ""
        self.last_ttft_ms: int = 0
        self._google_client: Optional[httpx.AsyncClient] = None
        self._llm_client: Optional[httpx.AsyncClient] = None
        self._owned_google_client: Optional[httpx.AsyncClient] = None
        self._owned_llm_client: Optional[httpx.AsyncClient] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None
        self._google_sem: Optional[asyncio.Semaphore] = None
        self._inflight: dict[tuple, _InFlightEntry] = {}
        # Sticky runtime hints to avoid repeating known 400/401/404 round-trips every scene
        self._no_thinking_models: set[str] = set()
        self._dead_gemini_models: dict[tuple[str, str], float] = {}
        self._failed_gemini_endpoints: dict[tuple[bytes, str], float] = {}

    def _ensure_loop_state(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._client_loop is not loop:
            # Drop loop-bound clients we created if reused across separate closed asyncio.run() loops
            if self._client_loop is not None and self._client_loop.is_closed():
                if self._google_client is self._owned_google_client:
                    self._google_client = None
                    self._owned_google_client = None
                if self._llm_client is self._owned_llm_client:
                    self._llm_client = None
                    self._owned_llm_client = None
            self._client_loop = loop
            self._google_sem = asyncio.Semaphore(self._GOOGLE_MAX_CONCURRENCY)
            self._inflight.clear()
        elif self._google_sem is None:
            self._google_sem = asyncio.Semaphore(self._GOOGLE_MAX_CONCURRENCY)
        return loop

    def _get_google_client(self) -> httpx.AsyncClient:
        self._ensure_loop_state()
        if self._google_client is None or self._google_client.is_closed:
            self._google_client = httpx.AsyncClient(
                http2=_HTTP2_AVAILABLE,
                timeout=httpx.Timeout(connect=3.5, read=6.0, write=5.0, pool=4.0),
                follow_redirects=True,
                limits=httpx.Limits(
                    max_keepalive_connections=4,
                    max_connections=8,
                    keepalive_expiry=180.0,
                ),
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    )
                },
            )
            self._owned_google_client = self._google_client
        return self._google_client

    def _get_llm_client(self) -> httpx.AsyncClient:
        self._ensure_loop_state()
        if self._llm_client is None or self._llm_client.is_closed:
            self._llm_client = httpx.AsyncClient(
                http2=_HTTP2_AVAILABLE,
                timeout=httpx.Timeout(connect=4.5, read=14.0, write=8.0, pool=5.0),
                limits=httpx.Limits(
                    max_keepalive_connections=4,
                    max_connections=8,
                    keepalive_expiry=180.0,
                ),
            )
            self._owned_llm_client = self._llm_client
        return self._llm_client

    async def aclose(self) -> None:
        # Cancel any in-flight coalesced backing tasks cleanly before closing sockets
        groups: set[_InFlightGroup] = {
            e.group for e in self._inflight.values() if e.group is not None
        }
        self._inflight.clear()
        tasks = [g.task for g in groups if g.task is not None and not g.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        self.cache.save(force=True)
        for client in (self._google_client, self._llm_client):
            if client is not None and not client.is_closed:
                try:
                    await client.aclose()
                except Exception:
                    pass
        self._google_client = None
        self._llm_client = None
        self._owned_google_client = None
        self._owned_llm_client = None
        self._google_sem = None
        self._client_loop = None

    async def _coalesce_translate(
        self,
        keys: list[tuple],
        texts: list[str],
        fetcher: Callable[[list[str]], Awaitable[list[str]]],
    ) -> list[str]:
        """Deduplicate in-flight requests per item using 1 Future/Task per batch group."""
        if not texts:
            return []
        loop = self._ensure_loop_state()
        all_entries: list[_InFlightEntry] = []
        owned_entries: list[_InFlightEntry] = []
        owned_texts: list[str] = []

        for key, text in zip(keys, texts):
            existing = self._inflight.get(key)
            if existing is not None and (
                existing.group is None or not existing.group.done_future.cancelled()
            ):
                existing.waiters += 1
                all_entries.append(existing)
            else:
                entry = _InFlightEntry(key, len(owned_entries))
                entry.waiters = 1
                self._inflight[key] = entry
                owned_entries.append(entry)
                owned_texts.append(text)
                all_entries.append(entry)

        if owned_entries:
            done_future: asyncio.Future[list[str]] = loop.create_future()
            group = _InFlightGroup(done_future, owned_entries)
            for entry in owned_entries:
                entry.group = group

            async def _runner() -> None:
                try:
                    fetched = await fetcher(owned_texts)
                except BaseException as exc:
                    for entry in owned_entries:
                        if self._inflight.get(entry.key) is entry:
                            del self._inflight[entry.key]
                    if not done_future.done():
                        if isinstance(exc, asyncio.CancelledError) or all(
                            e.waiters <= 0 for e in owned_entries
                        ):
                            done_future.cancel()
                        else:
                            done_future.set_exception(exc)
                            done_future.exception()
                    return

                for entry in owned_entries:
                    if self._inflight.get(entry.key) is entry:
                        del self._inflight[entry.key]
                if not done_future.done():
                    n_f = len(fetched)
                    normalized_out = [
                        (fetched[i] if i < n_f and fetched[i] else orig)
                        for i, orig in enumerate(owned_texts)
                    ]
                    done_future.set_result(normalized_out)

            group.task = asyncio.create_task(_runner())

        unique_groups: list[_InFlightGroup] = []
        seen_groups: set[_InFlightGroup] = set()
        for entry in all_entries:
            g = entry.group
            if g is not None and g not in seen_groups:
                seen_groups.add(g)
                unique_groups.append(g)

        wait_tasks: list[asyncio.Task[list[str]]] = []
        try:
            if len(unique_groups) == 1:
                g0 = unique_groups[0]
                res0 = await asyncio.shield(g0.done_future)
                if len(owned_entries) == len(all_entries) and len(all_entries) == len(res0):
                    return list(res0)
                return [res0[e.index] for e in all_entries]

            async def _wait_group(grp: _InFlightGroup) -> list[str]:
                return await asyncio.shield(grp.done_future)

            wait_tasks = [asyncio.create_task(_wait_group(g)) for g in unique_groups]
            resolved_list = await asyncio.gather(*wait_tasks)
            group_results = dict(zip(unique_groups, resolved_list))
            return [group_results[e.group][e.index] for e in all_entries]  # type: ignore[index]
        except BaseException:
            if wait_tasks:
                pending = [t for t in wait_tasks if not t.done()]
                for t in pending:
                    t.cancel()
                await asyncio.gather(*wait_tasks, return_exceptions=True)
            raise
        finally:
            groups_to_check: set[_InFlightGroup] = set()
            for entry in all_entries:
                entry.waiters -= 1
                if entry.waiters <= 0 and entry.group is not None:
                    groups_to_check.add(entry.group)
            for group in groups_to_check:
                if group.task is not None and not group.task.done():
                    if all(e.waiters <= 0 for e in group.entries):
                        for e in group.entries:
                            if self._inflight.get(e.key) is e:
                                del self._inflight[e.key]
                        group.task.cancel()

    async def warmup_async(self, config: AppConfig) -> None:
        """Pre-warm HTTP/2 TLS connections across Google, Gemini, and OpenAI/Groq/Cerebras/Ollama."""
        tasks = []
        sl = _ocr_lang_to_google_sl(config.ocr_language)
        if config.provider == "google_free" or config.hybrid_fast_preview or config.tiered_routing:
            async def _warm_google() -> None:
                try:
                    await self._get_google_client().get(
                        "https://clients5.google.com/translate_a/t",
                        params=[
                            ("client", "dict-chrome-ex"),
                            ("sl", sl if sl != "auto" else "en"),
                            ("tl", config.target_language or "vi"),
                            ("q", "OK"),
                        ],
                    )
                except Exception:
                    pass
            tasks.append(_warm_google())
        if config.provider == "gemini" and config.gemini_api_key.strip():
            async def _warm_gemini() -> None:
                try:
                    model = config.gemini_model.strip() or "gemini-3.5-flash-lite"
                    await self._get_llm_client().get(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}",
                        headers={"x-goog-api-key": config.gemini_api_key.strip()},
                    )
                except Exception:
                    pass
            tasks.append(_warm_gemini())
        elif config.provider == "openai":
            async def _warm_openai() -> None:
                try:
                    base = resolve_openai_base_url(config)
                    headers = {}
                    if config.openai_api_key.strip():
                        headers["Authorization"] = f"Bearer {config.openai_api_key.strip()}"
                    await self._get_llm_client().get(f"{base}/models", headers=headers)
                except Exception:
                    pass
            tasks.append(_warm_openai())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def check_cache(
        self, texts: list[str], config: AppConfig, fallback_google: bool = False
    ) -> tuple[list[Optional[str]], dict[str, list[int]]]:
        """Resolve 2-tier cached entries (L1 exact + L2 rapidfuzz) and deduplicate misses."""
        results: list[Optional[str]] = [None] * len(texts)
        unique_missing: dict[str, list[int]] = {}
        seen_hits: dict[str, str] = {}

        use_cache = config.use_cache
        provider = config.provider
        target_lang = config.target_language
        non_google = provider != "google_free"
        tiered = config.tiered_routing and non_google

        for idx, text in enumerate(texts):
            if _should_skip_text(text):
                results[idx] = text
                continue
            norm = _normalize_text(text)
            if use_cache:
                cached = seen_hits.get(norm)
                if cached is not None:
                    results[idx] = cached
                    continue
                missing_idxs = unique_missing.get(norm)
                if missing_idxs is not None:
                    missing_idxs.append(idx)
                    continue
                hit = self.cache._get_normalized(provider, target_lang, norm)
                if hit is None and non_google and (
                    fallback_google or (tiered and is_short_ui_text(norm))
                ):
                    hit = self.cache._get_normalized("google_free", target_lang, norm)
                if hit is not None:
                    seen_hits[norm] = hit
                    results[idx] = hit
                    continue
            unique_missing.setdefault(norm, []).append(idx)
        return results, unique_missing

    def _apply_and_cache(
        self,
        texts: list[str],
        results: list[Optional[str]],
        unique_missing: dict[str, list[int]],
        translated_list: list[str],
        cache_provider: str,
        config: AppConfig,
    ) -> list[str]:
        for src, dst in zip(unique_missing.keys(), translated_list):
            final = dst.strip() if dst and dst.strip() else src
            for idx in unique_missing[src]:
                results[idx] = final
            if config.use_cache and final != src:
                self.cache.put(cache_provider, config.target_language, src, final)
        if config.use_cache:
            self.cache.save(force=False)
        return [r if r is not None else t for r, t in zip(results, texts)]

    async def translate_fast_google_async(
        self, texts: list[str], config: AppConfig
    ) -> list[str]:
        if not texts:
            return []
        results, unique_missing = self.check_cache(texts, config, fallback_google=True)
        if not unique_missing:
            self.last_ttft_ms = 0
            return [r if r is not None else t for r, t in zip(results, texts)]
        t0 = time.perf_counter()
        translated = await self._translate_google_free(
            list(unique_missing.keys()),
            config.target_language,
            source_lang=_ocr_lang_to_google_sl(config.ocr_language),
        )
        self.last_ttft_ms = int((time.perf_counter() - t0) * 1000)
        return self._apply_and_cache(
            texts, results, unique_missing, translated, "google_free", config
        )

    def _llm_dedup_prefix(self, config: AppConfig) -> tuple:
        ctx = _normalize_text(config.game_context or "")
        if config.provider == "gemini":
            model = config.gemini_model.strip() or "gemini-3.5-flash-lite"
            return ("gemini", config.target_language, model, ctx)
        base_url = resolve_openai_base_url(config)
        model = config.openai_model.strip() or "gpt-4o-mini"
        return ("openai", config.target_language, base_url, model, ctx)

    async def translate_batch_async(
        self,
        texts: list[str],
        config: AppConfig,
        on_partial: Optional[Callable[[list[str], int], None]] = None,
    ) -> list[str]:
        """Translate batch with 2-tier cache, Tiered Routing (short UI -> fast HTTP/2), and SSE streaming."""
        if not texts:
            return []
        results, unique_missing = self.check_cache(texts, config)
        if not unique_missing:
            self.last_ttft_ms = 0
            return [r if r is not None else t for r, t in zip(results, texts)]

        uniq_texts = list(unique_missing.keys())
        sl = _ocr_lang_to_google_sl(config.ocr_language)

        if config.provider == "google_free":
            t0 = time.perf_counter()
            translated = await self._translate_google_free(
                uniq_texts, config.target_language, source_lang=sl
            )
            self.last_ttft_ms = int((time.perf_counter() - t0) * 1000)
            self.last_used_model = "HTTP/2"
            return self._apply_and_cache(
                texts, results, unique_missing, translated, "google_free", config
            )

        # Tiered Routing: single-pass split of short 1-4 word UI labels vs long lines
        short_keys: list[str] = []
        long_keys: list[str] = []
        if config.tiered_routing:
            for k in uniq_texts:
                (short_keys if is_short_ui_text(k) else long_keys).append(k)
        else:
            long_keys = uniq_texts

        # Fast-path when all blocks are short UI labels
        if short_keys and not long_keys:
            t0 = time.perf_counter()
            short_tr = await self._translate_google_free(
                short_keys, config.target_language, source_lang=sl
            )
            self.last_ttft_ms = int((time.perf_counter() - t0) * 1000)
            self.last_used_model = "Tier1-Fast"
            sub_map = {k: unique_missing[k] for k in short_keys}
            return self._apply_and_cache(
                texts, results, sub_map, short_tr, "google_free", config
            )

        # Shared live overlay state so Tier-1 completion and LLM streaming never clobber each other
        live_out = [r if r is not None else t for r, t in zip(results, texts)]
        last_sent: Optional[list[str]] = None
        caller_active = True

        def _emit_live(ttft_ms: int) -> None:
            nonlocal last_sent
            if on_partial is None or not caller_active:
                return
            snap = list(live_out)
            if snap != last_sent:
                last_sent = snap
                on_partial(snap, ttft_ms)

        def _make_llm_partial(owned_texts: list[str]) -> PartialCallback:
            owned_indices = [unique_missing[k] for k in owned_texts]
            n_owned = len(owned_indices)

            def _handle_llm_partial(mapping: dict[str, str], ttft_ms: int) -> None:
                if on_partial is None or not caller_active or not mapping:
                    return
                changed = False
                for idx_str, val in mapping.items():
                    if idx_str.isascii() and idx_str.isdigit():
                        li = int(idx_str)
                        if 0 <= li < n_owned and val:
                            for orig_i in owned_indices[li]:
                                if live_out[orig_i] != val:
                                    live_out[orig_i] = val
                                    changed = True
                if changed:
                    _emit_live(ttft_ms)

            return _handle_llm_partial

        async def _run_short() -> list[str]:
            if not short_keys:
                return []
            tr = await self._translate_google_free(
                short_keys, config.target_language, source_lang=sl
            )
            changed = False
            for src, dst in zip(short_keys, tr):
                final = dst.strip() if dst and dst.strip() else src
                for orig_i in unique_missing[src]:
                    results[orig_i] = final
                    if live_out[orig_i] != final:
                        live_out[orig_i] = final
                        changed = True
                if config.use_cache and final != src:
                    self.cache.put("google_free", config.target_language, src, final)
            if changed:
                _emit_live(0)
            return tr

        dedup_prefix = self._llm_dedup_prefix(config)
        llm_keys = [(*dedup_prefix, k) for k in long_keys]

        async def _fetch_llm(owned_texts: list[str]) -> list[str]:
            partial_cb = (
                _make_llm_partial(owned_texts)
                if (config.stream_llm and on_partial is not None)
                else None
            )
            if config.provider == "gemini":
                if partial_cb is not None:
                    return await self._translate_gemini_stream(
                        owned_texts, config, on_partial=partial_cb
                    )
                return await self._translate_gemini(owned_texts, config)
            if partial_cb is not None:
                return await self._translate_openai_stream(
                    owned_texts, config, on_partial=partial_cb
                )
            return await self._translate_openai(owned_texts, config)

        async def _run_long() -> list[str]:
            return await self._coalesce_translate(llm_keys, long_keys, _fetch_llm)

        try:
            if short_keys:
                short_task = asyncio.create_task(_run_short())
                long_task = asyncio.create_task(_run_long())
                try:
                    long_tr = await long_task
                except BaseException:
                    if not short_task.done():
                        short_task.cancel()
                    await asyncio.gather(short_task, return_exceptions=True)
                    raise
                try:
                    await short_task
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Keep valid LLM translation if Tier-1 Google short endpoint had a transient blip
                    pass
            else:
                long_tr = await _run_long()
        finally:
            caller_active = False

        long_map = {k: unique_missing[k] for k in long_keys}
        return self._apply_and_cache(
            texts, results, long_map, long_tr, config.provider, config
        )

    async def _translate_google_chunk(
        self,
        client: httpx.AsyncClient,
        chunk: list[str],
        target_lang: str,
        source_lang: str = "auto",
    ) -> list[str]:
        params = [
            ("client", "dict-chrome-ex"),
            ("sl", source_lang),
            ("tl", target_lang),
            *(("q", t) for t in chunk),
        ]
        sem = self._google_sem
        for attempt in range(2):
            try:
                if sem is not None:
                    async with sem:
                        resp = await client.get(
                            "https://clients5.google.com/translate_a/t", params=params
                        )
                else:
                    resp = await client.get(
                        "https://clients5.google.com/translate_a/t", params=params
                    )
                if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                    await asyncio.sleep(_parse_retry_after(resp, default=0.2, cap=0.8))
                    continue
                resp.raise_for_status()
                parsed = _parse_google_t_response(resp.json(), chunk)
                if parsed is not None:
                    return parsed
                raise ValueError("Unexpected Google translate_a/t payload shape")
            except (httpx.TimeoutException, httpx.TransportError):
                if attempt == 0:
                    await asyncio.sleep(0.15)
                    continue
                raise
        raise RuntimeError("Google translate_a/t chunk failed")

    async def _translate_google_single_fallback(
        self,
        client: httpx.AsyncClient,
        chunk: list[str],
        target_lang: str,
        source_lang: str = "auto",
    ) -> list[str]:
        sem = self._google_sem

        async def _one(text: str) -> str:
            params = {
                "client": "gtx",
                "sl": source_lang,
                "tl": target_lang,
                "dt": "t",
                "q": text,
            }
            for attempt in range(2):
                try:
                    if sem is not None:
                        async with sem:
                            resp = await client.get(
                                "https://translate.googleapis.com/translate_a/single",
                                params=params,
                            )
                    else:
                        resp = await client.get(
                            "https://translate.googleapis.com/translate_a/single",
                            params=params,
                        )
                    if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                        await asyncio.sleep(_parse_retry_after(resp, default=0.2, cap=0.8))
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    if isinstance(data, list) and data and isinstance(data[0], list):
                        joined = "".join(part[0] for part in data[0] if part and part[0])
                        return joined or text
                    return text
                except (httpx.TimeoutException, httpx.TransportError):
                    if attempt == 0:
                        await asyncio.sleep(0.15)
                        continue
                    raise
            return text

        if len(chunk) == 1:
            return [await _one(chunk[0])]
        return list(await asyncio.gather(*(_one(t) for t in chunk)))

    async def _translate_google_free_uncached(
        self, texts: list[str], target_lang: str, source_lang: str = "auto"
    ) -> list[str]:
        if not texts:
            return []
        client = self._get_google_client()
        chunks = _pack_google_chunks(texts)

        async def _run_chunk(chunk: list[str]) -> list[str]:
            try:
                return await self._translate_google_chunk(client, chunk, target_lang, source_lang)
            except asyncio.CancelledError:
                raise
            except Exception:
                return await self._translate_google_single_fallback(
                    client, chunk, target_lang, source_lang
                )

        if len(chunks) == 1:
            return await _run_chunk(chunks[0])
        chunk_results = await asyncio.gather(*(_run_chunk(c) for c in chunks))
        return [item for sub in chunk_results for item in sub]

    async def _translate_google_free(
        self, texts: list[str], target_lang: str, source_lang: str = "auto"
    ) -> list[str]:
        if not texts:
            return []
        keys = [("google_free", target_lang, source_lang, t) for t in texts]
        return await self._coalesce_translate(
            keys,
            texts,
            lambda missing: self._translate_google_free_uncached(
                missing, target_lang, source_lang
            ),
        )

    def _gemini_payload(self, texts: list[str], config: AppConfig, model: str) -> tuple[dict, dict]:
        lines_in = "\n".join(f"{i}|{t.replace(chr(10), ' ')}" for i, t in enumerate(texts))
        # Vietnamese diacritics + optional minimal thinking need headroom so output never truncates
        est_tokens = max(384, min(2048, sum(len(t) for t in texts) * 4))
        gen_cfg: dict = {"temperature": 0.1, "maxOutputTokens": est_tokens}
        m_low = model.lower()
        if "flash-lite" in m_low and m_low not in self._no_thinking_models:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "minimal"}
        body = {
            "systemInstruction": {"parts": [{"text": _build_compact_system_prompt(config)}]},
            "contents": [{"role": "user", "parts": [{"text": lines_in}]}],
            "generationConfig": gen_cfg,
        }
        return body, gen_cfg

    @staticmethod
    def _gemini_endpoints(api_key: str, stream: bool) -> list[tuple[str, str]]:
        action = "streamGenerateContent?alt=sse" if stream else "generateContent"
        endpoints = [
            ("AI Studio", f"https://generativelanguage.googleapis.com/v1beta/models/{{model}}:{action}"),
        ]
        if api_key.startswith("AQ."):
            endpoints.append(
                ("Vertex AI Express", f"https://aiplatform.googleapis.com/v1/publishers/google/models/{{model}}:{action}")
            )
        return endpoints

    @staticmethod
    def _api_key_tag(api_key: str) -> bytes:
        return hashlib.blake2b(api_key.encode("utf-8"), digest_size=8).digest()

    def _ordered_gemini_endpoints(self, api_key: str, stream: bool) -> list[tuple[str, str]]:
        endpoints = self._gemini_endpoints(api_key, stream)
        if len(endpoints) <= 1 or not self._failed_gemini_endpoints:
            return endpoints
        now = time.monotonic()
        key_tag = self._api_key_tag(api_key)
        active = [
            ep
            for ep in endpoints
            if (ts := self._failed_gemini_endpoints.get((key_tag, ep[0]))) is None
            or (now - ts) >= self._STICKY_HINT_TTL_S
        ]
        return active if active else endpoints

    def _ordered_gemini_candidates(self, ep_name: str, primary_model: str) -> list[str]:
        candidates = [primary_model, *(m for m in GEMINI_FALLBACK_MODELS if m != primary_model)]
        if not self._dead_gemini_models:
            return candidates
        now = time.monotonic()
        alive = [
            m
            for m in candidates
            if (ts := self._dead_gemini_models.get((ep_name, m))) is None
            or (now - ts) >= self._STICKY_HINT_TTL_S
        ]
        return alive if alive else candidates

    @staticmethod
    def _extract_gemini_text_from_parts(parts: object) -> str:
        if not isinstance(parts, list) or not parts:
            return ""
        # Exclude Gemini thinking parts ({"thought": true, "text": "..."}) from visible translation
        out: list[str] = []
        for p in parts:
            if isinstance(p, dict) and not p.get("thought"):
                txt = p.get("text")
                if txt:
                    out.append(txt)
        return "".join(out)

    @staticmethod
    async def _consume_gemini_sse(
        resp: httpx.Response,
        parser: _IncrementalStreamParser,
        t0: float,
        on_partial: Optional[PartialCallback],
    ) -> int:
        ttft_ms = 0
        last_emit_t = 0.0
        async for line in resp.aiter_lines():
            if not line or not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                data = json.loads(payload)
            except Exception:
                continue
            cands = data.get("candidates")
            if not cands or not isinstance(cands[0], dict):
                continue
            content = cands[0].get("content")
            if not isinstance(content, dict):
                continue
            chunk_txt = MultiApiTranslator._extract_gemini_text_from_parts(content.get("parts"))
            if not chunk_txt:
                continue
            if not parser.feed(chunk_txt):
                continue
            if ttft_ms == 0:
                ttft_ms = int((time.perf_counter() - t0) * 1000)
            if on_partial is not None and parser.is_dirty:
                now = time.perf_counter()
                if last_emit_t == 0.0 or (now - last_emit_t) >= 0.045:
                    partial_map = parser.get_partial()
                    if partial_map:
                        on_partial(partial_map, ttft_ms)
                        last_emit_t = now
        return ttft_ms

    async def _translate_gemini_stream(
        self,
        texts: list[str],
        config: AppConfig,
        on_partial: Optional[PartialCallback] = None,
    ) -> list[str]:
        api_key = config.gemini_api_key.strip()
        if not api_key:
            raise ValueError("Chưa nhập Gemini / Vertex AI API Key trong Cài đặt.")

        primary_model = config.gemini_model.strip() or "gemini-3.5-flash-lite"
        headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
        endpoints = self._ordered_gemini_endpoints(api_key, stream=True)
        key_tag = self._api_key_tag(api_key)

        client = self._get_llm_client()
        last_err: Optional[str] = None
        for ep_name, ep_tpl in endpoints:
            ep_auth_failed = False
            candidates = self._ordered_gemini_candidates(ep_name, primary_model)
            for m_idx, model in enumerate(candidates):
                url = ep_tpl.format(model=model)
                body, gen_cfg = self._gemini_payload(texts, config, model)
                max_attempts = 2 if m_idx == 0 else 1
                for attempt in range(max_attempts):
                    t0 = time.perf_counter()
                    ttft_ms = 0
                    parser = _IncrementalStreamParser(len(texts))
                    retry_no_thinking = False
                    try:
                        async with client.stream("POST", url, headers=headers, json=body) as resp:
                            if resp.status_code == 400 and "thinkingConfig" in gen_cfg:
                                await resp.aread()
                                gen_cfg.pop("thinkingConfig", None)
                                self._no_thinking_models.add(model.lower())
                                retry_no_thinking = True
                            elif resp.status_code != 200:
                                raw_err = (await resp.aread()).decode("utf-8", "ignore")
                                last_err = _format_api_error(resp, f"{ep_name} / {model}", raw_err)
                                if resp.status_code in (401, 403):
                                    self._failed_gemini_endpoints[(key_tag, ep_name)] = time.monotonic()
                                    ep_auth_failed = True
                                    break
                                if resp.status_code == 404:
                                    self._dead_gemini_models[(ep_name, model)] = time.monotonic()
                                    break
                                if resp.status_code in (429, 500, 502, 503):
                                    if attempt + 1 < max_attempts:
                                        await asyncio.sleep(_parse_retry_after(resp, default=0.45))
                                        continue
                                    break
                                raise RuntimeError(last_err)
                            else:
                                ttft_ms = await self._consume_gemini_sse(resp, parser, t0, on_partial)
                    except (httpx.TimeoutException, httpx.TransportError):
                        parser.clear()
                        last_err = f"Timeout ({ep_name} / {model})"
                        continue
                    except BaseException:
                        parser.clear()
                        raise

                    if retry_no_thinking:
                        # Retry once immediately without thinkingConfig using same throttled O(N) parser
                        parser.clear()
                        t0 = time.perf_counter()
                        try:
                            async with client.stream("POST", url, headers=headers, json=body) as resp2:
                                if resp2.status_code == 200:
                                    ttft_ms = await self._consume_gemini_sse(
                                        resp2, parser, t0, on_partial
                                    )
                                else:
                                    raw_err = (await resp2.aread()).decode("utf-8", "ignore")
                                    last_err = _format_api_error(resp2, f"{ep_name} / {model}", raw_err)
                                    break
                        except (httpx.TimeoutException, httpx.TransportError):
                            parser.clear()
                            last_err = f"Timeout ({ep_name} / {model})"
                            continue
                        except BaseException:
                            parser.clear()
                            raise

                    if parser.has_any_input:
                        mapping = parser.finalize()
                        self.last_used_model = model
                        self.last_ttft_ms = ttft_ms or int((time.perf_counter() - t0) * 1000)
                        return [mapping.get(str(i), t) for i, t in enumerate(texts)]
                    parser.clear()
                if ep_auth_failed:
                    break
            if not ep_auth_failed:
                break

        raise RuntimeError(last_err or "Không thể kết nối Gemini API.")

    async def _translate_gemini(
        self, texts: list[str], config: AppConfig
    ) -> list[str]:
        api_key = config.gemini_api_key.strip()
        if not api_key:
            raise ValueError("Chưa nhập Gemini / Vertex AI API Key trong Cài đặt.")

        primary_model = config.gemini_model.strip() or "gemini-3.5-flash-lite"
        headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
        endpoints = self._ordered_gemini_endpoints(api_key, stream=False)
        key_tag = self._api_key_tag(api_key)

        client = self._get_llm_client()
        last_err: Optional[str] = None
        for ep_name, ep_tpl in endpoints:
            ep_auth_failed = False
            candidates = self._ordered_gemini_candidates(ep_name, primary_model)
            for m_idx, model in enumerate(candidates):
                url = ep_tpl.format(model=model)
                body, gen_cfg = self._gemini_payload(texts, config, model)
                max_attempts = 2 if m_idx == 0 else 1
                for attempt in range(max_attempts):
                    t0 = time.perf_counter()
                    try:
                        resp = await client.post(url, headers=headers, json=body)
                        if resp.status_code == 400 and "thinkingConfig" in gen_cfg:
                            gen_cfg.pop("thinkingConfig", None)
                            self._no_thinking_models.add(model.lower())
                            resp = await client.post(url, headers=headers, json=body)
                    except (httpx.TimeoutException, httpx.TransportError):
                        last_err = f"Timeout ({ep_name} / {model})"
                        continue

                    if resp.status_code == 200:
                        data = resp.json()
                        cands = data.get("candidates") or []
                        content = cands[0].get("content", {}) if cands and isinstance(cands[0], dict) else {}
                        raw_text = self._extract_gemini_text_from_parts(
                            content.get("parts") if isinstance(content, dict) else None
                        )
                        mapping = _parse_pipe_or_json(raw_text, len(texts))
                        self.last_used_model = model
                        self.last_ttft_ms = int((time.perf_counter() - t0) * 1000)
                        return [mapping.get(str(i), t) for i, t in enumerate(texts)]

                    last_err = _format_api_error(resp, f"{ep_name} / {model}")
                    if resp.status_code in (401, 403):
                        self._failed_gemini_endpoints[(key_tag, ep_name)] = time.monotonic()
                        ep_auth_failed = True
                        break
                    if resp.status_code == 404:
                        self._dead_gemini_models[(ep_name, model)] = time.monotonic()
                        break
                    if resp.status_code in (429, 500, 502, 503):
                        if attempt + 1 < max_attempts:
                            await asyncio.sleep(_parse_retry_after(resp, default=0.45))
                            continue
                        break
                    raise RuntimeError(last_err)
                if ep_auth_failed:
                    break
            if not ep_auth_failed:
                break

        raise RuntimeError(last_err or "Không thể kết nối Gemini API.")

    @staticmethod
    def _openai_payload(
        texts: list[str], config: AppConfig, base_url: str, model: str, stream: bool
    ) -> dict:
        lines_in = "\n".join(f"{i}|{t.replace(chr(10), ' ')}" for i, t in enumerate(texts))
        is_qwen3 = "qwen-3" in model.lower() or "qwen3" in model.lower()
        system_msg = _build_compact_system_prompt(config, is_qwen3=is_qwen3)
        est_tokens = max(256, min(1536, sum(len(t) for t in texts) * 3))
        payload: dict = {
            "model": model,
            "temperature": 0.1,
            "max_tokens": est_tokens,
            "stream": stream,
            "messages": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": lines_in},
            ],
        }
        # Local Ollama / llama.cpp: keep KV-cache hot in memory
        if "localhost" in base_url or "127.0.0.1" in base_url:
            payload["keep_alive"] = "15m"
        return payload

    async def _translate_openai_stream(
        self,
        texts: list[str],
        config: AppConfig,
        on_partial: Optional[PartialCallback] = None,
    ) -> list[str]:
        api_key = config.openai_api_key.strip()
        base_url = resolve_openai_base_url(config)
        model = config.openai_model.strip() or "gpt-4o-mini"

        if not api_key and "localhost" not in base_url and "127.0.0.1" not in base_url:
            raise ValueError("Chưa nhập OpenAI / Groq / Cerebras API Key trong Cài đặt.")

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload = self._openai_payload(texts, config, base_url, model, stream=True)
        client = self._get_llm_client()
        url = f"{base_url}/chat/completions"
        last_err: Optional[str] = None

        for attempt in range(2):
            t0 = time.perf_counter()
            ttft_ms = 0
            parser = _IncrementalStreamParser(len(texts))
            last_emit_t = 0.0
            try:
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    if resp.status_code != 200:
                        raw_err = (await resp.aread()).decode("utf-8", "ignore")
                        last_err = _format_api_error(resp, model, raw_err)
                        if resp.status_code in (429, 500, 502, 503) and attempt == 0:
                            await asyncio.sleep(_parse_retry_after(resp, default=0.35))
                            continue
                        raise RuntimeError(last_err)
                    async for line in resp.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if not data_str:
                            continue
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except Exception:
                            continue
                        choices = chunk.get("choices")
                        if not choices or not isinstance(choices[0], dict):
                            continue
                        delta_obj = choices[0].get("delta")
                        if not isinstance(delta_obj, dict):
                            continue
                        delta = delta_obj.get("content") or ""
                        if not delta:
                            continue
                        if not parser.feed(delta):
                            continue
                        if ttft_ms == 0:
                            ttft_ms = int((time.perf_counter() - t0) * 1000)
                        if on_partial is not None and parser.is_dirty:
                            now = time.perf_counter()
                            if last_emit_t == 0.0 or (now - last_emit_t) >= 0.045:
                                partial_map = parser.get_partial()
                                if partial_map:
                                    on_partial(partial_map, ttft_ms)
                                    last_emit_t = now
                mapping = parser.finalize()
                self.last_used_model = model
                self.last_ttft_ms = ttft_ms or int((time.perf_counter() - t0) * 1000)
                return [mapping.get(str(i), t) for i, t in enumerate(texts)]
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                had_visible = parser.has_visible
                parser.clear()
                last_err = f"Timeout/Transport ({model}): {exc}"
                if attempt == 0 and not had_visible:
                    await asyncio.sleep(0.25)
                    continue
                raise RuntimeError(last_err) from exc
            finally:
                parser.clear()

        raise RuntimeError(last_err or f"Không thể kết nối API ({model}).")

    async def _translate_openai(
        self, texts: list[str], config: AppConfig
    ) -> list[str]:
        api_key = config.openai_api_key.strip()
        base_url = resolve_openai_base_url(config)
        model = config.openai_model.strip() or "gpt-4o-mini"

        if not api_key and "localhost" not in base_url and "127.0.0.1" not in base_url:
            raise ValueError("Chưa nhập OpenAI / Groq / Cerebras API Key trong Cài đặt.")

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload = self._openai_payload(texts, config, base_url, model, stream=False)
        client = self._get_llm_client()
        url = f"{base_url}/chat/completions"
        last_err: Optional[str] = None

        for attempt in range(2):
            t0 = time.perf_counter()
            try:
                resp = await client.post(url, headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_err = f"Timeout/Transport ({model}): {exc}"
                if attempt == 0:
                    await asyncio.sleep(0.25)
                    continue
                raise RuntimeError(last_err) from exc

            if resp.status_code == 200:
                data = resp.json()
                choices = data.get("choices") or []
                msg = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
                raw_text = msg.get("content", "") if isinstance(msg, dict) else ""
                mapping = _parse_pipe_or_json(raw_text or "", len(texts))
                self.last_used_model = model
                self.last_ttft_ms = int((time.perf_counter() - t0) * 1000)
                return [mapping.get(str(i), t) for i, t in enumerate(texts)]

            last_err = _format_api_error(resp, model)
            if resp.status_code in (429, 500, 502, 503) and attempt == 0:
                await asyncio.sleep(_parse_retry_after(resp, default=0.35))
                continue
            raise RuntimeError(last_err)

        raise RuntimeError(last_err or f"Không thể kết nối API ({model}).")
