from __future__ import annotations

import http.client
import queue
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from cinema_watcher.models import AppConfig, Cinema, NotificationSettings, QuietHours, Show, WatchRule
from cinema_watcher.monitor import MonitorEngine, quiet_seconds_remaining
from cinema_watcher.notifier import NotificationError
from cinema_watcher.source import SourceError


def make_show(cinema: Cinema, movie_title: str = "示例电影", start_time: str = "13:00", hall: str = "IMAX 激光厅") -> Show:
    return Show(
        cinema_id=cinema.id,
        cinema_name=cinema.name,
        cinema_url=cinema.url,
        movie_id="100001",
        movie_title=movie_title,
        show_date="2026-08-16",
        start_time=start_time,
        end_time="16:00",
        language="英语IMAX2D",
        hall=hall,
        booking_url="https://www.maoyan.com/xseats/example",
    )


class MonitorTests(unittest.TestCase):
    def test_quiet_period_boundaries_and_overnight_wrap(self) -> None:
        self.assertEqual(quiet_seconds_remaining(datetime(2026, 8, 9, 0, 0, 0)), 8 * 60 * 60)
        self.assertEqual(quiet_seconds_remaining(datetime(2026, 8, 9, 7, 59, 59)), 1)
        self.assertEqual(quiet_seconds_remaining(datetime(2026, 8, 9, 8, 0, 0)), 0)
        self.assertEqual(quiet_seconds_remaining(datetime(2026, 8, 9, 23, 59, 59)), 0)

        disabled = QuietHours(enabled=False, start_hour=0, end_hour=8)
        self.assertEqual(quiet_seconds_remaining(datetime(2026, 8, 9, 3, 0, 0), disabled), 0)

        overnight = QuietHours(enabled=True, start_hour=23, end_hour=7)
        self.assertEqual(quiet_seconds_remaining(datetime(2026, 8, 9, 23, 0, 0), overnight), 8 * 3600)
        self.assertEqual(quiet_seconds_remaining(datetime(2026, 8, 9, 6, 30, 0), overnight), 1800)
        self.assertEqual(quiet_seconds_remaining(datetime(2026, 8, 9, 12, 0, 0), overnight), 0)

    def test_manual_check_honors_allow_manual_setting(self) -> None:
        cinema = Cinema.create("测试影院", "https://www.maoyan.com/cinema/1")
        config = AppConfig(
            cinemas=[cinema],
            rules=[WatchRule.create("示例电影", "exact")],
            quiet_hours=QuietHours(enabled=True, start_hour=0, end_hour=8, allow_manual_check=False),
        )
        source = Mock(spec=["fetch", "close"])
        events: queue.Queue[tuple[str, object]] = queue.Queue()

        with tempfile.TemporaryDirectory() as temporary:
            engine = MonitorEngine(config, Path(temporary), events)
            engine.source = source
            with patch("cinema_watcher.monitor.quiet_seconds_remaining", return_value=60):
                engine._run_once()

        source.fetch.assert_not_called()
        captured = []
        while not events.empty():
            captured.append(events.get_nowait())
        self.assertTrue(any(kind == "checked" and payload.get("skipped") for kind, payload in captured))

    def test_incomplete_read_never_kills_monitor_or_drops_local_alert_and_retries_via_outbox(self) -> None:
        cinema = Cinema.create("测试影院", "https://www.maoyan.com/cinema/1")
        config = AppConfig(
            cinemas=[cinema],
            rules=[WatchRule.create("示例电影")],
            notification=NotificationSettings("bark", "demo-key", ""),
        )
        source = Mock(spec=["fetch", "close"])
        first = make_show(cinema, start_time="13:00")
        added = make_show(cinema, start_time="16:30")
        source.fetch.side_effect = [[first], [first, added], [first, added]]
        events: queue.Queue[tuple[str, object]] = queue.Queue()

        with tempfile.TemporaryDirectory() as temporary:
            engine = MonitorEngine(config, Path(temporary), events)
            engine.source = source

            # Baseline scan
            engine.scan_all(manual=True)

            # Discovery scan: push fails with raw IncompleteRead
            with patch(
                "cinema_watcher.monitor.send_notification",
                side_effect=http.client.IncompleteRead(b"half"),
            ):
                engine.scan_all(manual=True)

            # Local alert MUST still have fired and history MUST contain the show
            captured = []
            while not events.empty():
                captured.append(events.get_nowait())
            self.assertTrue(any(kind == "new" for kind, _ in captured))
            alerts = engine.store.list_alerts()
            self.assertEqual(len(alerts), 1)
            self.assertIn("推送重试中", alerts[0].push_result)

            # Force outbox next_retry_at due and run next scan with healthy push -> outbox succeeds!
            with engine.store._write_tx() as db:
                db.execute("UPDATE notification_outbox SET next_retry_at='2000-01-01T00:00:00'")
            with patch("cinema_watcher.monitor.send_notification", return_value="Bark 已接受推送") as send:
                engine.scan_all(manual=True)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(engine.store.list_alerts()[0].push_result, "Bark 已接受推送")

    def test_stale_inflight_scan_discarded_after_rule_change_and_reset(self) -> None:
        cinema = Cinema.create("测试影院", "https://www.maoyan.com/cinema/1")
        rule = WatchRule.create("电影A", "exact")
        config = AppConfig(cinemas=[cinema], rules=[rule])

        entered_fetch = threading.Event()
        release_fetch = threading.Event()

        class BlockingSource:
            def __init__(self) -> None:
                self.calls = 0

            def fetch(self, c: Cinema) -> list[Show]:
                self.calls += 1
                if self.calls == 1:
                    entered_fetch.set()
                    release_fetch.wait(timeout=5)
                    return [make_show(c, movie_title="电影A")]
                return [make_show(c, movie_title="电影B")]

            def close(self) -> None:
                pass

        events: queue.Queue[tuple[str, object]] = queue.Queue()
        with tempfile.TemporaryDirectory() as temporary:
            engine = MonitorEngine(config, Path(temporary), events)
            engine.source = BlockingSource()  # type: ignore[assignment]

            t = threading.Thread(target=engine.scan_all, kwargs={"manual": True})
            t.start()
            self.assertTrue(entered_fetch.wait(timeout=3))

            # While old scan is blocked in fetch, user edits rule A -> B and resets baseline
            new_cfg = AppConfig(
                cinemas=[cinema],
                rules=[WatchRule(id=rule.id, pattern="电影B", mode="exact")],
            )
            engine.update_config(new_cfg)
            engine.reset_baseline(rule_id=rule.id)
            release_fetch.set()
            t.join(timeout=3)

            # Next scan for Movie B MUST establish a fresh baseline (NOT false-alert Movie B as new!)
            engine.scan_all(manual=True)
            self.assertEqual(engine.store.list_alerts(), [])

    def test_config_change_wakes_idle_wait_immediately(self) -> None:
        cinema = Cinema.create("测试影院", "https://www.maoyan.com/cinema/1")
        config = AppConfig(poll_seconds=3600, cinemas=[cinema], rules=[WatchRule.create("示例电影")])
        events: queue.Queue[tuple[str, object]] = queue.Queue()
        with tempfile.TemporaryDirectory() as temporary:
            engine = MonitorEngine(config, Path(temporary), events)
            started = time.monotonic() - 20.0
            finished = threading.Event()

            def waiter() -> None:
                engine._wait_between_cycles(started, 0.0, run_id=1)
                finished.set()

            t = threading.Thread(target=waiter, daemon=True)
            t.start()
            time.sleep(0.05)
            self.assertFalse(finished.is_set())

            # Shorten poll_seconds from 3600 -> 15 (already elapsed 20s) -> must wake immediately!
            updated = AppConfig(poll_seconds=15, cinemas=[cinema], rules=[WatchRule.create("示例电影")])
            engine.update_config(updated)
            self.assertTrue(finished.wait(timeout=1.5))

    def test_issue_is_pushed_once_and_recovery_is_pushed(self) -> None:
        cinema = Cinema.create("测试影院", "https://www.maoyan.com/cinema/1")
        config = AppConfig(
            poll_seconds=60,
            cinemas=[cinema],
            rules=[WatchRule.create("示例电影", "exact")],
            notification=NotificationSettings("serverchan", "send-key", ""),
        )
        source = Mock(spec=["fetch", "close"])
        source.fetch.side_effect = [
            SourceError("猫眼返回 403 Forbidden", is_rate_limited=True),
            SourceError("猫眼返回 403 Forbidden", is_rate_limited=True),
            [make_show(cinema)],
        ]

        with tempfile.TemporaryDirectory() as temporary:
            engine = MonitorEngine(config, Path(temporary), queue.Queue())
            engine.source = source
            with patch("cinema_watcher.monitor.send_notification", return_value="Server酱已接受推送") as send:
                engine.scan_all(manual=True)
                engine.scan_all(manual=True)
                engine.scan_all(manual=True)

        self.assertEqual(send.call_count, 2)
        self.assertIn("排片监测异常", send.call_args_list[0].args[1])
        self.assertIn("排片监测已恢复", send.call_args_list[1].args[1])

    def test_rate_limit_triggers_backoff_for_automatic_scans_and_cleanup_error_isolated(self) -> None:
        cinema = Cinema.create("测试影院", "https://www.maoyan.com/cinema/1")
        config = AppConfig(
            poll_seconds=60,
            cinemas=[cinema],
            rules=[WatchRule.create("示例电影", "exact")],
        )
        source = Mock(spec=["fetch", "close"])
        source.fetch.side_effect = [SourceError("403 Forbidden", is_rate_limited=True), [make_show(cinema)]]

        with tempfile.TemporaryDirectory() as temporary:
            engine = MonitorEngine(config, Path(temporary), queue.Queue())
            engine.source = source
            with patch.object(engine.store, "cleanup", side_effect=RuntimeError("db locked")):
                engine.scan_all(manual=False)
                engine.scan_all(manual=False)
                self.assertEqual(source.fetch.call_count, 1)
                engine.scan_all(manual=True)
                self.assertEqual(source.fetch.call_count, 2)

    def test_no_fake_push_error_when_provider_is_none(self) -> None:
        cinema = Cinema.create("测试影院", "https://www.maoyan.com/cinema/1")
        config = AppConfig(
            cinemas=[cinema],
            rules=[WatchRule.create("示例电影")],
            notification=NotificationSettings(provider="none"),
        )
        source = Mock(spec=["fetch", "close"])
        source.fetch.side_effect = [
            [make_show(cinema, start_time="13:00")],
            [make_show(cinema, start_time="13:00"), make_show(cinema, start_time="16:30")],
        ]
        events: queue.Queue[tuple[str, object]] = queue.Queue()

        with tempfile.TemporaryDirectory() as temporary:
            engine = MonitorEngine(config, Path(temporary), events)
            engine.source = source
            engine.scan_all()
            engine.scan_all()
            alerts = engine.store.list_alerts()

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].start_time, "16:30")
        captured = []
        while not events.empty():
            captured.append(events.get_nowait())
        self.assertFalse(any(kind == "error" for kind, _ in captured))
        self.assertTrue(any(kind == "new" for kind, _ in captured))


if __name__ == "__main__":
    unittest.main()
