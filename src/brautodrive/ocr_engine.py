"""In-process libtesseract OCR backend (ctypes) and per-region pixel-diff cache."""

from __future__ import annotations

import atexit
import ctypes
import ctypes.util
import os
import queue
import sys
import threading
import time
from typing import Any, Callable, Optional

from PIL import Image, ImageChops

try:
    import pytesseract
except ImportError:
    pytesseract = None  # type: ignore[assignment]


def _find_libtesseract() -> tuple[Optional[str], Optional[str]]:
    """Return ``(library_path, tessdata_dir_or_None)`` for libtesseract, or ``(None, None)``."""
    if sys.platform == "win32":
        tess_cmd = getattr(getattr(pytesseract, "pytesseract", None), "tesseract_cmd", "") or ""
        search_dirs: list[str] = []
        if tess_cmd and os.path.isabs(tess_cmd) and os.path.exists(tess_cmd):
            search_dirs.append(os.path.dirname(tess_cmd))
        if hasattr(sys, "_MEIPASS"):
            search_dirs.append(os.path.join(sys._MEIPASS, "Tesseract-OCR"))
        if getattr(sys, "frozen", False):
            search_dirs.append(os.path.join(os.path.dirname(sys.executable), "Tesseract-OCR"))
        search_dirs.append(r"C:\Program Files\Tesseract-OCR")

        dll_names = (
            "libtesseract-5.dll",
            "tesseract55.dll",
            "tesseract54.dll",
            "tesseract53.dll",
            "tesseract50.dll",
            "libtesseract-4.dll",
        )
        for d in search_dirs:
            if not d or not os.path.isdir(d):
                continue
            for name in dll_names:
                cand = os.path.join(d, name)
                if os.path.isfile(cand):
                    td = os.path.join(d, "tessdata")
                    return cand, (td if os.path.isdir(td) else None)
        found = ctypes.util.find_library("libtesseract-5") or ctypes.util.find_library("tesseract")
        return found, None

    # Linux / macOS
    for cand in (
        ctypes.util.find_library("tesseract"),
        "libtesseract.so.5",
        "libtesseract.so.4",
        "libtesseract.so",
    ):
        if cand:
            return cand, None
    return None, None


class _CtypesTesseract:
    """Thread-safe in-process Tesseract wrapper backed by libtesseract C API."""

    def __init__(self, lib_path: str, tessdata_dir: Optional[str] = None, lang: str = "eng"):
        # Avoid OpenMP multi-thread synchronization overhead on tiny HUD crops
        os.environ.setdefault("OMP_THREAD_LIMIT", "1")
        self._dll_dir = None
        if sys.platform == "win32" and os.path.isabs(lib_path):
            dll_dir = os.path.dirname(lib_path)
            if hasattr(os, "add_dll_directory"):
                self._dll_dir = os.add_dll_directory(dll_dir)
        lib = ctypes.CDLL(lib_path)
        self._lib = lib
        self._lock = threading.Lock()
        self._api = None
        self._last_psm: Optional[int] = None
        self._last_whitelist: Optional[str] = None

        lib.TessBaseAPICreate.restype = ctypes.c_void_p
        lib.TessBaseAPIDelete.argtypes = [ctypes.c_void_p]
        lib.TessBaseAPIInit3.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
        lib.TessBaseAPIInit3.restype = ctypes.c_int
        lib.TessBaseAPISetVariable.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
        lib.TessBaseAPISetVariable.restype = ctypes.c_bool
        lib.TessBaseAPISetPageSegMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.TessBaseAPISetImage.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        lib.TessBaseAPISetSourceResolution.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.TessBaseAPIGetUTF8Text.argtypes = [ctypes.c_void_p]
        lib.TessBaseAPIGetUTF8Text.restype = ctypes.c_void_p
        self._has_mean_conf = hasattr(lib, "TessBaseAPIMeanTextConf")
        if self._has_mean_conf:
            lib.TessBaseAPIMeanTextConf.argtypes = [ctypes.c_void_p]
            lib.TessBaseAPIMeanTextConf.restype = ctypes.c_int
        lib.TessBaseAPIClear.argtypes = [ctypes.c_void_p]
        lib.TessDeleteText.argtypes = [ctypes.c_void_p]

        api = lib.TessBaseAPICreate()
        if not api:
            raise RuntimeError("TessBaseAPICreate returned NULL")
        td_bytes = tessdata_dir.encode("utf-8") if tessdata_dir else None
        rc = lib.TessBaseAPIInit3(api, td_bytes, lang.encode("utf-8"))
        if rc != 0:
            lib.TessBaseAPIDelete(api)
            raise RuntimeError(f"TessBaseAPIInit3 failed (rc={rc})")

        # Disable English dictionary beam search (faster & avoids mangling HUD numbers/units)
        lib.TessBaseAPISetVariable(api, b"load_system_dawg", b"0")
        lib.TessBaseAPISetVariable(api, b"load_freq_dawg", b"0")
        lib.TessBaseAPISetVariable(api, b"debug_file", b"NUL" if sys.platform == "win32" else b"/dev/null")
        self._api = api

    def recognize_with_conf(self, img: Image.Image, psm: int = 7, whitelist: str = "") -> tuple[str, int]:
        g = img if img.mode == "L" else img.convert("L")
        w, h = g.size
        if w <= 0 or h <= 0:
            return "", 0
        buf = g.tobytes()
        lib = self._lib
        psm_i = int(psm)
        with self._lock:
            if not self._api:
                return "", 0
            if self._last_psm != psm_i:
                lib.TessBaseAPISetPageSegMode(self._api, psm_i)
                self._last_psm = psm_i
            if self._last_whitelist != whitelist:
                lib.TessBaseAPISetVariable(self._api, b"tessedit_char_whitelist", whitelist.encode("utf-8"))
                self._last_whitelist = whitelist
            lib.TessBaseAPISetImage(self._api, buf, w, h, 1, w)
            lib.TessBaseAPISetSourceResolution(self._api, 300)
            ptr = lib.TessBaseAPIGetUTF8Text(self._api)
            conf = int(lib.TessBaseAPIMeanTextConf(self._api)) if (ptr and self._has_mean_conf) else -1
            try:
                txt = ctypes.string_at(ptr).decode("utf-8", errors="replace") if ptr else ""
            finally:
                if ptr:
                    lib.TessDeleteText(ptr)
                lib.TessBaseAPIClear(self._api)
        return txt.strip(), conf

    def recognize(self, img: Image.Image, psm: int = 7, whitelist: str = "") -> str:
        txt, _ = self.recognize_with_conf(img, psm=psm, whitelist=whitelist)
        return txt

    def close(self) -> None:
        with self._lock:
            if self._api:
                try:
                    self._lib.TessBaseAPIDelete(self._api)
                except Exception:
                    pass
                self._api = None
            if self._dll_dir is not None:
                try:
                    self._dll_dir.close()
                except Exception:
                    pass
                self._dll_dir = None


