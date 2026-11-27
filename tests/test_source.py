from __future__ import annotations

import unittest
from types import SimpleNamespace

from cinema_watcher.models import Cinema
from cinema_watcher.source import MaoyanSource, SourceError


class FakeBrowser:
    def __init__(self, payload: object, status_code: int | None = 200):
        self.payload = payload
        self.status_code = status_code
        self.page_closed = False
        self.browser_closed = False
        self.render_options = {}

    def render(self, url: str, **kwargs):
        self.render_options = kwargs
        return SimpleNamespace(title="", text="", url=url, status_code=self.status_code)

    def evaluate(self, expression: str):
        return self.payload

    def close_page(self):
        self.page_closed = True

    def close(self):
        self.browser_closed = True


class SourceErrorTests(unittest.TestCase):
    def make_source(self, payload: object, status_code: int | None = 200) -> MaoyanSource:
        source = MaoyanSource.__new__(MaoyanSource)
        source.browser = FakeBrowser(payload, status_code=status_code)
        return source

    def test_http_403_is_reported_as_rate_limited_error(self) -> None:
        source = self.make_source(
            {
                "cinemaName": "",
                "pageTitle": "403 Forbidden",
                "pageText": "403 Forbidden\nopenresty",
                "showListCount": 0,
                "shows": [],
            },
            status_code=403,
        )
        with self.assertRaises(SourceError) as ctx:
            source.fetch(Cinema.create("测试影院", "https://www.maoyan.com/cinema/1"))
        self.assertTrue(ctx.exception.is_rate_limited)
        self.assertIn("403 Forbidden", str(ctx.exception))

    def test_address_containing_403_does_not_false_positive_when_shows_exist(self) -> None:
        source = self.make_source(
            {
                "cinemaName": "测试影城",
                "cinemaAddress": "示例市示例区示例路 403 号",
                "pageTitle": "测试影城 - 猫眼电影",
                "pageUrl": "https://www.maoyan.com/cinema/1",
                "pageText": "测试影城 地址：示例市示例区示例路 403 号",
                "showListCount": 1,
                "dateItemCount": 1,
                "rawRowCount": 1,
                "skippedRowCount": 0,
                "datePanelMismatchCount": 0,
                "movieTitles": ["经典重映  4K"],
                "shows": [
                    {
                        "movieId": "99",
                        "movieTitle": "经典重映  4K",
                        "dateLabel": "周六 12月5",
                        "startTime": "14:00",
                        "endTime": "16:00",
                        "language": "原版2D",
                        "hall": "3号厅",
                        "bookingUrl": "https://www.maoyan.com/xseats/123",
                    }
                ],
            },
            status_code=200,
        )
        result = source.fetch_detail(Cinema.create("测试影城", "12345"))
        self.assertEqual(len(result.shows), 1)
        self.assertEqual(result.shows[0].movie_title, "经典重映 4K")
        self.assertEqual(result.movie_titles, ["经典重映 4K"])

    def test_empty_shell_without_dates_is_rejected_not_empty_baseline(self) -> None:
        source = self.make_source(
            {
                "cinemaName": "测试影城",
                "pageTitle": "测试影城",
                "pageText": "加载中",
                "showListCount": 1,
                "dateItemCount": 0,
                "rawRowCount": 0,
                "shows": [],
            }
        )
        with self.assertRaisesRegex(SourceError, "尚未加载完整"):
            source.fetch(Cinema.create("测试影院", "12345"))

    def test_broken_row_selectors_raise_structure_error(self) -> None:
        source = self.make_source(
            {
                "cinemaName": "测试影城",
                "pageTitle": "测试影城",
                "pageText": "排片",
                "showListCount": 2,
                "dateItemCount": 2,
                "rawRowCount": 10,
                "skippedRowCount": 10,
                "shows": [],
            }
        )
        with self.assertRaisesRegex(SourceError, "结构可能已变更"):
            source.fetch(Cinema.create("测试影院", "12345"))

    def test_date_panel_mismatch_raises_structure_error(self) -> None:
        source = self.make_source(
            {
                "cinemaName": "测试影城",
                "pageTitle": "测试影城",
                "pageText": "排片",
                "showListCount": 1,
                "dateItemCount": 3,
                "datePanelMismatchCount": 1,
                "rawRowCount": 0,
                "shows": [],
            }
        )
        with self.assertRaisesRegex(SourceError, "不匹配"):
            source.fetch(Cinema.create("测试影院", "12345"))

    def test_unparseable_dates_rejected_as_incomplete_sample(self) -> None:
        source = self.make_source(
            {
                "cinemaName": "测试影城",
                "pageTitle": "测试影城",
                "pageText": "排片",
                "showListCount": 1,
                "dateItemCount": 1,
                "rawRowCount": 1,
                "shows": [
                    {
                        "movieId": "1",
                        "movieTitle": "测试片",
                        "dateLabel": "2027年2月29日",
                        "startTime": "14:00",
                        "endTime": "16:00",
                        "language": "原版2D",
                        "hall": "1号厅",
                        "bookingUrl": "https://www.maoyan.com/xseats/1",
                    }
                ],
            }
        )
        with self.assertRaisesRegex(SourceError, "日期无法识别"):
            source.fetch(Cinema.create("测试影院", "12345"))

    def test_missing_schedule_area_is_reported(self) -> None:
        source = self.make_source(
            {
                "cinemaName": "",
                "pageTitle": "猫眼电影",
                "pageText": "页面内容",
                "showListCount": 0,
                "shows": [],
            }
        )
        with self.assertRaisesRegex(SourceError, "没有找到排片区域"):
            source.fetch(Cinema.create("测试影院", "https://www.maoyan.com/cinema/1"))

    def test_explicitly_empty_schedule_is_valid(self) -> None:
        source = self.make_source(
            {
                "cinemaName": "测试影院",
                "pageTitle": "测试影院",
                "pageText": "暂无排片",
                "showListCount": 0,
                "shows": [],
            }
        )
        self.assertEqual(source.fetch(Cinema.create("测试影院", "https://www.maoyan.com/cinema/1")), [])
        self.assertTrue(source.browser.page_closed)
        self.assertIn("ready_expression", source.browser.render_options)


if __name__ == "__main__":
    unittest.main()
