"""Unit tests for Windows Roblox-only capture and unfocused keystroke/pointer delivery."""

from __future__ import annotations

import sys
import unittest
from unittest.mock import MagicMock, patch

from brautodrive.capture import (
    DxgiCapturer,
    MssCapturer,
    Win32WindowCapturer,
    create_capturer,
)
from brautodrive.input_backend import (
    ViGEmX360KeySender,
    Win32PostMessageKeySender,
    Win32SendInputKeySender,
    Win32WindowFocuser,
    WindowGeometry,
    create_key_sender,
)
from brautodrive.platform_win import score_target_window
from brautodrive.pointer_backend import Win32PointerSender


class _FakeWin32FocusUser32:
    """Simulated Win32 user32 for testing Win32WindowFocuser without OS side effects."""

    def __init__(self, fg_hwnd: int, target_hwnd: int, *, direct_set_fails: bool = False, iconic: bool = False):
        self.fg_hwnd = fg_hwnd
        self.target_hwnd = target_hwnd
        self.direct_set_fails = direct_set_fails
        self.iconic = iconic
        self.attached: set[tuple[int, int]] = set()
        self.calls: list[tuple] = []

    def IsWindow(self, hwnd: int) -> int:
        return 1 if hwnd in (self.fg_hwnd, self.target_hwnd, 100, 200) else 0

    def IsWindowVisible(self, hwnd: int) -> int:
        return 1 if hwnd == self.target_hwnd else 0

    def IsIconic(self, hwnd: int) -> int:
        return 1 if (hwnd == self.target_hwnd and self.iconic) else 0

    def ShowWindow(self, hwnd: int, cmd: int) -> int:
        self.calls.append(("ShowWindow", hwnd, cmd))
        if hwnd == self.target_hwnd:
            self.iconic = False
        return 1

    def GetForegroundWindow(self) -> int:
        return self.fg_hwnd

    def SetForegroundWindow(self, hwnd: int) -> int:
        self.calls.append(("SetForegroundWindow", hwnd))
        if self.direct_set_fails and not self.attached:
            return 0
        self.fg_hwnd = hwnd
        return 1

    def BringWindowToTop(self, hwnd: int) -> int:
        self.calls.append(("BringWindowToTop", hwnd))
        return 1

    def GetWindowThreadProcessId(self, hwnd: int, _pid_ptr) -> int:
        return 1001 if hwnd == 100 else 2002

    def AttachThreadInput(self, tid1: int, tid2: int, attach: bool) -> int:
        self.calls.append(("AttachThreadInput", tid1, tid2, bool(attach)))
        pair = (tid1, tid2)
        if attach:
            self.attached.add(pair)
        else:
            self.attached.discard(pair)
        return 1


class _FakeKernel32:
    def GetCurrentThreadId(self) -> int:
        return 9999


class TestRobloxWindowScoring(unittest.TestCase):
    def test_prefers_roblox_client_over_everything_and_rejects_browser_tabs(self):
        targets = ("robloxplayerbeta", "roblox")
        s_client = score_target_window("Roblox", "RobloxPlayerBeta.exe", targets, area=1920 * 1080)
        s_uwp = score_target_window("Roblox", "ApplicationFrameHost.exe", targets, area=1920 * 1080)
        s_chrome = score_target_window("Roblox - British Railway Wiki - Google Chrome", "chrome.exe", targets, area=1920 * 1080)
        s_launcher = score_target_window("Roblox", "RobloxPlayerLauncher.exe", targets, area=400 * 300)
        s_studio = score_target_window("Roblox Studio", "RobloxStudioBeta.exe", targets, area=1920 * 1080)

        self.assertIsNotNone(s_client)
        self.assertIsNotNone(s_uwp)
        self.assertEqual(s_client[0], 3)
        self.assertEqual(s_uwp[0], 3)
        self.assertIsNone(s_chrome)
        self.assertIsNone(s_launcher)
        self.assertIsNone(s_studio)

    def test_prefers_non_minimized_and_larger_window(self):
        targets = ("robloxplayerbeta", "roblox")
        s_main = score_target_window("Roblox", "RobloxPlayerBeta.exe", targets, is_minimized=False, area=1920 * 1080)
        s_small = score_target_window("Roblox", "RobloxPlayerBeta.exe", targets, is_minimized=False, area=100 * 100)
        s_min = score_target_window("Roblox", "RobloxPlayerBeta.exe", targets, is_minimized=True, area=1920 * 1080)

        self.assertGreater(s_main, s_small)
        self.assertGreater(s_small, s_min)


