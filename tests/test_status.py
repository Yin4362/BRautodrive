"""Unit tests for live multi-status badges and bounded status log buffer."""

from __future__ import annotations

import unittest

from brautodrive.status import (
    StatusLogBuffer,
    StatusSnapshot,
    compute_status_badges,
    infer_log_level,
)


class TestComputeStatusBadges(unittest.TestCase):
    def test_idle_fallback_when_no_active_conditions(self) -> None:
        badges = compute_status_badges(StatusSnapshot())
        self.assertEqual([b.key for b in badges], ["idle"])

    def test_multiple_simultaneous_statuses_preserve_priority_order(self) -> None:
        snap = StatusSnapshot(
            monitoring=True,
            auto_drive=True,
            auto_limit=True,
            throttle_mode="advanced",
            has_red=True,
            red_hold=False,
            stop_mark=True,
            at_plat=True,
            creep_active=True,
            door_prompt_seen=True,
            aws_trig=True,
            yellow_limit=45,
            sig_cap=60,
            ato_regime="BRAKE_STOP",
            key_busy=True,
        )
        badges = compute_status_badges(snap)
        keys = [b.key for b in badges]
        self.assertEqual(
            keys,
            [
                "auto_drive",
                "red_sig",
                "aws",
                "creep",
                "door_prompt",
                "stop_mark",
                "at_plat",
                "yel_lim",
                "sig_cap",
                "ato_regime",
                "key_busy",
            ],
        )
        texts = {b.key: b.text for b in badges}
        self.assertIn("45", texts["yel_lim"])
        self.assertIn("60", texts["sig_cap"])
        self.assertEqual(texts["ato_regime"], "ATO: BRAKE_STOP")

    def test_red_hold_supersedes_red_sig(self) -> None:
        snap = StatusSnapshot(has_red=True, red_hold=True)
        keys = [b.key for b in compute_status_badges(snap)]
        self.assertIn("red_hold", keys)
        self.assertNotIn("red_sig", keys)

    def test_arriving_distance_and_pass_station(self) -> None:
        arr = compute_status_badges(StatusSnapshot(arr_act=True, arr_mi=0.34))
        self.assertEqual([b.key for b in arr], ["arriving"])
        self.assertIn("0.34mi", arr[0].text)

        passing = compute_status_badges(StatusSnapshot(is_pass_station=True))
        self.assertEqual([b.key for b in passing], ["pass_sta"])

    def test_doors_open_and_close_doors_badges(self) -> None:
        b_open_btn = compute_status_badges(StatusSnapshot(open_doors_ready=True, door_prompt_seen=True))
        self.assertEqual([b.key for b in b_open_btn], ["open_doors"])

        b_open = compute_status_badges(StatusSnapshot(doors_open=True, door_prompt_seen=True))
        self.assertEqual([b.key for b in b_open], ["doors_open"])

        b_close = compute_status_badges(
            StatusSnapshot(doors_open=True, close_doors_ready=True, door_prompt_seen=True)
        )
        self.assertEqual([b.key for b in b_close], ["close_doors"])

        b_bell = compute_status_badges(
            StatusSnapshot(signal_bell_ready=True, door_prompt_seen=True)
        )
        self.assertEqual([b.key for b in b_bell], ["signal_bell"])

    def test_ato_regime_hidden_in_arcade_mode(self) -> None:
        snap = StatusSnapshot(
            auto_drive=True,
            throttle_mode="arcade",
            ato_regime="CRUISE",
        )
        keys = [b.key for b in compute_status_badges(snap)]
        self.assertEqual(keys, ["auto_drive"])

    def test_paused_and_limit_off_shown_together(self) -> None:
        snap = StatusSnapshot(monitoring=False, auto_limit=False)
        keys = [b.key for b in compute_status_badges(snap)]
        self.assertEqual(keys, ["paused", "limit_off"])


class TestStatusLogBuffer(unittest.TestCase):
    def test_append_multiple_distinct_entries(self) -> None:
        buf = StatusLogBuffer(max_entries=10, dedup_window_s=5.0)
        self.assertEqual(buf.append("偵測到 Cancel AWS，已按 Q 鍵", now=1.0, timestamp="12:00:01"), (True, False))
        self.assertEqual(buf.append("自動駕駛已啟用", now=2.0, timestamp="12:00:02"), (True, False))
        self.assertEqual(len(buf.entries), 2)
        self.assertEqual(buf.entries[0].format(), "[12:00:01] 偵測到 Cancel AWS，已按 Q 鍵")
        self.assertEqual(buf.entries[1].format(), "[12:00:02] 自動駕駛已啟用")

    def test_consecutive_duplicates_collapse_within_window(self) -> None:
        buf = StatusLogBuffer(max_entries=10, dedup_window_s=5.0)
        self.assertEqual(buf.append("紅燈停定", now=10.0, timestamp="12:00:10"), (True, False))
        self.assertEqual(buf.append("紅燈停定", now=12.0, timestamp="12:00:12"), (True, True))
        self.assertEqual(len(buf.entries), 1)
        self.assertEqual(buf.entries[0].count, 2)
        self.assertEqual(buf.entries[0].format(), "[12:00:12] 紅燈停定 (x2)")

        # Outside window -> appends new line
        self.assertEqual(buf.append("紅燈停定", now=20.0, timestamp="12:00:20"), (True, False))
        self.assertEqual(len(buf.entries), 2)

    def test_max_entries_eviction_and_clear(self) -> None:
        buf = StatusLogBuffer(max_entries=3)
        for i in range(5):
            buf.append(f"msg {i}", now=float(i), timestamp=f"00:00:0{i}")
        self.assertEqual([e.message for e in buf.entries], ["msg 2", "msg 3", "msg 4"])

        buf.clear()
        self.assertEqual(buf.entries, ())

    def test_blank_messages_ignored(self) -> None:
        buf = StatusLogBuffer()
        self.assertEqual(buf.append("   ", now=1.0), (False, False))
        self.assertEqual(buf.entries, ())

    def test_infer_log_level(self) -> None:
        self.assertEqual(infer_log_level("畫面擷取啟動失敗：boom"), "error")
        self.assertEqual(infer_log_level("偵測到 Cancel AWS，已按 Q 鍵"), "warn")
        self.assertEqual(infer_log_level("進階油門（Class 387）：手柄調整至 P2"), "action")
        self.assertEqual(infer_log_level("一般訊息"), "info")


if __name__ == "__main__":
    unittest.main()
