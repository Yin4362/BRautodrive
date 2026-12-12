"""Cross-platform screen/window capture backends (Win32 PrintWindow, PipeWire Wayland, DXGI, mss)."""

from __future__ import annotations

import ctypes
import os
import random
import sys
import threading
import time
from typing import Optional

from PIL import Image


class _CroppedFrame:
    """Virtual full-screen frame backed by one or more small grabbed screen strips.

    Implements ``.width``, ``.height``, and ``.crop((x1, y1, x2, y2))`` so existing
    ``grab_rgb(..., frame=frame)`` callers work transparently while grabbing <5% of
    the screen pixels on Windows via GDI/mss.
    """

    def __init__(
        self,
        screen_size: tuple[int, int],
        strips: list[tuple[int, int, int, int, Image.Image]],
        fallback_grab=None,
    ) -> None:
        self.width, self.height = screen_size
        self.size = screen_size
        self._strips = strips  # (left, top, right, bottom, rgb_img)
        self._fallback_grab = fallback_grab

    def crop(self, box: tuple[int, int, int, int]) -> Image.Image:
        x1, y1, x2, y2 = (int(box[0]), int(box[1]), int(box[2]), int(box[3]))
        for sl, st, sr, sb, img in self._strips:
            if x1 >= sl and y1 >= st and x2 <= sr and y2 <= sb:
                return img.crop((x1 - sl, y1 - st, x2 - sl, y2 - st))
        if self._fallback_grab is not None:
            w = max(1, x2 - x1)
            h = max(1, y2 - y1)
            out = self._fallback_grab({"left": x1, "top": y1, "width": w, "height": h})
            if out is not None:
                return out
        return Image.new("RGB", (max(1, x2 - x1), max(1, y2 - y1)))