class TestWin32CaptureSelection(unittest.TestCase):
    def test_create_capturer_defaults_to_win32_window_on_windows(self):
        with patch.object(sys, "platform", "win32"):
            cap = create_capturer("auto")
            self.assertIsInstance(cap, Win32WindowCapturer)
            self.assertIsInstance(create_capturer("roblox"), Win32WindowCapturer)
            self.assertIsInstance(create_capturer("window"), Win32WindowCapturer)
            self.assertIsInstance(create_capturer("mss"), MssCapturer)
            self.assertIsInstance(create_capturer("dxgi"), DxgiCapturer)

    def test_mss_capturer_has_own_grab_region_and_close(self):
        self.assertIn("grab_region", MssCapturer.__dict__)
        self.assertIn("close", MssCapturer.__dict__)
        self.assertNotIn("grab_region", DxgiCapturer.__dict__)

    def test_win32_window_capturer_returns_none_when_not_open(self):
        cap = Win32WindowCapturer()
        self.assertIsNone(cap.grab_frame())


class TestWin32WindowFocuser(unittest.TestCase):
    def test_already_focused_does_not_switch_or_restore(self):
        u32 = _FakeWin32FocusUser32(fg_hwnd=200, target_hwnd=200)
        focuser = Win32WindowFocuser(
            restore_focus=True,
            settle_sec=0.0,
            restore_delay_sec=0.0,
            user32=u32,
            kernel32=_FakeKernel32(),
            window_finder=lambda: 200,
        )
        with focuser.focused():
            self.assertEqual(u32.fg_hwnd, 200)
        self.assertEqual(u32.calls, [])

    def test_unfocused_switches_via_attach_thread_input_and_restores_previous(self):
        u32 = _FakeWin32FocusUser32(fg_hwnd=100, target_hwnd=200, direct_set_fails=True, iconic=True)
        focuser = Win32WindowFocuser(
            restore_focus=True,
            settle_sec=0.0,
            restore_delay_sec=0.0,
            user32=u32,
            kernel32=_FakeKernel32(),
            window_finder=lambda: 200,
        )
        with focuser.focused():
            self.assertEqual(u32.fg_hwnd, 200)
            # Nested focused() must be re-entrant and keep Roblox focused
            with focuser.focused():
                self.assertEqual(u32.fg_hwnd, 200)
            self.assertEqual(u32.fg_hwnd, 200)
        # Restored back to previous foreground window 100
        self.assertEqual(u32.fg_hwnd, 100)
        self.assertEqual(u32.attached, set())
        self.assertIn(("ShowWindow", 200, Win32WindowFocuser.SW_RESTORE), u32.calls)


