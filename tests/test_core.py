from __future__ import annotations

import datetime as dt
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from cinema_watcher.models import (
    AppConfig,
    Show,
    WatchRule,
    extract_maoyan_cinema_id,
    normalize_cinema_url,
    normalize_text,
    validate_regex_pattern,
)
from cinema_watcher.source import _date_from_label, validate_cinema_url
from cinema_watcher.storage import StateStore


def make_show(
    cinema_id: str = "cinema-1",
    movie_id: str = "movie-1",
    movie_title: str = "星际漫游：新纪元",
    show_date: str = "2026-08-07",
    start: str = "10:30",
    language: str = "英语IMAX2D",
    hall: str = "IMAX 激光厅",
    booking: str = "https://www.maoyan.com/xseats/one",
) -> Show:
    return Show(
        cinema_id=cinema_id,
        cinema_name="测试影院",
        cinema_url="https://www.maoyan.com/cinema/1?cinemaId=1",
        movie_id=movie_id,
        movie_title=movie_title,
        show_date=show_date,
        start_time=start,
        end_time="12:55",
        language=language,
        hall=hall,
        booking_url=booking,
    )


class ModelTests(unittest.TestCase):
    def test_poll_interval_bounds(self) -> None:
        self.assertEqual(AppConfig.from_dict({"poll_seconds": 1}).poll_seconds, 15)
        self.assertEqual(AppConfig.from_dict({"poll_seconds": 15}).poll_seconds, 15)
        self.assertEqual(AppConfig.from_dict({"poll_seconds": 99999}).poll_seconds, 3600)

    def test_normalize_and_contains(self) -> None:
        self.assertEqual(normalize_text("  MOVIE　A "), "moviea")
        self.assertTrue(WatchRule.create("星际漫游").matches("星际漫游：新纪元"))

    def test_exact_and_regex_and_redos_guard(self) -> None:
        exact = WatchRule.create("星际漫游：新纪元", "exact")
        regex = WatchRule.create(r"星际漫游[:：].+纪元", "regex")
        self.assertTrue(exact.matches("星际漫游：新纪元"))
        self.assertFalse(exact.matches("新星际漫游：新纪元"))
        self.assertTrue(regex.matches("星际漫游：新纪元"))
        self.assertFalse(WatchRule.create("[", "regex").matches("任意"))

        with self.assertRaises(ValueError):
            validate_regex_pattern("(.+)+Z")
        self.assertFalse(WatchRule.create("(.+)+Z", "regex").matches("a" * 40))

    def test_rule_scope_selected_empty_never_expands_and_date_rejects_unparsed(self) -> None:
        rule = WatchRule.create(
            "星际漫游",
            cinema_ids=["cinema-1"],
            hall_or_version="IMAX, 杜比",
            date_from="2026-08-07",
            date_to="2026-08-10",
        )
        self.assertEqual(rule.scope_mode, "selected")
        self.assertTrue(rule.matches_show(make_show(cinema_id="cinema-1")))
        self.assertFalse(rule.matches_show(make_show(cinema_id="cinema-2")))
        self.assertFalse(rule.matches_show(make_show(language="国语2D", hall="5号厅")))
        self.assertTrue(rule.matches_show(make_show(language="英语2D", hall="杜比全景声厅")))
        self.assertFalse(rule.matches_show(make_show(show_date="2026-08-06")))
        self.assertFalse(rule.matches_show(make_show(show_date="2026-08-11")))
        # Unparsed / non-ISO date must NEVER bypass date range
        self.assertFalse(rule.matches_show(make_show(show_date="明天")))
        self.assertFalse(rule.matches_show(make_show(show_date="")))

        # Removing the last cinema keeps scope_mode='selected' -> matches NO cinemas
        rule.cinema_ids = []
        self.assertFalse(rule.applies_to_cinema("cinema-1"))
        self.assertFalse(rule.applies_to_cinema("cinema-2"))

    def test_show_key_stable_across_booking_url_and_missing_movie_id(self) -> None:
        first = make_show(movie_id="", booking="https://www.maoyan.com/xseats/111?from=a")
        second = make_show(movie_id="900001", booking="https://www.maoyan.com/xseats/111?from=b")
        self.assertEqual(first.key, second.key)
        self.assertNotEqual(first.key, make_show(start="11:00").key)


class SourceHelperTests(unittest.TestCase):
    def test_normalize_maoyan_urls_and_ids(self) -> None:
        expected = "https://www.maoyan.com/cinema/12345?cinemaId=12345"
        self.assertEqual(validate_cinema_url("12345"), expected)
        self.assertEqual(validate_cinema_url("https://www.maoyan.com/cinema/12345"), expected)
        self.assertEqual(validate_cinema_url("http://maoyan.com/cinema/12345"), expected)
        self.assertEqual(validate_cinema_url("maoyan.com/cinema/12345"), expected)
        self.assertEqual(validate_cinema_url("https://m.maoyan.com/shows/12345"), expected)
        self.assertEqual(validate_cinema_url("https://m.maoyan.com/cinema/movie?cinemaId=12345"), expected)
        self.assertEqual(extract_maoyan_cinema_id(expected), "12345")
        self.assertEqual(normalize_cinema_url("12345"), expected)

        for bad in (
            "",
            "https://example.com/cinema/12345",
            "https://www.maoyan.com/films/123",
            "javascript:alert(1)",
        ):
            with self.assertRaises(ValueError):
                validate_cinema_url(bad)

    def test_date_rollover_relative_and_invalid_explicit_year(self) -> None:
        self.assertEqual(_date_from_label("明天 1月1", dt.date(2026, 12, 31)), "2027-01-01")
        self.assertEqual(_date_from_label("周五 8月7", dt.date(2026, 8, 6)), "2026-08-07")
        self.assertEqual(_date_from_label("2026年12月25日", dt.date(2026, 11, 27)), "2026-12-25")
        self.assertEqual(_date_from_label("2027-01-03", dt.date(2026, 11, 27)), "2027-01-03")
        self.assertEqual(_date_from_label("明天", dt.date(2026, 11, 27)), "2026-11-28")
        # Explicit invalid date must return "" rather than shifting to 2028-02-29
        self.assertEqual(_date_from_label("2027年2月29日", dt.date(2026, 11, 27)), "")
        self.assertEqual(_date_from_label("未知时间", dt.date(2026, 11, 27)), "")