def _cluster_region_strips(
    boxes: list[dict],
    screen_w: int,
    screen_h: int,
    max_gap: int = 240,
) -> list[tuple[int, int, int, int]]:
    """Merge nearby HUD boxes into 1-3 tight bounding strips to minimize BitBlt calls & area."""
    rects: list[list[int]] = []
    for b in boxes:
        if not b:
            continue
        raw_x1 = int(b["left"])
        raw_y1 = int(b["top"])
        raw_x2 = raw_x1 + int(b["width"])
        raw_y2 = raw_y1 + int(b["height"])
        x1 = max(0, raw_x1)
        y1 = max(0, raw_y1)
        x2 = min(screen_w, raw_x2)
        y2 = min(screen_h, raw_y2)
        if x2 > x1 and y2 > y1:
            rects.append([x1, y1, x2, y2])
    if not rects:
        return []

    merged = True
    while merged:
        merged = False
        i = 0
        while i < len(rects):
            j = i + 1
            while j < len(rects):
                a, b = rects[i], rects[j]
                if (
                    a[0] - max_gap <= b[2]
                    and b[0] - max_gap <= a[2]
                    and a[1] - max_gap <= b[3]
                    and b[1] - max_gap <= a[3]
                ):
                    rects[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    rects.pop(j)
                    merged = True
                else:
                    j += 1
            i += 1
    return [(r[0], r[1], r[2], r[3]) for r in rects]


class FrameCapturer:
    """Base interface for capturing frames and cropping regions."""

    def open(self) -> None:
        raise NotImplementedError

    def grab_frame(self) -> Optional[Image.Image]:
        """Return the latest full frame (RGB PIL Image), or None if unavailable."""
        raise NotImplementedError

    def grab_hud_frame(self, boxes: list[dict]) -> Optional[Image.Image]:
        """Grab a frame optimized for reading ``boxes`` (defaults to ``grab_frame``)."""
        return self.grab_frame()

    def grab_region(self, box: dict, frame: Optional[Image.Image] = None) -> Optional[Image.Image]:
        """Crop a region dict {left, top, width, height} from `frame` or a fresh grab."""
        img = frame if frame is not None else self.grab_frame()
        if img is None:
            return None
        raw_x1 = int(box["left"])
        raw_y1 = int(box["top"])
        raw_x2 = raw_x1 + int(box["width"])
        raw_y2 = raw_y1 + int(box["height"])
        x1 = max(0, raw_x1)
        y1 = max(0, raw_y1)
        x2 = min(img.width, raw_x2)
        y2 = min(img.height, raw_y2)
        if x2 <= x1 or y2 <= y1:
            return None
        return img.crop((x1, y1, x2, y2))

    def close(self) -> None:
        pass

    def __enter__(self) -> "FrameCapturer":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class MssCapturer(FrameCapturer):
    """Windows / X11 screen capturer backed by mss."""

    def __init__(self, monitor_index: int = 1):
        self.monitor_index = monitor_index
        self._sct = None
        self._lock = threading.RLock()

    def open(self) -> None:
        import mss

        cls = getattr(mss, "MSS", None)
        with self._lock:
            if self._sct is not None:
                self.close()
            self._sct = cls() if cls is not None else mss.mss()

    def _active_monitor_locked(self) -> dict:
        assert self._sct is not None
        monitors = self._sct.monitors
        idx = self.monitor_index if 0 <= self.monitor_index < len(monitors) else 1
        return monitors[idx]

    def grab_frame(self) -> Optional[Image.Image]:
        with self._lock:
            if self._sct is None:
                return None
            mon = self._active_monitor_locked()
            raw = self._sct.grab(mon)
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    def grab_hud_frame(self, boxes: list[dict]) -> Optional[Image.Image]:
        """Grab only the tight HUD bounding strips instead of the full 4K monitor."""
        with self._lock:
            if self._sct is None:
                return None
            mon = self._active_monitor_locked()
            mon_l = int(mon.get("left", 0))
            mon_t = int(mon.get("top", 0))
            mon_w = int(mon["width"])
            mon_h = int(mon["height"])
            # Cluster boxes in monitor-local coordinates so negative-coordinate
            # secondary monitors work identically to primary monitors.
            clusters = _cluster_region_strips(boxes, mon_w, mon_h)
            if not clusters:
                return self.grab_frame()
            total_strip_area = sum((r - l) * (b - t) for l, t, r, b in clusters)
            # If strips cover >55% of monitor, a single full-frame grab is just as fast
            if total_strip_area >= 0.55 * mon_w * mon_h:
                return self.grab_frame()
            strips: list[tuple[int, int, int, int, Image.Image]] = []
            for l, t, r, b in clusters:
                raw = self._sct.grab(
                    {"left": mon_l + l, "top": mon_t + t, "width": r - l, "height": b - t}
                )
                img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                strips.append((l, t, r, b, img))
            return _CroppedFrame((mon_w, mon_h), strips, fallback_grab=self.grab_region)

    def grab_region(self, box: dict, frame: Optional[Image.Image] = None) -> Optional[Image.Image]:
        if frame is not None:
            return super().grab_region(box, frame)
        with self._lock:
            if self._sct is None:
                return None
            mon = self._active_monitor_locked()
            mon_l = int(mon.get("left", 0))
            mon_t = int(mon.get("top", 0))
            mon_w = int(mon["width"])
            mon_h = int(mon["height"])
            raw_x1 = int(box["left"])
            raw_y1 = int(box["top"])
            raw_x2 = raw_x1 + int(box["width"])
            raw_y2 = raw_y1 + int(box["height"])
            x1 = max(0, raw_x1)
            y1 = max(0, raw_y1)
            x2 = min(mon_w, raw_x2)
            y2 = min(mon_h, raw_y2)
            if x2 <= x1 or y2 <= y1:
                return None
            raw = self._sct.grab(
                {"left": mon_l + x1, "top": mon_t + y1, "width": x2 - x1, "height": y2 - y1}
            )
            return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    def close(self) -> None:
        with self._lock:
            if self._sct is not None:
                try:
                    self._sct.close()
                except Exception:
                    pass
                self._sct = None


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", ctypes.c_uint32 * 3),
    ]


