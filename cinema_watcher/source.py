from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from pathlib import Path

from .edge_cdp import CdpError, EdgeBrowser
from .models import Cinema, Show, clean_display_text, normalize_cinema_url


class SourceError(RuntimeError):
    def __init__(self, message: str, *, is_rate_limited: bool = False):
        super().__init__(message)
        self.is_rate_limited = is_rate_limited


@dataclass(frozen=True)
class CinemaScanResult:
    cinema_name: str
    cinema_address: str
    shows: list[Show]
    movie_titles: list[str]


MAOYAN_READY_SIGNATURE = r"""
(() => {
  const title = document.title || '';
  const text = document.body ? document.body.innerText.slice(0, 1500) : '';
  const summary = `${title}\n${text}`;
  const terminal = /403\s*forbidden|openresty|访问过于频繁|安全验证|请输入验证码|异常访问|滑块验证|暂无排片|暂无场次|暂无电影|暂无影讯/i.test(summary);
  const showLists = document.querySelectorAll('.show-list').length;
  const dates = document.querySelectorAll('.show-list .show-date .date-item').length;
  const containers = document.querySelectorAll('.show-list > .plist-container').length;
  const rows = document.querySelectorAll('.show-list table.plist tbody tr');
  let validRows = 0;
  for (const row of rows) {
    const bt = row.querySelector('.begin-time');
    if (bt && bt.textContent.trim()) validRows += 1;
  }
  if (terminal) return `terminal|${showLists}|${dates}|${validRows}`;
  // Never treat an empty .show-list shell (dates===0 && validRows===0) as ready
  if (validRows > 0) return `rows|${showLists}|${dates}|${containers}|${validRows}`;
  if (showLists > 0 && dates > 0 && containers > 0 && rows.length === 0) {
    return `empty_rows|${showLists}|${dates}|${containers}|0`;
  }
  return '';
})()
"""


EXTRACT_MAOYAN_SHOWS = r"""
(() => {
  const clean = (node) => node ? node.textContent.replace(/\s+/g, ' ').trim() : '';
  const absolute = (href) => {
    try { return href ? new URL(href, location.origin).href : location.href; }
    catch (_) { return location.href; }
  };
  const movieCards = [...document.querySelectorAll('.movie')];
  const movieTitles = [];
  const seenTitles = new Set();
  const shows = [];
  let dateItemCount = 0;
  let containerCount = 0;
  let rawRowCount = 0;
  let skippedRowCount = 0;
  let datePanelMismatchCount = 0;

  for (const block of document.querySelectorAll('.show-list')) {
    const title = clean(block.querySelector('.movie-name'));
    if (!title) continue;
    if (!seenTitles.has(title)) {
      seenTitles.add(title);
      movieTitles.push(title);
    }
    const index = block.getAttribute('data-index');
    const movieCard = movieCards.find(card => card.getAttribute('data-index') === index);
    const movieId = movieCard ? (movieCard.getAttribute('data-movieid') || '') : '';
    const dates = [...block.querySelectorAll('.show-date .date-item')];
    const containers = [...block.querySelectorAll(':scope > .plist-container')];
    dateItemCount += dates.length;
    containerCount += containers.length;
    if (dates.length > 0 && containers.length !== dates.length) {
      datePanelMismatchCount += 1;
    }
    dates.forEach((dateNode, dateIndex) => {
      const container = containers[dateIndex];
      if (!container) return;
      const rows = [...container.querySelectorAll('table.plist tbody tr')];
      rawRowCount += rows.length;
      for (const row of rows) {
        const startTime = clean(row.querySelector('.begin-time'));
        if (!startTime) {
          skippedRowCount += 1;
          continue;
        }
        const buy = row.querySelector('a.modal-buy-btn, a[href*="/xseats/"]');
        shows.push({
          movieId,
          movieTitle: title,
          dateLabel: clean(dateNode),
          startTime,
          endTime: clean(row.querySelector('.end-time')).replace(/散场$/, ''),
          language: clean(row.querySelector('.lang')),
          hall: clean(row.querySelector('.hall')),
          bookingUrl: absolute(buy ? buy.getAttribute('href') : '')
        });
      }
    });
  }
  return {
    cinemaName: clean(document.querySelector('.cinema-brief-container h1, .cinema-brief-container .name')),
    cinemaAddress: clean(document.querySelector('.cinema-brief-container .address')),
    pageTitle: document.title,
    pageUrl: location.href,
    pageText: document.body ? document.body.innerText.slice(0, 5000) : '',
    showListCount: document.querySelectorAll('.show-list').length,
    movieCardCount: movieCards.length,
    dateItemCount,
    containerCount,
    rawRowCount,
    skippedRowCount,
    datePanelMismatchCount,
    movieTitles,
    shows
  };
})()
"""