class StorageTests(unittest.TestCase):
    def test_first_scan_is_baseline_and_only_new_show_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "state.sqlite3")
            rule = WatchRule.create("星际漫游")
            baseline, new = store.process("cinema-1", rule, [make_show()])
            self.assertTrue(baseline)
            self.assertEqual(new, [])

            baseline, new = store.process("cinema-1", rule, [make_show()])
            self.assertFalse(baseline)
            self.assertEqual(new, [])

            added = make_show(start="11:00", booking="https://www.maoyan.com/xseats/two")
            baseline, new = store.process("cinema-1", rule, [make_show(), added])
            self.assertFalse(baseline)
            self.assertEqual(new, [added])

    def test_legacy_v010_db_with_rotated_url_upgrades_without_false_alert(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            db_path = Path(temporary) / "state.sqlite3"
            rule = WatchRule.create("星际漫游")
            old_show = make_show(booking="https://www.maoyan.com/xseats/old?token=1")
            rotated_show = make_show(booking="https://www.maoyan.com/xseats/new?token=2")

            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE baseline (cinema_id TEXT, rule_id TEXT, created_at TEXT, PRIMARY KEY (cinema_id, rule_id));
                CREATE TABLE seen_show (
                    cinema_id TEXT, rule_id TEXT, show_key TEXT,
                    movie_title TEXT, show_date TEXT, start_time TEXT,
                    first_seen TEXT, last_seen TEXT,
                    PRIMARY KEY (cinema_id, rule_id, show_key)
                );
                """
            )
            conn.execute("INSERT INTO baseline VALUES (?, ?, '2026-08-06T10:00:00')", ("cinema-1", rule.id))
            conn.execute(
                "INSERT INTO seen_show VALUES (?, ?, ?, ?, ?, ?, '2026-08-06T10:00:00', '2026-08-06T10:00:00')",
                ("cinema-1", rule.id, old_show.legacy_key, old_show.movie_title, old_show.show_date, old_show.start_time),
            )
            conn.commit()
            conn.close()

            store = StateStore(db_path)
            rebaselined, new_shows = store.process("cinema-1", rule, [rotated_show])
            self.assertTrue(rebaselined)
            self.assertEqual(new_shows, [])

            # Subsequent genuinely new show DOES alert
            added = make_show(start="15:00")
            rebaselined2, new_shows2 = store.process("cinema-1", rule, [rotated_show, added])
            self.assertFalse(rebaselined2)
            self.assertEqual(new_shows2, [added])

    def test_concurrent_legacy_migration_has_no_primary_key_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            db_path = Path(temporary) / "state.sqlite3"
            rule = WatchRule.create("星际漫游")
            show_a = make_show(booking="https://www.maoyan.com/xseats/a")
            show_b = make_show(booking="https://www.maoyan.com/xseats/b")

            store = StateStore(db_path)
            with store._write_tx() as db:
                db.execute("INSERT INTO baseline VALUES (?, ?, '2026-08-06T10:00:00', 0)", ("cinema-1", rule.id))
                for s in (show_a, show_b):
                    db.execute(
                        """
                        INSERT INTO seen_show
                        (cinema_id, rule_id, show_key, movie_id, movie_title, show_date, start_time,
                         hall, language, key_version, first_seen, last_seen)
                        VALUES (?, ?, ?, '', ?, ?, ?, '', '', 1, '2026-08-06T10:00:00', '2026-08-06T10:00:00')
                        """,
                        ("cinema-1", rule.id, s.legacy_key, s.movie_title, s.show_date, s.start_time),
                    )

            errors: list[Exception] = []
            barrier = threading.Barrier(2)

            def migrate(show: Show) -> None:
                try:
                    barrier.wait()
                    _, new = store.process("cinema-1", rule, [show])
                    self.assertEqual(new, [])
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=migrate, args=(show_a,))
            t2 = threading.Thread(target=migrate, args=(show_b,))
            t1.start()
            t2.start()
            t1.join()
            t2.join()
            self.assertEqual(errors, [])

    def test_commit_cinema_scan_and_outbox_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "state.sqlite3")
            rule = WatchRule.create("星际漫游")
            first = make_show(start="10:30")
            second = make_show(start="14:00")

            store.commit_cinema_scan("cinema-1", [(rule, [first])], True, "待推送…")
            self.assertEqual(store.list_alerts(), [])
            self.assertEqual(store.list_due_outbox(), [])

            _, new_map, payloads = store.commit_cinema_scan("cinema-1", [(rule, [first, second])], True, "待推送…")
            self.assertEqual(len(new_map), 1)
            self.assertEqual(len(payloads), 1)
            due = store.list_due_outbox()
            self.assertEqual(len(due), 1)
            self.assertEqual(store.list_alerts()[0].push_result, "待推送…")

            store.mark_outbox_sent(due[0], "Bark 已接受推送")
            self.assertEqual(store.list_due_outbox(), [])
            self.assertEqual(store.list_alerts()[0].push_result, "Bark 已接受推送")


if __name__ == "__main__":
    unittest.main()
