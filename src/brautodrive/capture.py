"""Cross-platform screen/window capture backends (PipeWire Wayland & mss)."""

from __future__ import annotations

import os
import random
import sys
import threading
import time
from typing import Optional

from PIL import Image


class FrameCapturer:
    """Base interface for capturing frames and cropping regions."""

    def open(self) -> None:
        raise NotImplementedError

    def grab_frame(self) -> Optional[Image.Image]:
        """Return the latest full frame (RGB PIL Image), or None if unavailable."""
        raise NotImplementedError

    def grab_region(self, box: dict, frame: Optional[Image.Image] = None) -> Optional[Image.Image]:
        """Crop a region dict {left, top, width, height} from `frame` or a fresh grab."""
        img = frame if frame is not None else self.grab_frame()
        if img is None:
            return None
        x1 = max(0, int(box["left"]))
        y1 = max(0, int(box["top"]))
        x2 = min(img.width, x1 + int(box["width"]))
        y2 = min(img.height, y1 + int(box["height"]))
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

    def open(self) -> None:
        import mss

        self._sct = mss.mss()

    def grab_frame(self) -> Optional[Image.Image]:
        if self._sct is None:
            return None
        mon = self._sct.monitors[self.monitor_index]
        raw = self._sct.grab(mon)
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    def grab_region(self, box: dict, frame: Optional[Image.Image] = None) -> Optional[Image.Image]:
        if frame is not None:
            return super().grab_region(box, frame)
        if self._sct is None:
            return None
        raw = self._sct.grab(box)
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    def close(self) -> None:
        if self._sct is not None:
            try:
                self._sct.close()
            except Exception:
                pass
            self._sct = None


class PipeWireCapturer(FrameCapturer):
    """Linux Wayland window/screen capturer via XDG ScreenCast Portal + GStreamer pipewiresrc."""

    def __init__(self, restore_token_path: Optional[str] = None, portal_timeout_sec: int = 90):
        self.restore_token_path = restore_token_path or os.path.expanduser(
            "~/.config/brautodrive/portal_restore_token"
        )
        self.portal_timeout_sec = portal_timeout_sec
        self._pipeline = None
        self._fd: Optional[int] = None
        self._session_handle: Optional[str] = None
        self._bus = None
        self._lock = threading.Lock()
        self._latest_frame: Optional[Image.Image] = None
        self._stop_ev = threading.Event()
        self._pull_thread: Optional[threading.Thread] = None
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
                os.makedirs(parent, exist_ok=True)
            with open(self.restore_token_path, "w", encoding="utf-8") as f:
                f.write(token)
        except OSError:
            pass

    def open(self) -> None:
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

        def make_token(prefix: str = "br") -> str:
            return f"{prefix}_{random.randint(100000, 999999)}"

        def req_path(token: str) -> str:
            return f"/org/freedesktop/portal/desktop/request/{sender}/{token}"

        def call_portal(fn, on_ok) -> None:
            token = make_token()
            path = req_path(token)

            def _cb(response, results):
                bus.remove_signal_receiver(
                    _cb,
                    signal_name="Response",
                    dbus_interface="org.freedesktop.portal.Request",
                    path=path,
                )
                if response != 0:
                    state["error"] = f"ScreenCast portal cancelled or failed (code={response})"
                    loop.quit()
                    return
                on_ok(results)

            bus.add_signal_receiver(
                _cb,
                signal_name="Response",
                dbus_interface="org.freedesktop.portal.Request",
                path=path,
            )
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

        call_portal(
            lambda tok: sc.CreateSession(
                {"handle_token": tok, "session_handle_token": make_token("sess")}
            ),
            on_create,
        )

        GLib.timeout_add_seconds(
            self.portal_timeout_sec,
            lambda: (state.update(error="Timed out waiting for ScreenCast selection"), loop.quit(), False)[2],
        )
        loop.run()

        if state["error"]:
            self.close()
            raise RuntimeError(state["error"])

        node_id = state["node_id"]
        fd_obj = sc.OpenPipeWireRemote(self._session_handle, dbus.Dictionary({}, signature="sv"))
        self._fd = fd_obj.take()

        pipeline_str = (
            f"pipewiresrc fd={self._fd} path={node_id} do-timestamp=true ! "
            "videoconvert ! video/x-raw,format=RGB ! "
            "appsink name=sink emit-signals=false max-buffers=1 drop=true"
        )
        self._pipeline = Gst.parse_launch(pipeline_str)
        sink = self._pipeline.get_by_name("sink")
        self._pipeline.set_state(Gst.State.PLAYING)

        self._stop_ev.clear()
        self._pull_thread = threading.Thread(target=self._pull_loop, args=(sink, Gst), daemon=True)
        self._pull_thread.start()

        # Wait briefly for first frame so frame_size is populated
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and self._latest_frame is None and not self._stop_ev.is_set():
            time.sleep(0.05)

    def _pull_loop(self, sink, Gst) -> None:
        while not self._stop_ev.is_set():
            sample = sink.emit("try-pull-sample", int(0.5 * Gst.SECOND))
            if sample is None:
                continue
            buf = sample.get_buffer()
            caps = sample.get_caps()
            if buf is None or caps is None:
                continue
            s = caps.get_structure(0)
            w = s.get_value("width")
            h = s.get_value("height")
            ok, mapinfo = buf.map(Gst.MapFlags.READ)
            if not ok:
                continue
            try:
                stride = len(mapinfo.data) // max(1, h)
                img = Image.frombytes("RGB", (w, h), bytes(mapinfo.data), "raw", "RGB", stride, 1)
                with self._lock:
                    self._latest_frame = img
                    self.frame_size = (w, h)
            finally:
                buf.unmap(mapinfo)

    def grab_frame(self) -> Optional[Image.Image]:
        with self._lock:
            return self._latest_frame

    def close(self) -> None:
        self._stop_ev.set()
        if self._pull_thread is not None and self._pull_thread.is_alive():
            self._pull_thread.join(timeout=1.0)
        self._pull_thread = None
        if self._pipeline is not None:
            try:
                from gi.repository import Gst

                self._pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
            self._pipeline = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        if self._session_handle and self._bus is not None:
            try:
                sess = self._bus.get_object("org.freedesktop.portal.Desktop", self._session_handle)
                sess.Close(dbus_interface="org.freedesktop.portal.Session")
            except Exception:
                pass
            self._session_handle = None


def create_capturer(backend: Optional[str] = None) -> FrameCapturer:
    """Create the appropriate capturer for the current platform/environment."""
    choice = (backend or os.environ.get("BRAUTODRIVE_CAPTURE", "auto")).lower()
    if choice == "pipewire":
        return PipeWireCapturer()
    if choice == "mss":
        return MssCapturer()
    if sys.platform == "linux":
        if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("XDG_SESSION_TYPE") == "wayland":
            return PipeWireCapturer()
    return MssCapturer()