def validate_cinema_url(url: str) -> str:
    return normalize_cinema_url(url)


def _date_from_label(label: str, today: dt.date | None = None) -> str:
    """Parse Maoyan date label into strict ISO YYYY-MM-DD, or '' if unparseable/invalid."""
    cleaned = clean_display_text(label)
    if not cleaned:
        return ""
    ref_today = today or dt.date.today()

    # 1. Explicit full year-month-day: never fall through if the explicit date is invalid (e.g. 2027-02-29)
    iso_match = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", cleaned)
    if iso_match:
        try:
            return dt.date(
                int(iso_match.group(1)),
                int(iso_match.group(2)),
                int(iso_match.group(3)),
            ).isoformat()
        except ValueError:
            return ""

    # 2. Month-day (e.g. "明天 1月1", "周六 11月28") with nearest-year rollover
    md_match = re.search(r"(\d{1,2})月(\d{1,2})", cleaned)
    if md_match:
        month, day = int(md_match.group(1)), int(md_match.group(2))
        candidates: list[dt.date] = []
        for year in (ref_today.year - 1, ref_today.year, ref_today.year + 1):
            try:
                candidates.append(dt.date(year, month, day))
            except ValueError:
                continue
        if not candidates:
            return ""
        selected = min(candidates, key=lambda value: abs((value - ref_today).days))
        return selected.isoformat()

    # 3. Relative Chinese labels when no explicit date is attached
    for token, offset in (("大后天", 3), ("后天", 2), ("明天", 1), ("今天", 0)):
        if token in cleaned:
            return (ref_today + dt.timedelta(days=offset)).isoformat()

    return ""


def _int_metric(payload: dict[str, object], key: str, default: int = 0) -> int:
    try:
        return int(payload.get(key, default))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