class Win32WindowCapturer(FrameCapturer):
    """Windows window-only capturer targeting Roblox via DWM ``PrintWindow``.

    Uses ``PrintWindow(..., PW_CLIENTONLY | PW_RENDERFULLCONTENT)`` so only the
    Roblox client area is captured — even when Roblox is unfocused or occluded
    by other windows — and never captures the desktop or unrelated windows.
    """

    PW_CLIENTONLY = 0x00000001
    PW_RENDERFULLCONTENT = 0x00000002
    DIB_RGB_COLORS = 0
    BI_RGB = 0

    def __init__(
        self,
        target_names: Optional[tuple[str, ...]] = None,
        rediscover_interval_sec: float = 0.25,
    ) -> None:
        self.target_names = target_names
        self.rediscover_interval_sec = max(0.05, float(rediscover_interval_sec))
        self._lock = threading.Lock()
        self._opened = False
        self._hwnd: Optional[int] = None
        self._last_find_ts: float = 0.0
        self._user32 = None
        self._gdi32 = None
        self._mem_dc = None
        self._hbmp = None
        self._old_bmp = None
        self._bits_ptr = ctypes.c_void_p()
        self._buf_size: tuple[int, int] = (0, 0)
        self._use_full_window_fallback: bool = False
        self.frame_size: Optional[tuple[int, int]] = None

    @property
    def hwnd(self) -> Optional[int]:
        return self._hwnd

    def open(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32WindowCapturer is only available on Windows")
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetClientRect.restype = wintypes.BOOL
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        user32.ClientToScreen.restype = wintypes.BOOL
        user32.GetDC.argtypes = [wintypes.HWND]
        user32.GetDC.restype = wintypes.HDC
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        user32.ReleaseDC.restype = ctypes.c_int
        user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        user32.PrintWindow.restype = wintypes.BOOL

        gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.CreateDIBSection.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(_BITMAPINFO),
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.DeleteDC.argtypes = [wintypes.HDC]
        gdi32.DeleteDC.restype = wintypes.BOOL

        with self._lock:
            self._user32 = user32
            self._gdi32 = gdi32
            self._opened = True
            self._hwnd = None
            self._last_find_ts = 0.0
            self._ensure_hwnd_locked(force=True)

    def _release_gdi_locked(self) -> None:
        gdi32 = self._gdi32
        if gdi32 is not None:
            if self._mem_dc and self._old_bmp:
                try:
                    gdi32.SelectObject(self._mem_dc, self._old_bmp)
                except Exception:
                    pass
            if self._hbmp:
                try:
                    gdi32.DeleteObject(self._hbmp)
                except Exception:
                    pass
            if self._mem_dc:
                try:
                    gdi32.DeleteDC(self._mem_dc)
                except Exception:
                    pass
        self._mem_dc = None
        self._hbmp = None
        self._old_bmp = None
        self._bits_ptr = ctypes.c_void_p()
        self._buf_size = (0, 0)

    def _ensure_dib_locked(self, w: int, h: int) -> bool:
        if self._mem_dc and self._hbmp and self._bits_ptr.value and self._buf_size == (w, h):
            return True
        self._release_gdi_locked()
        screen_dc = self._user32.GetDC(None)
        if not screen_dc:
            return False
        try:
            mem_dc = self._gdi32.CreateCompatibleDC(screen_dc)
            if not mem_dc:
                return False
            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = int(w)
            bmi.bmiHeader.biHeight = -int(h)  # top-down DIB
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = self.BI_RGB
            bits_ptr = ctypes.c_void_p()
            hbmp = self._gdi32.CreateDIBSection(
                mem_dc,
                ctypes.byref(bmi),
                self.DIB_RGB_COLORS,
                ctypes.byref(bits_ptr),
                None,
                0,
            )
            if not hbmp or not bits_ptr.value:
                if hbmp:
                    self._gdi32.DeleteObject(hbmp)
                self._gdi32.DeleteDC(mem_dc)
                return False
            old_bmp = self._gdi32.SelectObject(mem_dc, hbmp)
            hgdi_error = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1
            if not old_bmp or old_bmp == hgdi_error:
                self._gdi32.DeleteObject(hbmp)
                self._gdi32.DeleteDC(mem_dc)
                return False
            self._mem_dc = mem_dc
            self._hbmp = hbmp
            self._old_bmp = old_bmp
            self._bits_ptr = bits_ptr
            self._buf_size = (w, h)
            return True
        finally:
            self._user32.ReleaseDC(None, screen_dc)

    def _ensure_hwnd_locked(self, force: bool = False) -> Optional[int]:
        if self._hwnd and self._user32 is not None:
            if self._user32.IsWindow(self._hwnd) and self._user32.IsWindowVisible(self._hwnd):
                return self._hwnd
            self._hwnd = None

        now = time.monotonic()
        if not force and (now - self._last_find_ts) < self.rediscover_interval_sec:
            return None
        self._last_find_ts = now

        from .platform_win import find_target_window

        new_hwnd = find_target_window(self.target_names)
        if new_hwnd != self._hwnd:
            self._use_full_window_fallback = False
        self._hwnd = new_hwnd
        return self._hwnd

    def _read_dib_rgb_locked(self, w: int, h: int) -> Image.Image:
        raw = ctypes.string_at(self._bits_ptr.value, w * h * 4)
        return Image.frombytes("RGB", (w, h), raw, "raw", "BGRX")

    def grab_frame(self) -> Optional[Image.Image]:
        with self._lock:
            if not self._opened or self._user32 is None or self._gdi32 is None:
                return None
            hwnd = self._ensure_hwnd_locked()
            if not hwnd or self._user32.IsIconic(hwnd):
                return None

            from ctypes import wintypes

            rc = wintypes.RECT()
            if not self._user32.GetClientRect(hwnd, ctypes.byref(rc)):
                return None
            w = int(rc.right - rc.left)
            h = int(rc.bottom - rc.top)
            if w <= 0 or h <= 0:
                return None

            if not self._use_full_window_fallback:
                if not self._ensure_dib_locked(w, h):
                    return None
                ok = bool(
                    self._user32.PrintWindow(
                        hwnd,
                        self._mem_dc,
                        self.PW_CLIENTONLY | self.PW_RENDERFULLCONTENT,
                    )
                )
                if ok:
                    img = self._read_dib_rgb_locked(w, h)
                    self.frame_size = (w, h)
                    return img
                self._use_full_window_fallback = True

            # Fallback: capture full window with PW_RENDERFULLCONTENT and crop to client rect
            wrc = wintypes.RECT()
            pt = wintypes.POINT(0, 0)
            if not (
                self._user32.GetWindowRect(hwnd, ctypes.byref(wrc))
                and self._user32.ClientToScreen(hwnd, ctypes.byref(pt))
            ):
                return None
            ww = int(wrc.right - wrc.left)
            wh = int(wrc.bottom - wrc.top)
            if ww <= 0 or wh <= 0 or not self._ensure_dib_locked(ww, wh):
                return None
            if not self._user32.PrintWindow(hwnd, self._mem_dc, self.PW_RENDERFULLCONTENT):
                return None
            full_img = self._read_dib_rgb_locked(ww, wh)
            ox = max(0, int(pt.x - wrc.left))
            oy = max(0, int(pt.y - wrc.top))
            x2 = min(ww, ox + w)
            y2 = min(wh, oy + h)
            if x2 <= ox or y2 <= oy:
                return None
            cropped = full_img.crop((ox, oy, x2, y2))
            self.frame_size = cropped.size
            return cropped

    def close(self) -> None:
        with self._lock:
            self._release_gdi_locked()
            self._opened = False
            self._hwnd = None
            self.frame_size = None


class DxgiCapturer(FrameCapturer):
    """Optional high-speed Windows DXGI Desktop Duplication capturer (bettercam / dxcam)."""

    def __init__(self, output_idx: int = 0) -> None:
        self.output_idx = int(output_idx)
        self._cam = None
        self._last_frame: Optional[Image.Image] = None
        self._lock = threading.RLock()

    def open(self) -> None:
        mod = None
        for name in ("bettercam", "dxcam"):
            try:
                mod = __import__(name)
                break
            except ImportError:
                continue
        if mod is None:
            raise ImportError("Neither bettercam nor dxcam is installed")
        cam = mod.create(output_idx=self.output_idx, output_color="RGB")
        if cam is None:
            raise RuntimeError(f"DXGI capturer failed to open output {self.output_idx}")
        with self._lock:
            if self._cam is not None:
                self.close()
            self._cam = cam

    def grab_frame(self) -> Optional[Image.Image]:
        with self._lock:
            if self._cam is None:
                return None
            arr = self._cam.grab()
            if arr is None:
                return self._last_frame
            img = Image.fromarray(arr, mode="RGB")
            self._last_frame = img
            return img

    def close(self) -> None:
        with self._lock:
            if self._cam is not None:
                try:
                    if hasattr(self._cam, "release"):
                        self._cam.release()
                    elif hasattr(self._cam, "stop"):
                        self._cam.stop()
                except Exception:
                    pass
                self._cam = None
            self._last_frame = None


class PipeWireCapturer(FrameCapturer):
    """Linux Wayland window/screen capturer via XDG ScreenCast Portal + GStreamer pipewiresrc."""

    def __init__(self, restore_token_path: Optional[str] = None, portal_timeout_sec: int = 90):
        self.restore_token_path = restore_token_path or os.path.expanduser(
            "~/.config/brautodrive/portal_restore_token"
        )
        self.portal_timeout_sec = portal_timeout_sec
        self._pipeline = None
        self._sink = None
        self._gst = None
        self._fd: Optional[int] = None
        self._session_handle: Optional[str] = None
        self._bus = None
        self._lock = threading.RLock()
        self._latest_frame: Optional[Image.Image] = None
        self.frame_size: Optional[tuple[int, int]] = None

    def _load_restore_token(self) -> Optional[str]:
        try:
            with open(self.restore_token_path, "r", encoding="utf-8") as f:
                tok = f.read().strip()
                return tok or None
        except OSError:
            return None

    def _save_restore_token(self, token: str) -> None:
        if not token:
            return
        try:
            parent = os.path.dirname(self.restore_token_path)
            if parent:
                os.makedirs(parent, mode=0o700, exist_ok=True)
            fd = os.open(self.restore_token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.chmod(self.restore_token_path, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(token)
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
        except OSError:
            pass

    def _pull_latest_sample_locked(self, timeout_ns: int = 0) -> Optional[Image.Image]:
        sink = self._sink
        Gst = self._gst
        if sink is None or Gst is None:
            return self._latest_frame
        try:
            sample = sink.emit("try-pull-sample", int(timeout_ns))
        except Exception:
            return self._latest_frame
        if sample is None:
            return self._latest_frame
        buf = sample.get_buffer()
        caps = sample.get_caps()
        if buf is None or caps is None or caps.get_size() == 0:
            return self._latest_frame
        s = caps.get_structure(0)
        w = s.get_value("width")
        h = s.get_value("height")
        if not w or not h:
            return self._latest_frame
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if not ok:
            return self._latest_frame
        try:
            stride = len(mapinfo.data) // max(1, h)
            if stride < w * 3:
                return self._latest_frame
            img = Image.frombytes("RGB", (w, h), bytes(mapinfo.data), "raw", "RGB", stride, 1)
            self._latest_frame = img
            self.frame_size = (w, h)
            return img
        except Exception:
            return self._latest_frame
        finally:
            buf.unmap(mapinfo)

    def open(self) -> None:
        self.close()
        import dbus
        from dbus.mainloop.glib import DBusGMainLoop
        import gi

        gi.require_version("GLib", "2.0")
        gi.require_version("Gst", "1.0")
        from gi.repository import GLib, Gst

        DBusGMainLoop(set_as_default=True)
        Gst.init(None)

        bus = dbus.SessionBus()
        self._bus = bus
        portal = bus.get_object("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop")
        sc = dbus.Interface(portal, "org.freedesktop.portal.ScreenCast")
        sender = bus.get_unique_name().lstrip(":").replace(".", "_")

        loop = GLib.MainLoop()
        state: dict = {"session": None, "node_id": None, "error": None}
        active_receivers: list[tuple[object, str]] = []

        def make_token(prefix: str = "br") -> str:
            return f"{prefix}_{random.randint(100000, 999999)}"

        def req_path(token: str) -> str:
            return f"/org/freedesktop/portal/desktop/request/{sender}/{token}"

        def call_portal(fn, on_ok) -> None:
            token = make_token()
            path = req_path(token)

            def _cb(response, results):
                try:
                    bus.remove_signal_receiver(
                        _cb,
                        signal_name="Response",
                        dbus_interface="org.freedesktop.portal.Request",
                        path=path,
                    )
                except Exception:
                    pass
                try:
                    active_receivers.remove((_cb, path))
                except ValueError:
                    pass
                if response != 0:
                    state["error"] = f"ScreenCast portal cancelled or failed (code={response})"
                    loop.quit()
                    return
                try:
                    on_ok(results)
                except Exception as exc:
                    state["error"] = f"ScreenCast portal callback failed: {exc}"
                    loop.quit()

            bus.add_signal_receiver(
                _cb,
                signal_name="Response",
                dbus_interface="org.freedesktop.portal.Request",
                path=path,
            )
            active_receivers.append((_cb, path))
            fn(token)

        def on_start(results):
            streams = results.get("streams", [])
            if not streams:
                state["error"] = "No streams returned by ScreenCast portal"
                loop.quit()
                return
            restore_tok = results.get("restore_token")
            if restore_tok:
                self._save_restore_token(str(restore_tok))
            state["node_id"] = int(streams[0][0])
            loop.quit()

        def on_select(_results):
            call_portal(
                lambda tok: sc.Start(state["session"], "", {"handle_token": tok}),
                on_start,
            )

        def on_create(results):
            state["session"] = str(results["session_handle"])
            self._session_handle = state["session"]
            opts = {
                "handle_token": "",
                "types": dbus.UInt32(2 | 1),  # Window or Monitor
                "multiple": dbus.Boolean(False),
                "cursor_mode": dbus.UInt32(1),  # Hidden cursor
                "persist_mode": dbus.UInt32(2),  # Persist until revoked
            }
            saved_tok = self._load_restore_token()
            if saved_tok:
                opts["restore_token"] = dbus.String(saved_tok)

            def _invoke(tok):
                opts["handle_token"] = tok
                sc.SelectSources(state["session"], opts)

            call_portal(_invoke, on_select)

        timeout_id = GLib.timeout_add_seconds(
            self.portal_timeout_sec,
            lambda: (state.update(error="Timed out waiting for ScreenCast selection"), loop.quit(), False)[2],
        )
        try:
            call_portal(
                lambda tok: sc.CreateSession(
                    {"handle_token": tok, "session_handle_token": make_token("sess")}
                ),
                on_create,
            )
            loop.run()
        finally:
            try:
                GLib.source_remove(timeout_id)
            except Exception:
                pass
            for cb, path in list(active_receivers):
                try:
                    bus.remove_signal_receiver(
                        cb,
                        signal_name="Response",
                        dbus_interface="org.freedesktop.portal.Request",
                        path=path,
                    )
                except Exception:
                    pass
            active_receivers.clear()

        if state["error"]:
            self.close()
            raise RuntimeError(state["error"])

        try:
            node_id = state["node_id"]
            fd_obj = sc.OpenPipeWireRemote(self._session_handle, dbus.Dictionary({}, signature="sv"))
            self._fd = fd_obj.take()

            pipeline_str = (
                f"pipewiresrc fd={self._fd} path={node_id} do-timestamp=true ! "
                "videoconvert ! video/x-raw,format=RGB ! "
                "appsink name=sink emit-signals=false max-buffers=1 drop=true"
            )
            pipeline = Gst.parse_launch(pipeline_str)
            sink = pipeline.get_by_name("sink")
            if sink is None:
                raise RuntimeError("Failed to create GStreamer appsink")
            with self._lock:
                self._pipeline = pipeline
                self._sink = sink
                self._gst = Gst
            pipeline.set_state(Gst.State.PLAYING)

            # Warm-up pull for first frame so frame_size is populated
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                with self._lock:
                    if self._pull_latest_sample_locked(timeout_ns=int(0.2 * Gst.SECOND)) is not None:
                        break
        except Exception:
            self.close()
            raise

    def grab_frame(self) -> Optional[Image.Image]:
        with self._lock:
            # Pull lazily on demand so idle compositor frames are dropped in GStreamer
            # instead of copying 25 MB/frame continuously in a background thread.
            timeout_ns = int(0.005 * self._gst.SECOND) if self._gst is not None else 0
            return self._pull_latest_sample_locked(timeout_ns=timeout_ns)

    def close(self) -> None:
        with self._lock:
            pipeline = self._pipeline
            self._pipeline = None
            self._sink = None
            gst = self._gst
            self._gst = None
            fd = self._fd
            self._fd = None
            sess_handle = self._session_handle
            self._session_handle = None
            bus = self._bus
            self._bus = None
            self._latest_frame = None
            self.frame_size = None

        if pipeline is not None:
            try:
                if gst is not None:
                    pipeline.set_state(gst.State.NULL)
                else:
                    from gi.repository import Gst
                    pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if sess_handle and bus is not None:
            try:
                sess = bus.get_object("org.freedesktop.portal.Desktop", sess_handle)
                sess.Close(dbus_interface="org.freedesktop.portal.Session")
            except Exception:
                pass


def create_capturer(backend: Optional[str] = None) -> FrameCapturer:
    """Create the appropriate capturer for the current platform/environment."""
    choice = (backend or os.environ.get("BRAUTODRIVE_CAPTURE", "auto")).lower()
    if choice in ("window", "win32_window", "roblox", "printwindow"):
        return Win32WindowCapturer()
    if choice == "pipewire":
        return PipeWireCapturer()
    if choice == "dxgi":
        return DxgiCapturer()
    if choice == "mss":
        return MssCapturer()
    if sys.platform == "linux":
        if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("XDG_SESSION_TYPE") == "wayland":
            return PipeWireCapturer()
    if sys.platform == "win32":
        # Capture only the Roblox window so unfocused/occluded windows work cleanly
        return Win32WindowCapturer()
    return MssCapturer()
