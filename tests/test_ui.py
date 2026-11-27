from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from cinema_watcher.models import Show, WatchRule
from cinema_watcher.ui import CinemaWatcherApp


class UiTests(unittest.TestCase):
    def test_ui_custom_cinema_alias_filter_scope_safety_and_nonblocking_alert(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
            os.environ, {"CINEMA_WATCHER_DATA_DIR": temporary}
        ):
            app = CinemaWatcherApp()
            try:
                app.update_idletasks()
                self.assertEqual(len(app.notebook.tabs()), 4)
                self.assertEqual(len(app.cinema_tree.get_children()), 0)

                # Add a first cinema and a second custom cinema using bare numeric ID
                app.cinema_url_var.set("10001")
                app.cinema_name_var.set("示例影城A")
                app._add_cinema()
                app.cinema_url_var.set("12345")
                app.cinema_name_var.set("我的常用IMAX备注")
                app._add_cinema()
                self.assertEqual(len(app.config_data.cinemas), 2)
                custom_cinema = app.config_data.cinemas[1]
                self.assertEqual(custom_cinema.url, "https://www.maoyan.com/cinema/12345?cinemaId=12345")

                # Add rule scoped ONLY to custom_cinema
                app._selected_rule_scope_mode = "selected"
                app._selected_rule_cinema_ids = [custom_cinema.id]
                app.rule_pattern_var.set("示例电影")
                app.rule_hall_var.set("IMAX")
                app._add_rule()
                self.assertEqual(len(app.config_data.rules), 1)
                self.assertEqual(app.config_data.rules[0].scope_mode, "selected")

                # Show returned with Maoyan official name (differs from custom alias!)
                show = Show(
                    cinema_id=custom_cinema.id,
                    cinema_name="猫眼官方影城名称",
                    cinema_url=custom_cinema.url,
                    movie_id="1",
                    movie_title="示例电影",
                    show_date="2026-12-01",
                    start_time="19:30",
                    end_time="22:00",
                    language="英语IMAX2D",
                    hall="IMAX 激光厅",
                    booking_url="https://www.maoyan.com/xseats/demo",
                )
                app._handle_scan(
                    {
                        "cinema_id": custom_cinema.id,
                        "revision": app.engine.config_revision,
                        "shows": [show],
                        "matched_keys": {show.key},
                        "new_keys": {show.key},
                        "movie_titles": ["示例电影"],
                    }
                )
                # Filter by custom alias MUST still show the matched row via cinema_id
                app.filter_cinema_var.set("我的常用IMAX备注")
                app._render_show_table()
                self.assertEqual(len(app.show_tree.get_children()), 1)

                # Next empty scan must prune expired show from _cinema_new_keys (bounded cache)
                app._handle_scan(
                    {
                        "cinema_id": custom_cinema.id,
                        "revision": app.engine.config_revision,
                        "shows": [],
                        "matched_keys": set(),
                        "new_keys": set(),
                        "movie_titles": [],
                    }
                )
                self.assertEqual(app._cinema_new_keys[custom_cinema.id], set())

                # Deleting the targeted cinema MUST NOT expand rule to remaining cinema
                app.cinema_tree.selection_set(custom_cinema.id)
                with patch("tkinter.messagebox.askyesno", return_value=True):
                    app._delete_cinema()
                self.assertEqual(app.config_data.rules[0].scope_mode, "selected")
                self.assertEqual(app.config_data.rules[0].cinema_ids, [])
                self.assertFalse(app.config_data.rules[0].applies_to_cinema(app.config_data.cinemas[0].id))

                # Delayed scan for deleted cinema MUST be dropped
                app._handle_scan({"cinema_id": custom_cinema.id, "shows": [show], "matched_keys": {show.key}})
                self.assertNotIn(custom_cinema.id, app._cinema_shows)

                # Stale probe result for another cinema MUST NOT overwrite current URL's name input
                app._probe_seq = 5
                app.cinema_url_var.set("https://www.maoyan.com/cinema/99999")
                app.cinema_name_var.set("影院B")
                app._handle_probe_ok(
                    {"seq": 5, "maoyan_id": "11111", "result": type("R", (), {"cinema_name": "影院A", "movie_titles": []})()}
                )
                self.assertEqual(app.cinema_name_var.get(), "影院B")

                # Disk save failure must NOT mutate in-memory config_data
                prev_rule_count = len(app.config_data.rules)
                app.rule_pattern_var.set("应回滚影片")
                with patch("cinema_watcher.ui.save_config", side_effect=OSError("disk full")), patch(
                    "tkinter.messagebox.showerror"
                ):
                    app._add_rule()
                self.assertEqual(len(app.config_data.rules), prev_rule_count)

                # Stale stopped event with old run_id must NOT reset buttons of newer run
                app._active_run_id = 3
                app.start_button.configure(text="停止监测")
                app._dispatch_event("stopped", {"run_id": 2})
                self.assertEqual(app.start_button.cget("text"), "停止监测")

                # Alert popup queue stays bounded to 30 messages
                for i in range(45):
                    app._handle_new(
                        {
                            "title": f"发现新排片 #{i}",
                            "body": "场次详情",
                            "push_result": "仅电脑端提醒",
                            "target_url": show.booking_url,
                            "desktop_toast": True,
                            "sound": False,
                        }
                    )
                self.assertEqual(len(app._alert_messages), 30)
                self.assertEqual(app._alert_total_count, 45)

                # Exception in one event handler must NOT stop subsequent event processing
                app.event_queue.put(("history_updated", None))
                app.event_queue.put(("log", "事件泵存活"))
                with patch.object(app, "_refresh_history_tree", side_effect=RuntimeError("db error")):
                    app._drain_events()
                self.assertIn("事件泵存活", app.log_text.get("1.0", "end"))
            finally:
                app._on_close()


if __name__ == "__main__":
    unittest.main()