class MaoyanSource:
    def __init__(self, profile_dir: Path):
        self.browser = EdgeBrowser(profile_dir=profile_dir, headless=True)

    def fetch(self, cinema: Cinema) -> list[Show]:
        return self.fetch_detail(cinema).shows

    def fetch_detail(self, cinema: Cinema) -> CinemaScanResult:
        url = validate_cinema_url(cinema.url)
        try:
            page = self.browser.render(
                url,
                settle_seconds=8,
                ready_expression=MAOYAN_READY_SIGNATURE,
                stable_seconds=0.8,
            )
            payload = self.browser.evaluate(EXTRACT_MAOYAN_SHOWS)
        except (CdpError, OSError, TimeoutError) as error:
            self.browser.close()
            raise SourceError(f"页面加载失败：{error}") from error
        finally:
            self.browser.close_page()

        if not isinstance(payload, dict):
            raise SourceError("页面结构无法识别。")

        title = clean_display_text(str(payload.get("pageTitle", ""))) or page.title
        text = str(payload.get("pageText", "")).strip() or page.text[:5000]
        page_url = str(payload.get("pageUrl", "")).strip() or page.url
        status_code = getattr(page, "status_code", None)
        show_list_count = _int_metric(payload, "showListCount")
        date_item_count = _int_metric(payload, "dateItemCount")
        raw_row_count = _int_metric(payload, "rawRowCount")
        skipped_row_count = _int_metric(payload, "skippedRowCount")
        date_panel_mismatch = _int_metric(payload, "datePanelMismatchCount")

        title_lower = title.casefold()
        text_lower = text.casefold()
        page_url_lower = page_url.casefold()
        page_summary = f"{title}\n{text}"

        # 1. Blocked / rate-limited checks
        is_http_403 = status_code == 403
        is_text_403 = show_list_count == 0 and (
            "forbidden" in title_lower
            or bool(re.search(r"\b403\b", title_lower))
            or "403 forbidden" in text_lower
            or ("openresty" in text_lower and "403" in text_lower)
        )
        if is_http_403 or is_text_403:
            raise SourceError(
                "猫眼返回 403 Forbidden，访问被暂时限制。"
                "程序会自动退避重试；建议把检查间隔调整为 60 秒以上。",
                is_rate_limited=True,
            )

        if status_code == 429:
            raise SourceError(
                "猫眼返回 429（请求过于频繁），程序会自动退避重试。",
                is_rate_limited=True,
            )

        verify_url_markers = ("verify.meituan.com", "passport.meituan.com", "captcha")
        blocked_markers = ("访问过于频繁", "安全验证", "请输入验证码", "异常访问", "滑块验证")
        if any(marker in page_url_lower for marker in verify_url_markers) or (
            show_list_count == 0 and any(marker in page_summary for marker in blocked_markers)
        ):
            raise SourceError(
                "猫眼要求安全验证或限制了访问。"
                "请先点击“打开猫眼页面”检查，并适当调大轮询间隔。",
                is_rate_limited=True,
            )

        raw_shows = payload.get("shows")
        if not isinstance(raw_shows, list):
            raise SourceError("没有读取到排片数据。")

        # 2. Completeness & structure contract: never let empty shells or broken DOM pollute baseline
        empty_markers = ("暂无排片", "暂无场次", "暂无电影", "暂无影讯")
        has_empty_marker = any(marker in page_summary for marker in empty_markers)

        if show_list_count == 0 and not has_empty_marker:
            raise SourceError("猫眼页面中没有找到排片区域，可能是页面加载异常或猫眼页面结构已经变化。")

        if show_list_count > 0 and date_item_count == 0 and not raw_shows and not has_empty_marker:
            raise SourceError("排片区域尚未加载完整（未发现日期列表），本次不更新基线。")

        if date_panel_mismatch > 0 and not raw_shows:
            raise SourceError("猫眼排片日期与场次面板数量不匹配，页面结构可能已变更。")

        if raw_row_count > 0 and len(raw_shows) == 0:
            raise SourceError("检测到排片表格行但未能解析出有效场次，猫眼页面结构可能已变更。")

        if raw_row_count > 0 and skipped_row_count > raw_row_count / 2:
            raise SourceError("超过半数场次缺少开场时间字段，本次样本不完整，不更新基线。")

        # 3. Parse shows with a single consistent date snapshot
        scan_today = dt.date.today()
        actual_name = clean_display_text(str(payload.get("cinemaName", ""))) or cinema.name
        actual_address = clean_display_text(str(payload.get("cinemaAddress", "")))
        shows: list[Show] = []
        seen_keys: set[str] = set()
        unparsed_dates = 0
        valid_candidates = 0

        for item in raw_shows:
            if not isinstance(item, dict):
                continue
            movie_title = clean_display_text(str(item.get("movieTitle", "")))
            start_time = clean_display_text(str(item.get("startTime", "")))
            if not movie_title or not start_time:
                continue
            valid_candidates += 1
            parsed_date = _date_from_label(str(item.get("dateLabel", "")), today=scan_today)
            if not parsed_date:
                unparsed_dates += 1
                continue
            show = Show(
                cinema_id=cinema.id,
                cinema_name=actual_name,
                cinema_url=url,
                movie_id=str(item.get("movieId", "")).strip(),
                movie_title=movie_title,
                show_date=parsed_date,
                start_time=start_time,
                end_time=clean_display_text(str(item.get("endTime", ""))),
                language=clean_display_text(str(item.get("language", ""))),
                hall=clean_display_text(str(item.get("hall", ""))),
                booking_url=str(item.get("bookingUrl", url)).strip() or url,
            )
            if show.key not in seen_keys:
                seen_keys.add(show.key)
                shows.append(show)

        if valid_candidates > 0 and unparsed_dates > valid_candidates / 2:
            raise SourceError("大量场次日期无法识别，猫眼日期格式可能已变更，本次不更新基线。")

        raw_titles = payload.get("movieTitles")
        movie_titles: list[str] = []
        if isinstance(raw_titles, list):
            for entry in raw_titles:
                cleaned = clean_display_text(str(entry))
                if cleaned and cleaned not in movie_titles:
                    movie_titles.append(cleaned)
        for show in shows:
            if show.movie_title not in movie_titles:
                movie_titles.append(show.movie_title)

        return CinemaScanResult(
            cinema_name=actual_name,
            cinema_address=actual_address,
            shows=shows,
            movie_titles=movie_titles,
        )

    def probe_cinema(self, url_or_id: str) -> CinemaScanResult:
        canonical = validate_cinema_url(url_or_id)
        temp_cinema = Cinema.create("影院", canonical)
        return self.fetch_detail(temp_cinema)

    def close(self) -> None:
        self.browser.close()