class _CtypesTesseractPool:
    """Thread-safe pool of in-process ``_CtypesTesseract`` workers for concurrent HUD OCR."""

    def __init__(
        self,
        lib_path: str,
        tessdata_dir: Optional[str] = None,
        lang: str = "eng",
        max_workers: int = 2,
    ) -> None:
        self._lib_path = lib_path
        self._tessdata_dir = tessdata_dir
        self._lang = lang
        self._max_workers = max(1, int(max_workers))
        self._pool: queue.LifoQueue[_CtypesTesseract] = queue.LifoQueue()
        self._all: list[_CtypesTesseract] = []
        self._create_lock = threading.Lock()
        self._closed = False
        # Eagerly create 1 worker so init failures surface immediately
        first = _CtypesTesseract(lib_path, tessdata_dir=tessdata_dir, lang=lang)
        self._all.append(first)
        self._pool.put(first)

    def _acquire(self) -> Optional[_CtypesTesseract]:
        if self._closed:
            return None
        try:
            return self._pool.get_nowait()
        except queue.Empty:
            pass
        with self._create_lock:
            if self._closed:
                return None
            if len(self._all) < self._max_workers:
                worker = _CtypesTesseract(self._lib_path, tessdata_dir=self._tessdata_dir, lang=self._lang)
                self._all.append(worker)
                return worker
        return self._pool.get()

    def _release(self, worker: _CtypesTesseract) -> None:
        if self._closed:
            worker.close()
        else:
            self._pool.put(worker)

    def recognize_with_conf(self, img: Image.Image, psm: int = 7, whitelist: str = "") -> tuple[str, int]:
        worker = self._acquire()
        if worker is None:
            return "", 0
        try:
            return worker.recognize_with_conf(img, psm=psm, whitelist=whitelist)
        finally:
            self._release(worker)

    def recognize(self, img: Image.Image, psm: int = 7, whitelist: str = "") -> str:
        txt, _ = self.recognize_with_conf(img, psm=psm, whitelist=whitelist)
        return txt

    def close(self) -> None:
        with self._create_lock:
            self._closed = True
            workers = list(self._all)
            self._all.clear()
        while True:
            try:
                self._pool.get_nowait()
            except queue.Empty:
                break
        for w in workers:
            w.close()


_ENGINE_LOCK = threading.Lock()
_ENGINE: Optional[_CtypesTesseractPool] = None
_ENGINE_INIT_TRIED = False


def get_ocr_engine() -> Optional[_CtypesTesseractPool]:
    """Lazily initialize and return the in-process libtesseract engine pool, or None if unavailable."""
    global _ENGINE, _ENGINE_INIT_TRIED
    if os.environ.get("BRAUTODRIVE_OCR_BACKEND", "").strip().lower() == "pytesseract":
        return None
    if _ENGINE_INIT_TRIED:
        return _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE_INIT_TRIED:
            return _ENGINE
        _ENGINE_INIT_TRIED = True
        try:
            lib_path, td_dir = _find_libtesseract()
            if lib_path:
                try:
                    n_workers = max(1, min(4, int(os.environ.get("BRAUTODRIVE_OCR_WORKERS", "2"))))
                except ValueError:
                    n_workers = 2
                _ENGINE = _CtypesTesseractPool(
                    lib_path, tessdata_dir=td_dir, lang="eng", max_workers=n_workers
                )
        except Exception:
            _ENGINE = None
        return _ENGINE


