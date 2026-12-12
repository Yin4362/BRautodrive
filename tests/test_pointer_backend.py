import unittest
from unittest.mock import MagicMock, patch

from brautodrive.input_backend import KWinWindowFocuser, WindowGeometry
from brautodrive.pointer_backend import (
    EvdevPointerSender,
    NullPointerSender,
    Win32PointerSender,
    XdotoolPointerSender,
    close_pointer_sender,
    create_pointer_sender,
    get_pointer_sender,
    map_desktop_to_abs,
    map_frame_to_desktop,
    map_frame_to_x11,
)


class TestPointerBackend(unittest.TestCase):
    def tearDown(self) -> None:
        close_pointer_sender()

    def test_frame_to_desktop_and_abs_mapping(self) -> None:
        geom = WindowGeometry(x=0, y=30, width=1920, height=1046, desktop_width=1920, desktop_height=1080)
        dx, dy = map_frame_to_desktop(960, 523, (1920, 1046), geom)
        self.assertAlmostEqual(dx, 960.0)
        self.assertAlmostEqual(dy, 553.0)

        ax, ay = map_desktop_to_abs(dx, dy, geom.desktop_width, geom.desktop_height)
        self.assertEqual(ax, round(0.5 * 65535))
        self.assertEqual(ay, round((553.0 / 1080.0) * 65535))

    def test_frame_to_desktop_clamps_to_window_and_desktop_bounds(self) -> None:
        geom = WindowGeometry(x=100, y=50, width=800, height=600, desktop_width=1920, desktop_height=1080)
        dx_low, dy_low = map_frame_to_desktop(-50, -10, (800, 600), geom)
        self.assertAlmostEqual(dx_low, 100.0)
        self.assertAlmostEqual(dy_low, 50.0)

        dx_high, dy_high = map_frame_to_desktop(2000, 2000, (800, 600), geom)
        self.assertAlmostEqual(dx_high, 900.0)
        self.assertAlmostEqual(dy_high, 650.0)

        # Window extending past desktop bounds gets clamped to desktop bounds
        overflow_geom = WindowGeometry(x=1500, y=900, width=800, height=600, desktop_width=1920, desktop_height=1080)
        dx_clamp, dy_clamp = map_frame_to_desktop(800, 600, (800, 600), overflow_geom)
        self.assertAlmostEqual(dx_clamp, 1920.0)
        self.assertAlmostEqual(dy_clamp, 1080.0)

        # Zero frame size does not divide by zero
        dx_zero, dy_zero = map_frame_to_desktop(10, 20, (0, 0), geom)
        self.assertAlmostEqual(dx_zero, 100.0)
        self.assertAlmostEqual(dy_zero, 50.0)

    def test_desktop_to_abs_clamps_out_of_range_and_zero_desktop(self) -> None:
        self.assertEqual(map_desktop_to_abs(-100, -50, 1920, 1080), (0, 0))
        self.assertEqual(map_desktop_to_abs(5000, 5000, 1920, 1080), (65535, 65535))
        self.assertEqual(map_desktop_to_abs(100, 100, 0, 0), (0, 0))

    def test_parse_kwin_geometry_line(self) -> None:
        geom = KWinWindowFocuser._parse_geometry_payload("10,30,1920,1046,3840,1080")
        self.assertEqual(geom, WindowGeometry(10.0, 30.0, 1920.0, 1046.0, 3840.0, 1080.0))
        self.assertIsNone(KWinWindowFocuser._parse_geometry_payload("invalid"))
        self.assertIsNone(KWinWindowFocuser._parse_geometry_payload("NOT_FOUND"))
        self.assertIsNone(KWinWindowFocuser._parse_geometry_payload("10,30,0,1046,3840,1080"))
        self.assertIsNone(KWinWindowFocuser._parse_geometry_payload("10,30,1920,1046,-1,1080"))
        self.assertIsNone(KWinWindowFocuser._parse_geometry_payload("10,30,1920,1046,3840"))

    def test_kwin_get_target_geometry_caches_and_handles_unavailable(self) -> None:
        focuser = KWinWindowFocuser(restore_focus=False)
        focuser._available = False
        self.assertIsNone(focuser.get_target_geometry())

        focuser._available = True
        with (
            patch.object(focuser, "_run_kwin_js", return_value=True) as mock_run,
            patch.object(focuser, "_poll_journal_for_nonce", return_value="0,30,1920,1046,1920,1080") as mock_poll,
        ):
            g1 = focuser.get_target_geometry(max_age_sec=5.0)
            g2 = focuser.get_target_geometry(max_age_sec=5.0)
            self.assertEqual(g1, WindowGeometry(0.0, 30.0, 1920.0, 1046.0, 1920.0, 1080.0))
            self.assertEqual(g2, g1)
            self.assertEqual(mock_run.call_count, 1)
            self.assertEqual(mock_poll.call_count, 1)

            # Force refresh with max_age_sec=0
            g3 = focuser.get_target_geometry(max_age_sec=0.0)
            self.assertEqual(g3, g1)
            self.assertEqual(mock_run.call_count, 2)

        # Graceful None when window not found
        with (
            patch.object(focuser, "_run_kwin_js", return_value=True),
            patch.object(focuser, "_poll_journal_for_nonce", return_value="NOT_FOUND"),
        ):
            self.assertIsNone(focuser.get_target_geometry(max_age_sec=0.0))

    def test_null_pointer_sender_records_actions(self) -> None:
        p = create_pointer_sender("null")
        self.assertIsInstance(p, NullPointerSender)
        self.assertTrue(p.click(100, 200, (1920, 1046)))
        self.assertTrue(p.scroll(100, 200, -3, (1920, 1046)))
        self.assertEqual(len(p.events), 2)
        self.assertEqual(p.events[0]["action"], "click")
        self.assertEqual(p.events[1]["delta"], -3)

    def test_evdev_pointer_sender_click_scroll_none_geometry_and_close(self) -> None:
        fake_ui = MagicMock()
        fake_uinput_cls = MagicMock(return_value=fake_ui)
        fake_absinfo_cls = MagicMock(side_effect=lambda *args: ("AbsInfo", args))

        class _FakeEcodes:
            EV_KEY = 1
            EV_REL = 2
            EV_ABS = 3
            BTN_LEFT = 272
            BTN_RIGHT = 273
            BTN_MIDDLE = 274
            ABS_X = 0
            ABS_Y = 1
            REL_WHEEL = 8

        fake_evdev = MagicMock()
        fake_evdev.UInput = fake_uinput_cls
        fake_evdev.AbsInfo = fake_absinfo_cls
        fake_evdev.ecodes = _FakeEcodes

        focuser = MagicMock(spec=KWinWindowFocuser)
        focuser.focused.return_value.__enter__ = MagicMock(return_value=None)
        focuser.focused.return_value.__exit__ = MagicMock(return_value=False)
        geom = WindowGeometry(x=0, y=30, width=1920, height=1046, desktop_width=1920, desktop_height=1080)
        focuser.get_target_geometry.return_value = geom

        with patch.dict("sys.modules", {"evdev": fake_evdev}):
            sender = EvdevPointerSender(auto_focus=True, focuser=focuser, init_settle_sec=0.0)
            # Verify uinput capabilities registered EV_ABS with AbsInfo(0, 0, 65535, 0, 0, 0), BTN_LEFT, REL_WHEEL
            caps = fake_uinput_cls.call_args[0][0]
            self.assertIn(_FakeEcodes.EV_ABS, caps)
            self.assertIn(_FakeEcodes.BTN_LEFT, caps[_FakeEcodes.EV_KEY])
            self.assertIn(_FakeEcodes.REL_WHEEL, caps[_FakeEcodes.EV_REL])

            self.assertTrue(sender.click(960, 523, (1920, 1046), hold=0.0))
            expected_ax = round(0.5 * 65535)
            expected_ay = round((553.0 / 1080.0) * 65535)
            fake_ui.write.assert_any_call(_FakeEcodes.EV_ABS, _FakeEcodes.ABS_X, expected_ax)
            fake_ui.write.assert_any_call(_FakeEcodes.EV_ABS, _FakeEcodes.ABS_Y, expected_ay)
            fake_ui.write.assert_any_call(_FakeEcodes.EV_KEY, _FakeEcodes.BTN_LEFT, 1)
            fake_ui.write.assert_any_call(_FakeEcodes.EV_KEY, _FakeEcodes.BTN_LEFT, 0)

            fake_ui.reset_mock()
            self.assertTrue(sender.scroll(960, 523, -2, (1920, 1046), step_delay=0.0))
            wheel_calls = [
                c for c in fake_ui.write.call_args_list if c.args == (_FakeEcodes.EV_REL, _FakeEcodes.REL_WHEEL, -1)
            ]
            self.assertEqual(len(wheel_calls), 2)

            # Graceful False when geometry is unavailable
            focuser.get_target_geometry.return_value = None
            self.assertFalse(sender.click(100, 100, (1920, 1046), hold=0.0))
            self.assertFalse(sender.scroll(100, 100, -1, (1920, 1046), step_delay=0.0))

            # Clean close and no-op after close without triggering KWin focus/geometry queries
            focuser.get_target_geometry.return_value = geom
            sender.close()
            fake_ui.close.assert_called_once()
            focuser.focused.reset_mock()
            focuser.get_target_geometry.reset_mock()
            self.assertFalse(sender.move(100, 100, (1920, 1046)))
            self.assertFalse(sender.click(100, 100, (1920, 1046), hold=0.0))
            self.assertFalse(sender.scroll(100, 100, -1, (1920, 1046), step_delay=0.0))
            focuser.focused.assert_not_called()
            focuser.get_target_geometry.assert_not_called()
            # Idempotent second close
            sender.close()
            fake_ui.close.assert_called_once()

    def test_map_frame_to_x11_handles_titlebar_borders_identity_and_scaling(self) -> None:
        # Decorated Xwayland window (1920x1046 frame with 30px top titlebar -> 1920x1016 X11 display)
        self.assertEqual(map_frame_to_x11(960, 650, (1920, 1046), (1920, 1016)), (960, 620))
        # Click inside titlebar clamps to y=0
        self.assertEqual(map_frame_to_x11(960, 10, (1920, 1046), (1920, 1016)), (960, 0))
        # Thin 1px side/bottom borders + 31px top titlebar
        self.assertEqual(map_frame_to_x11(961, 651, (1922, 1048), (1920, 1016)), (960, 620))
        # Undecorated 1:1 match
        self.assertEqual(map_frame_to_x11(960, 620, (1920, 1016), (1920, 1016)), (960, 620))
        # Scaled capture (e.g. gamescope output scaling)
        self.assertEqual(map_frame_to_x11(1280, 720, (2560, 1440), (1920, 1080)), (960, 540))
        # Unavailable target size falls back to frame-clamped coords
        self.assertEqual(map_frame_to_x11(960, 650, (1920, 1046), None), (960, 650))

    def test_xdotool_pointer_sender_click_and_scroll(self) -> None:
        sender = XdotoolPointerSender(display=":1", window_id="12345", target_size_provider=lambda: (1920, 1046))
        completed = MagicMock(returncode=0)
        with patch("brautodrive.pointer_backend.subprocess.run", return_value=completed) as mock_run:
            self.assertTrue(sender.click(100, 200, (1920, 1046), hold=0.0))
            self.assertEqual(mock_run.call_count, 2)
            move_cmd = mock_run.call_args_list[0].args[0]
            click_cmd = mock_run.call_args_list[1].args[0]
            self.assertEqual(move_cmd, ["xdotool", "mousemove", "--window", "12345", "100", "200"])
            self.assertEqual(click_cmd, ["xdotool", "click", "--window", "12345", "1"])
            self.assertEqual(mock_run.call_args_list[0].kwargs["env"]["DISPLAY"], ":1")

            mock_run.reset_mock()
            self.assertTrue(sender.scroll(100, 200, -3, (1920, 1046), step_delay=0.02))
            scroll_cmd = mock_run.call_args_list[1].args[0]
            self.assertIn("5", scroll_cmd)
            self.assertIn("--repeat", scroll_cmd)
            self.assertIn("3", scroll_cmd)

    def test_xdotool_pointer_sender_subtracts_titlebar_from_display_geometry(self) -> None:
        sender = XdotoolPointerSender(display=":1")

        def fake_run(cmd, **_kwargs):
            if cmd == ["xdotool", "getdisplaygeometry"]:
                return MagicMock(returncode=0, stdout="1920 1016\n")
            return MagicMock(returncode=0, stdout="")

        with patch("brautodrive.pointer_backend.subprocess.run", side_effect=fake_run) as mock_run:
            self.assertTrue(sender.click(960, 650, (1920, 1046), hold=0.0))
            cmds = [c.args[0] for c in mock_run.call_args_list]
            self.assertEqual(
                cmds,
                [
                    ["xdotool", "getdisplaygeometry"],
                    ["xdotool", "mousemove", "960", "620"],
                    ["xdotool", "click", "1"],
                ],
            )
            # Second call reuses cached display geometry without re-querying xdotool
            mock_run.reset_mock()
            self.assertTrue(sender.click(100, 230, (1920, 1046), hold=0.0))
            cmds2 = [c.args[0] for c in mock_run.call_args_list]
            self.assertEqual(
                cmds2,
                [
                    ["xdotool", "mousemove", "100", "200"],
                    ["xdotool", "click", "1"],
                ],
            )

    def test_win32_pointer_sender_click_and_scroll(self) -> None:
        recorded_inputs = []

        def fake_send_input(count, inp_ptr, cb_size):
            self.assertEqual(count, 1)
            mi = inp_ptr._obj.mi
            recorded_inputs.append((inp_ptr._obj.type, mi.dx, mi.dy, mi.mouseData, mi.dwFlags, cb_size))
            return 1

        fake_user32 = MagicMock()
        fake_user32.GetSystemMetrics.side_effect = lambda idx: 1920 if idx == 0 else 1080
        fake_user32.SendInput.side_effect = fake_send_input
        geom = WindowGeometry(x=0, y=30, width=1920, height=1046, desktop_width=1920, desktop_height=1080)
        sender = Win32PointerSender(user32=fake_user32, geometry_provider=lambda: geom)

        expected_ax = round(0.5 * 65535)
        expected_ay = round((553.0 / 1080.0) * 65535)
        move_flags = 0x0001 | 0x8000 | 0x4000

        self.assertTrue(sender.click(960, 523, (1920, 1046), hold=0.0))
        self.assertEqual(len(recorded_inputs), 3)
        self.assertEqual(recorded_inputs[0][:5], (0, expected_ax, expected_ay, 0, move_flags))
        self.assertEqual(recorded_inputs[1][:5], (0, 0, 0, 0, 0x0002))
        self.assertEqual(recorded_inputs[2][:5], (0, 0, 0, 0, 0x0004))

        recorded_inputs.clear()
        self.assertTrue(sender.scroll(960, 523, -2, (1920, 1046), step_delay=0.0))
        self.assertEqual(len(recorded_inputs), 2)
        self.assertEqual(recorded_inputs[0][:5], (0, expected_ax, expected_ay, 0, move_flags))
        # MOUSEEVENTF_WHEEL = 0x0800, mouseData = (-2 * 120) & 0xFFFFFFFF
        self.assertEqual(recorded_inputs[1][:5], (0, 0, 0, (-240) & 0xFFFFFFFF, 0x0800))

    def test_win32_pointer_sender_without_geometry_provider_omits_virtualdesk(self) -> None:
        recorded_inputs = []

        def fake_send_input(count, inp_ptr, cb_size):
            self.assertEqual(count, 1)
            mi = inp_ptr._obj.mi
            recorded_inputs.append((inp_ptr._obj.type, mi.dx, mi.dy, mi.mouseData, mi.dwFlags, cb_size))
            return 1

        fake_user32 = MagicMock()
        fake_user32.GetSystemMetrics.side_effect = lambda idx: 1920 if idx == 0 else 1080
        fake_user32.SendInput.side_effect = fake_send_input
        sender = Win32PointerSender(user32=fake_user32)

        expected_ax = round(0.5 * 65535)
        expected_ay = round(0.5 * 65535)
        expected_move_flags = 0x0001 | 0x8000  # MOVE | ABSOLUTE without VIRTUALDESK (0x4000)

        self.assertTrue(sender.click(960, 540, (1920, 1080), hold=0.0))
        self.assertEqual(len(recorded_inputs), 3)
        self.assertEqual(recorded_inputs[0][:5], (0, expected_ax, expected_ay, 0, expected_move_flags))
        self.assertEqual(recorded_inputs[0][4] & 0x4000, 0)

    def test_create_pointer_sender_auto_falls_back_to_null_on_headless_linux(self) -> None:
        with (
            patch("brautodrive.pointer_backend.sys.platform", "linux"),
            patch("brautodrive.pointer_backend.EvdevPointerSender", side_effect=OSError("no uinput")),
            patch("brautodrive.pointer_backend.shutil.which", return_value=None),
            patch.dict("os.environ", {}, clear=True),
        ):
            sender = create_pointer_sender("auto")
            self.assertIsInstance(sender, NullPointerSender)

    def test_singleton_get_and_close_pointer_sender(self) -> None:
        with patch.dict("os.environ", {"BRAUTODRIVE_POINTER": "null"}):
            p1 = get_pointer_sender()
            p2 = get_pointer_sender()
            self.assertIs(p1, p2)
            self.assertIsInstance(p1, NullPointerSender)
            close_pointer_sender()
            p3 = get_pointer_sender()
            self.assertIsNot(p1, p3)


if __name__ == "__main__":
    unittest.main()