class TestWin32UnfocusedKeySenders(unittest.TestCase):
    def test_sendinput_sender_uses_focuser_during_press_key(self):
        u32_focus = _FakeWin32FocusUser32(fg_hwnd=100, target_hwnd=200)
        focuser = Win32WindowFocuser(
            restore_focus=True,
            settle_sec=0.0,
            restore_delay_sec=0.0,
            user32=u32_focus,
            kernel32=_FakeKernel32(),
            window_finder=lambda: 200,
        )

        fg_during_send: list[int] = []

        class _FakeSendInputUser32:
            def MapVirtualKeyW(self, vk, _mode):
                return 0x11 if vk == ord("W") else 0

            def SendInput(self, n, _p_inputs, _cb):
                fg_during_send.append(u32_focus.fg_hwnd)
                return n

        sender = Win32SendInputKeySender(user32=_FakeSendInputUser32(), auto_focus=True, focuser=focuser)
        sender.press_key("w", hold=0.0)

        self.assertEqual(fg_during_send, [200, 200])
        self.assertEqual(u32_focus.fg_hwnd, 100)

    def test_postmessage_sender_posts_directly_to_hwnd_with_scancode_lparam(self):
        posted: list[tuple[int, int, int, int]] = []

        class _FakePostUser32:
            def IsWindow(self, hwnd):
                return 1 if hwnd == 200 else 0

            def IsWindowVisible(self, hwnd):
                return 1 if hwnd == 200 else 0

            def MapVirtualKeyW(self, vk, _mode):
                return {ord("W"): 0x11, 0x26: 0x48}.get(vk, 0)

            def PostMessageW(self, hwnd, msg, wparam, lparam):
                posted.append((hwnd, msg, wparam, lparam))
                return 1

        sender = Win32PostMessageKeySender(
            user32=_FakePostUser32(),
            window_finder=lambda: 200,
            spoof_activate=True,
        )
        sender.key_down("w")
        sender.key_up("w")
        sender.key_down("up")

        self.assertEqual(posted[0], (200, Win32PostMessageKeySender.WM_ACTIVATE, Win32PostMessageKeySender.WA_ACTIVE, 0))
        self.assertEqual(posted[1], (200, Win32PostMessageKeySender.WM_KEYDOWN, ord("W"), 1 | (0x11 << 16)))
        self.assertEqual(
            posted[2],
            (200, Win32PostMessageKeySender.WM_KEYUP, ord("W"), 1 | (0x11 << 16) | (1 << 30) | (1 << 31)),
        )
        # Extended key bit 24 set for Up Arrow
        self.assertEqual(
            posted[4],
            (200, Win32PostMessageKeySender.WM_KEYDOWN, 0x26, 1 | (0x48 << 16) | (1 << 24)),
        )

    def test_create_key_sender_postmessage_choice(self):
        if sys.platform == "win32":
            sender = create_key_sender("postmessage")
            self.assertIsInstance(sender, Win32PostMessageKeySender)

    def test_win32_pointer_sender_uses_focuser_and_geometry(self):
        u32_focus = _FakeWin32FocusUser32(fg_hwnd=100, target_hwnd=200)
        focuser = Win32WindowFocuser(
            restore_focus=True,
            settle_sec=0.0,
            restore_delay_sec=0.0,
            user32=u32_focus,
            kernel32=_FakeKernel32(),
            window_finder=lambda: 200,
        )
        focuser.get_target_geometry = MagicMock(
            return_value=WindowGeometry(x=100.0, y=50.0, width=1280.0, height=720.0, desktop_width=1920.0, desktop_height=1080.0)
        )

        fg_during_click: list[int] = []

        class _FakePointerUser32:
            def GetSystemMetrics(self, idx):
                return 1920 if idx == 0 else 1080

            def SendInput(self, n, _p_inputs, _cb):
                fg_during_click.append(u32_focus.fg_hwnd)
                return n

        ptr = Win32PointerSender(user32=_FakePointerUser32(), auto_focus=True, focuser=focuser)
        ok = ptr.click(640, 360, (1280, 720), hold=0.0)
        self.assertTrue(ok)
        self.assertEqual(fg_during_click, [200, 200, 200])
        self.assertEqual(u32_focus.fg_hwnd, 100)

    def test_win32_pointer_click_with_hold_nudges_relative_hover_for_roblox(self):
        events: list[tuple[int, int, int]] = []

        class _FakePointerUser32:
            def GetSystemMetrics(self, idx):
                return 1920 if idx == 0 else 1080

            def SendInput(self, n, p_inputs, _cb):
                mi = p_inputs._obj.mi
                events.append((mi.dx, mi.dy, mi.dwFlags))
                return n

        ptr = Win32PointerSender(user32=_FakePointerUser32(), auto_focus=False)
        ok = ptr.click(960, 540, (1920, 1080), hold=0.01)
        self.assertTrue(ok)
        # Expect: abs move -> rel (+1, 0) -> rel (-1, 0) -> LEFTDOWN -> LEFTUP
        self.assertEqual(len(events), 5)
        self.assertEqual(events[0][2], Win32PointerSender._MOUSEEVENTF_MOVE | Win32PointerSender._MOUSEEVENTF_ABSOLUTE)
        self.assertEqual(events[1], (1, 0, Win32PointerSender._MOUSEEVENTF_MOVE))
        self.assertEqual(events[2], (-1, 0, Win32PointerSender._MOUSEEVENTF_MOVE))
        self.assertEqual(events[3], (0, 0, Win32PointerSender._MOUSEEVENTF_LEFTDOWN))
        self.assertEqual(events[4], (0, 0, Win32PointerSender._MOUSEEVENTF_LEFTUP))

    def test_vigem_x360_maps_br_keys_and_falls_back_for_aux_keys(self):
        fallback_events: list[tuple[str, str]] = []

        class _FakeFallback:
            def key_down(self, key: str) -> None:
                fallback_events.append(("down", key))

            def key_up(self, key: str) -> None:
                fallback_events.append(("up", key))

            def press_key(self, key: str, hold: float = 0.06) -> None:
                fallback_events.append(("press", key))

        reports: list[tuple[int, int, int]] = []
        sender = ViGEmX360KeySender(fallback_sender=_FakeFallback(), connect=False)
        sender._submit_report_locked = lambda: (
            reports.append((sender._report.wButtons, sender._report.bLeftTrigger, sender._report.bRightTrigger)) or True
        )

        sender.key_down("w")
        sender.key_down("q")
        sender.key_down("t")
        self.assertEqual(reports[-1], (ViGEmX360KeySender.BTN_B | ViGEmX360KeySender.BTN_X, 0, 255))

        sender.key_up("w")
        sender.key_up("q")
        sender.key_up("t")
        self.assertEqual(reports[-1], (0, 0, 0))

        # Two-handle brake keys: a=LT (apply brake), d=LB (release brake)
        sender.key_down("a")
        sender.key_down("d")
        self.assertEqual(reports[-1], (ViGEmX360KeySender.BTN_LEFT_SHOULDER, 255, 0))
        sender.key_up("a")
        self.assertEqual(reports[-1], (ViGEmX360KeySender.BTN_LEFT_SHOULDER, 0, 0))
        sender.key_up("d")
        self.assertEqual(reports[-1], (0, 0, 0))

        # BRMascon auxiliary gamepad keys: p=DPadLeft, o=DPadRight, h=DPadUp, b=DPadDown, f=X, e=R3
        for key, expected_btn in (
            ("p", ViGEmX360KeySender.BTN_DPAD_LEFT),
            ("o", ViGEmX360KeySender.BTN_DPAD_RIGHT),
            ("h", ViGEmX360KeySender.BTN_DPAD_UP),
            ("b", ViGEmX360KeySender.BTN_DPAD_DOWN),
            ("f", ViGEmX360KeySender.BTN_X),
            ("e", ViGEmX360KeySender.BTN_RIGHT_THUMB),
        ):
            sender.key_down(key)
            self.assertEqual(reports[-1], (expected_btn, 0, 0))
            sender.key_up(key)
            self.assertEqual(reports[-1], (0, 0, 0))

        # Unmapped aux key (Toggle Battery = 9) falls back cleanly
        sender.press_key("9", hold=0.0)
        self.assertEqual(fallback_events, [("press", "9")])

    def test_vigem_x360_uses_focuser_when_auto_focus_enabled(self):
        u32 = _FakeWin32FocusUser32(fg_hwnd=100, target_hwnd=200)
        focuser = Win32WindowFocuser(
            restore_focus=True,
            settle_sec=0.0,
            restore_delay_sec=0.0,
            user32=u32,
            kernel32=_FakeKernel32(),
            window_finder=lambda: 200,
        )
        fg_during_report: list[int] = []
        sender = ViGEmX360KeySender(connect=False, auto_focus=True, focuser=focuser)
        sender._submit_report_locked = lambda: (fg_during_report.append(u32.fg_hwnd) or True)

        sender.press_key("q", hold=0.0)
        self.assertEqual(fg_during_report, [200, 200])
        self.assertEqual(u32.fg_hwnd, 100)


if __name__ == "__main__":
    unittest.main()