def reset_ocr_engine() -> None:
    """Close and reset the cached OCR engine (useful after reconfiguring Tesseract path or in tests)."""
    global _ENGINE, _ENGINE_INIT_TRIED
    with _ENGINE_LOCK:
        if _ENGINE is not None:
            _ENGINE.close()
            _ENGINE = None
        _ENGINE_INIT_TRIED = False


atexit.register(reset_ocr_engine)


def ocr_recognize_with_conf(img: Image.Image, psm: int = 7, whitelist: str = "") -> tuple[str, int]:
    """Run OCR and return ``(text, mean_confidence_0_to_100_or_neg1)``."""
    eng = get_ocr_engine()
    if eng is not None:
        if hasattr(eng, "recognize_with_conf"):
            return eng.recognize_with_conf(img, psm=psm, whitelist=whitelist)
        return eng.recognize(img, psm=psm, whitelist=whitelist), -1
    if pytesseract is None:
        raise RuntimeError("Neither libtesseract nor pytesseract is available")
    cfg = f"--psm {psm}" + (f" -c tessedit_char_whitelist={whitelist}" if whitelist else "")
    return pytesseract.image_to_string(img, config=cfg).strip(), -1


def ocr_recognize(img: Image.Image, psm: int = 7, whitelist: str = "") -> str:
    """Run OCR on a preprocessed PIL image using in-process libtesseract, falling back to pytesseract."""
    txt, _ = ocr_recognize_with_conf(img, psm=psm, whitelist=whitelist)
    return txt


def _images_similar(
    prev_l: Image.Image,
    prev_bytes: bytes,
    cur_l: Image.Image,
    cur_bytes: bytes,
    mad_thresh: float = 1.5,
    px_diff_thresh: int = 18,
    max_changed_ratio: float = 0.005,
) -> bool:
    """Fast check whether two grayscale crops are visually identical (for OCR caching).

    Uses an exact-bytes fast path first (~5 us), then falls back to Pillow C-level
    difference histogram so tiny compression/AA jitter doesn't bust the cache while
    even a single digit change (>0.5% pixels shifting by >=18) always invalidates it.
    """
    if prev_l.size != cur_l.size:
        return False
    if prev_bytes == cur_bytes:
        return True
    diff = ImageChops.difference(prev_l, cur_l)
    hist = diff.histogram()
    total = prev_l.width * prev_l.height
    if total <= 0:
        return True
    changed = sum(hist[px_diff_thresh:])
    if (changed / total) > max_changed_ratio:
        return False
    weighted = sum(i * c for i, c in enumerate(hist))
    return (weighted / total) <= mad_thresh


class RegionOCRCache:
    """Per-region pixel-diff cache to skip redundant OCR when a HUD crop has not changed."""

    def __init__(
        self,
        max_age_s: float = 2.0,
        mad_thresh: float = 1.5,
        px_diff_thresh: int = 18,
        max_changed_ratio: float = 0.005,
    ):
        self.max_age_s = float(max_age_s)
        self.mad_thresh = float(mad_thresh)
        self.px_diff_thresh = int(px_diff_thresh)
        self.max_changed_ratio = float(max_changed_ratio)
        # key -> (prev_l, prev_bytes, timestamp, cached_result)
        self._lock = threading.Lock()
        self._entries: dict[Any, tuple[Image.Image, bytes, float, Any]] = {}
        self.hits = 0
        self.misses = 0

    def clear(self, key: Any = None) -> None:
        with self._lock:
            if key is None:
                self._entries.clear()
            else:
                self._entries.pop(key, None)

    def get_or_compute(
        self,
        key: Any,
        img: Image.Image,
        compute_fn: Callable[[Image.Image], Any],
        now: Optional[float] = None,
        max_age_s: Optional[float] = None,
    ) -> Any:
        t = time.monotonic() if now is None else now
        eff_max_age = self.max_age_s if max_age_s is None else float(max_age_s)
        cur_l = img if img.mode == "L" else img.convert("L")
        cur_bytes = cur_l.tobytes()
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                prev_l, prev_bytes, prev_t, prev_res = entry
                if (t - prev_t) <= eff_max_age and _images_similar(
                    prev_l,
                    prev_bytes,
                    cur_l,
                    cur_bytes,
                    mad_thresh=self.mad_thresh,
                    px_diff_thresh=self.px_diff_thresh,
                    max_changed_ratio=self.max_changed_ratio,
                ):
                    self.hits += 1
                    return prev_res
            self.misses += 1
        res = compute_fn(img)
        with self._lock:
            self._entries[key] = (cur_l, cur_bytes, t, res)
        return res
