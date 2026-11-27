from __future__ import annotations

import copy
import datetime as dt
import logging
import queue
import random
import threading
import time
from pathlib import Path
from typing import Any

from .models import AppConfig, Cinema, QuietHours, Show
from .notifier import NotificationError, is_mobile_push_enabled, send_notification
from .source import CinemaScanResult, MaoyanSource, SourceError
from .storage import StateStore

logger = logging.getLogger("cinema_watcher.monitor")

QUIET_START_HOUR = 0
QUIET_END_HOUR = 8
CLEANUP_INTERVAL_SECONDS = 6 * 3600


def quiet_seconds_remaining(
    now: dt.datetime | None = None,
    quiet_hours: QuietHours | None = None,
) -> float:
    """Return seconds remaining in quiet hours, or 0.0 when outside quiet hours."""
    qh = quiet_hours or QuietHours(enabled=True, start_hour=QUIET_START_HOUR, end_hour=QUIET_END_HOUR)
    if not qh.enabled or qh.start_hour == qh.end_hour:
        return 0.0
    current = now or dt.datetime.now()
    hour = current.hour
    start_h = qh.start_hour
    end_h = qh.end_hour

    if start_h < end_h:
        if start_h <= hour < end_h:
            end_dt = current.replace(hour=end_h, minute=0, second=0, microsecond=0)
            return max(0.0, (end_dt - current).total_seconds())
        return 0.0

    if hour >= start_h:
        end_dt = (current + dt.timedelta(days=1)).replace(hour=end_h, minute=0, second=0, microsecond=0)
        return max(0.0, (end_dt - current).total_seconds())
    if hour < end_h:
        end_dt = current.replace(hour=end_h, minute=0, second=0, microsecond=0)
        return max(0.0, (end_dt - current).total_seconds())
    return 0.0


class MonitorEngine:
    def __init__(self, config: AppConfig, data_dir: Path, events: queue.Queue[tuple[str, Any]]):
        self._state_lock = threading.Lock()
        self._config = copy.deepcopy(config)
        self._config_revision = 1
        self._run_id = 0
        self.data_dir = data_dir
        self.events = events
        self.store = StateStore(data_dir / "state.sqlite3")
        self.source = MaoyanSource(data_dir / "edge-profile")
        self.stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._manual_trigger = threading.Event()
        self._config_changed = threading.Event()
        self.thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._active_issues: dict[str, str] = {}
        self._rate_limit_strikes: dict[str, int] = {}
        self._backoff_until: dict[str, float] = {}
        self._quiet_logged = False
        self._last_cleanup_mono = 0.0

    @property
    def config(self) -> AppConfig:
        with self._state_lock:
            return self._config

    @property
    def config_revision(self) -> int:
        with self._state_lock:
            return self._config_revision

    @property
    def current_run_id(self) -> int:
        with self._state_lock:
            return self._run_id

    def snapshot_config(self) -> tuple[AppConfig, int]:
        with self._state_lock:
            return copy.deepcopy(self._config), self._config_revision

    def update_config(self, config: AppConfig) -> int:
        with self._state_lock:
            self._config = copy.deepcopy(config)
            self._config_revision += 1
            revision = self._config_revision
            # Prune active issue / backoff trackers for deleted cinemas
            valid_ids = {c.id for c in self._config.cinemas}
            for tracker in (self._active_issues, self._rate_limit_strikes, self._backoff_until):
                for cid in list(tracker):
                    if cid not in valid_ids:
                        tracker.pop(cid, None)
        self._config_changed.set()
        self._wake_event.set()
        return revision

    @property
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def start(self) -> int:
        with self._lifecycle_lock:
            if self.running:
                return self.current_run_id
            with self._state_lock:
                self._run_id += 1
                run_id = self._run_id
            self.stop_event.clear()
            self._wake_event.clear()
            self._manual_trigger.clear()
            self._config_changed.clear()
            self._quiet_logged = False
            self.thread = threading.Thread(
                target=self._run_loop, args=(run_id,), name=f"cinema-monitor-{run_id}", daemon=True
            )
            self.thread.start()
            return run_id

    def check_once(self) -> int:
        with self._lifecycle_lock:
            if self.running:
                if self.stop_event.is_set():
                    return self.current_run_id
                self._manual_trigger.set()
                self._wake_event.set()
                self.events.put(("log", "已触发立即检查，正在唤醒监测线程…"))
                return self.current_run_id
            with self._state_lock:
                self._run_id += 1
                run_id = self._run_id
            self.stop_event.clear()
            self._wake_event.clear()
            self._manual_trigger.clear()
            self._config_changed.clear()
            self.thread = threading.Thread(
                target=self._run_once, args=(run_id,), name=f"cinema-check-{run_id}", daemon=True
            )
            self.thread.start()
            return run_id

    def stop(self) -> None:
        self.stop_event.set()
        self._wake_event.set()
        self.events.put(("status", {"text": "正在停止…", "run_id": self.current_run_id}))

    def reset_baseline(self, cinema_id: str | None = None, rule_id: str | None = None) -> int:
        with self._state_lock:
            self._config_revision += 1
            revision = self._config_revision
            self.store.reset_baseline(cinema_id=cinema_id, rule_id=rule_id)
            if cinema_id:
                self._backoff_until.pop(cinema_id, None)
                self._rate_limit_strikes.pop(cinema_id, None)
            else:
                self._backoff_until.clear()
                self._rate_limit_strikes.clear()
        return revision

    def close(self) -> None:
        self.stop_event.set()
        self._wake_event.set()
        worker = self.thread
        if worker and worker.is_alive():
            worker.join(timeout=8)
        self.source.close()

    def _run_once(self, run_id: int | None = None) -> None:
        effective_run_id = run_id if run_id is not None else self.current_run_id
        try:
            cfg, _ = self.snapshot_config()
            self._flush_outbox(cfg)
            if not cfg.quiet_hours.allow_manual_check and quiet_seconds_remaining(quiet_hours=cfg.quiet_hours) > 0:
                self._report_quiet_period(cfg.quiet_hours, single_check=True, run_id=effective_run_id)
            else:
                self.scan_all(manual=True, run_id=effective_run_id)
        except Exception as error:
            logger.exception("One-shot monitor execution failed")
            self.events.put(("error", f"检查线程异常（{type(error).__name__}）：{error}"))
        finally:
            try:
                self.source.close()
            except Exception:
                logger.exception("Failed to close browser source after one-shot check")
            self.events.put(("stopped", {"run_id": effective_run_id}))

    def _wait_between_cycles(self, last_scan_started: float, jitter: float, run_id: int) -> bool:
        """
        Wait until next scheduled scan, dynamically recomputing remaining time if config changes.
        Returns True if stop_event was set.
        """
        while not self.stop_event.is_set():
            cfg, _ = self.snapshot_config()
            if self._manual_trigger.is_set():
                return False
            # Also wake if quiet hours ended or started after config edit
            quiet_wait = quiet_seconds_remaining(quiet_hours=cfg.quiet_hours)
            if quiet_wait > 0:
                return False
            target_interval = max(1.0, float(cfg.poll_seconds) + jitter)
            remaining = target_interval - (time.monotonic() - last_scan_started)
            if remaining <= 0:
                return False
            next_at = (dt.datetime.now() + dt.timedelta(seconds=remaining)).strftime("%H:%M:%S")
            self.events.put(("next_check", {"time": next_at, "run_id": run_id}))
            # Wake at least every 15s to flush due outbox retries and handle sleep/resume cleanly
            self._wake_event.wait(min(remaining, 15.0))
            if self.stop_event.is_set():
                return True
            if self._wake_event.is_set():
                self._wake_event.clear()
                if self._manual_trigger.is_set():
                    return False
                if self._config_changed.is_set():
                    self._config_changed.clear()
                    # Re-evaluate loop immediately with new poll_seconds / quiet_hours
                    continue
            # Flush any due outbox retries during idle waits
            self._flush_outbox(cfg)
        return True

    def _wait_quiet_chunk(self, max_seconds: float) -> bool:
        self._wake_event.wait(min(max(0.5, max_seconds), 30.0))
        if self.stop_event.is_set():
            return True
        if self._wake_event.is_set():
            self._wake_event.clear()
            self._config_changed.clear()
        return False

    def _run_loop(self, run_id: int) -> None:
        cfg, _ = self.snapshot_config()
        self.events.put(("status", {"text": "监测中", "run_id": run_id}))
        self.events.put(("log", f"实时监测已启动，检查间隔约 {cfg.poll_seconds} 秒。"))
        try:
            while not self.stop_event.is_set():
                cfg, _ = self.snapshot_config()
                self._flush_outbox(cfg)
                manual = self._manual_trigger.is_set()
                if manual:
                    self._manual_trigger.clear()

                quiet_wait = quiet_seconds_remaining(quiet_hours=cfg.quiet_hours)
                if quiet_wait > 0 and not (manual and cfg.quiet_hours.allow_manual_check):
                    if not self._quiet_logged:
                        self._report_quiet_period(cfg.quiet_hours, single_check=False, run_id=run_id)
                        self._quiet_logged = True
                    if self._wait_quiet_chunk(quiet_wait):
                        break
                    continue

                self._quiet_logged = False
                started = time.monotonic()
                self.scan_all(manual=manual, run_id=run_id)
                if self.stop_event.is_set():
                    break

                cfg, _ = self.snapshot_config()
                jitter = random.uniform(0.0, min(6.0, cfg.poll_seconds * 0.12))
                if self._wait_between_cycles(started, jitter, run_id):
                    break
        except Exception as error:
            logger.exception("Continuous monitor loop crashed unexpectedly")
            self.events.put(("error", f"监测线程意外终止（{type(error).__name__}）：{error}"))
        finally:
            try:
                self.source.close()
            except Exception:
                logger.exception("Failed to close browser source on loop exit")
            self.events.put(("stopped", {"run_id": run_id}))

    def _report_quiet_period(self, quiet_hours: QuietHours, single_check: bool, run_id: int) -> None:
        start_label = f"{quiet_hours.start_hour:02d}:00"
        end_label = f"{quiet_hours.end_hour:02d}:00"
        self.events.put(("status", {"text": f"静默时段（{end_label} 自动恢复）", "run_id": run_id}))
        self.events.put(("log", f"当前处于 {start_label}–{end_label} 静默时段，暂不自动访问猫眼。"))
        if single_check:
            self.events.put(
                (
                    "checked",
                    {
                        "total": 0,
                        "time": time.strftime("%H:%M:%S"),
                        "skipped": True,
                        "resume": end_label,
                        "run_id": run_id,
                    },
                )
            )

    def _fetch_cinema_result(self, cinema: Cinema) -> CinemaScanResult:
        if hasattr(self.source, "fetch_detail"):
            result = self.source.fetch_detail(cinema)
            if isinstance(result, CinemaScanResult):
                return result
        shows = self.source.fetch(cinema)
        titles = list(dict.fromkeys(show.movie_title for show in shows))
        return CinemaScanResult(
            cinema_name=cinema.name,
            cinema_address="",
            shows=shows,
            movie_titles=titles,
        )

    def _maybe_cleanup(self) -> None:
        now_mono = time.monotonic()
        if self._last_cleanup_mono > 0 and (now_mono - self._last_cleanup_mono) < CLEANUP_INTERVAL_SECONDS:
            return
        try:
            self.store.cleanup()
            self._last_cleanup_mono = now_mono
        except Exception as error:
            logger.exception("Periodic SQLite cleanup failed")
            self.events.put(("log", f"数据库例行清理跳过（稍后重试）：{error}"))

    def _flush_outbox(self, cfg: AppConfig) -> None:
        if not is_mobile_push_enabled(cfg.notification):
            return
        try:
            due_items = self.store.list_due_outbox(limit=20)
        except Exception as error:
            logger.exception("Failed reading notification outbox")
            self.events.put(("error", f"读取待推送队列失败：{error}"))
            return

        for item in due_items:
            if self.stop_event.is_set():
                break
            try:
                result = send_notification(cfg.notification, item.title, item.body, item.target_url)
                self.store.mark_outbox_sent(item, result)
                self.events.put(("log", f"推送送达：{item.title}；{result}"))
                self.events.put(("history_updated", None))
            except Exception as error:
                exhausted, delay = self.store.mark_outbox_failed_attempt(item, str(error))
                self.events.put(("history_updated", None))
                if exhausted:
                    self.events.put(("error", f"{item.title} 手机推送已达到最大重试次数：{error}"))
                else:
                    self.events.put(("error", f"{item.title} 推送暂时失败（将在约 {delay} 秒后自动重试）：{error}"))

    def scan_all(self, manual: bool = False, run_id: int | None = None) -> None:
        effective_run_id = run_id if run_id is not None else self.current_run_id
        if not self._scan_lock.acquire(blocking=False):
            return
        try:
            cfg, rev = self.snapshot_config()
            cinemas = [cinema for cinema in cfg.cinemas if cinema.enabled]
            rules = [rule for rule in cfg.rules if rule.enabled]
            if not cinemas:
                self.events.put(("error", "请先添加并启用至少一家电影院。"))
                return
            if not rules:
                self.events.put(("error", "请先添加并启用至少一条影片监控规则。"))
                return

            if manual:
                self._backoff_until.clear()

            total_shows = 0
            for cinema in cinemas:
                if self.stop_event.is_set():
                    break

                # Re-snapshot before each cinema so config changes and quiet hours apply immediately
                cfg, rev = self.snapshot_config()
                if not manual and quiet_seconds_remaining(quiet_hours=cfg.quiet_hours) > 0:
                    self.events.put(("log", "已进入静默时段，停止本轮剩余影院抓取。"))
                    break

                live_cinema = next((c for c in cfg.cinemas if c.id == cinema.id and c.enabled), None)
                if live_cinema is None:
                    continue
                applicable_rules = [
                    rule for rule in cfg.rules if rule.enabled and rule.applies_to_cinema(live_cinema.id)
                ]
                if not applicable_rules:
                    continue

                now_mono = time.monotonic()
                backoff_deadline = self._backoff_until.get(live_cinema.id, 0.0)
                if not manual and backoff_deadline > now_mono:
                    wait_left = int(backoff_deadline - now_mono)
                    self.events.put(("log", f"{live_cinema.name}：处于限流退避期，约 {wait_left} 秒后重试。"))
                    continue

                self.events.put(("status", {"text": f"正在检查：{live_cinema.name}", "run_id": effective_run_id}))
                try:
                    result = self._fetch_cinema_result(live_cinema)
                    shows = result.shows
                    total_shows += len(shows)

                    # Atomic revision check + DB commit under _state_lock so stale scans NEVER overwrite
                    # modified/deleted rules or reset baselines
                    with self._state_lock:
                        if self.stop_event.is_set() or self._config_revision != rev:
                            self.events.put(
                                ("log", f"{live_cinema.name}：配置已更新或监测已停止，已跳过本次过期抓取结果。")
                            )
                            continue
                        rule_matches = [
                            (rule, [show for show in shows if rule.matches_show(show)])
                            for rule in applicable_rules
                        ]
                        matched_keys = {show.key for _, matched in rule_matches for show in matched}
                        mobile_enabled = is_mobile_push_enabled(cfg.notification)
                        initial_status = "待推送…" if mobile_enabled else "仅电脑端提醒"
                        baselined_rules, new_unique, grouped_payloads = self.store.commit_cinema_scan(
                            cinema_id=live_cinema.id,
                            rule_matches=rule_matches,
                            should_enqueue_mobile=mobile_enabled,
                            initial_push_status=initial_status,
                        )

                    self._rate_limit_strikes.pop(live_cinema.id, None)
                    self._backoff_until.pop(live_cinema.id, None)
                    self.events.put(
                        (
                            "log",
                            f"{live_cinema.name}：读取到 {len(shows)} 个未来场次（共 {len(result.movie_titles)} 部影片）。",
                        )
                    )
                    for rule, matched_cnt in baselined_rules:
                        self.events.put(
                            (
                                "log",
                                f"已为 {live_cinema.name} × “{rule.pattern}” 建立/更新基线（{matched_cnt} 个现有场次，不通知）。",
                            )
                        )

                    self.events.put(
                        (
                            "scan",
                            {
                                "run_id": effective_run_id,
                                "revision": rev,
                                "cinema_id": live_cinema.id,
                                "cinema_name": live_cinema.name,
                                "official_name": result.cinema_name or live_cinema.name,
                                "cinema_address": result.cinema_address,
                                "cinema_url": live_cinema.url,
                                "matched": len(matched_keys),
                                "matched_keys": matched_keys,
                                "new_keys": set(new_unique.keys()),
                                "movie_titles": result.movie_titles,
                                "shows": shows,
                                "checked_at": time.strftime("%H:%M:%S"),
                            },
                        )
                    )

                    # Emit local alerts immediately before network push so local UI/sound NEVER depends on remote HTTP
                    for title, body, items, target, _ in grouped_payloads:
                        self.events.put(
                            (
                                "new",
                                {
                                    "run_id": effective_run_id,
                                    "title": title,
                                    "body": body,
                                    "shows": items,
                                    "target_url": target,
                                    "push_result": "正在发送手机/群推送…" if mobile_enabled else "仅电脑端提醒",
                                    "desktop_toast": cfg.notification.desktop_toast,
                                    "sound": cfg.notification.sound,
                                },
                            )
                        )

                    if grouped_payloads:
                        self._flush_outbox(cfg)

                    self._notify_recovery(cfg, live_cinema, len(shows))
                except SourceError as error:
                    if error.is_rate_limited:
                        strikes = self._rate_limit_strikes.get(live_cinema.id, 0) + 1
                        self._rate_limit_strikes[live_cinema.id] = strikes
                        backoff = min(900.0, float(cfg.poll_seconds) * (2 ** min(strikes, 4)))
                        self._backoff_until[live_cinema.id] = time.monotonic() + backoff
                        self.events.put(
                            ("log", f"{live_cinema.name}：触发风控退避（第 {strikes} 次），约 {int(backoff)} 秒后再试。")
                        )
                    self._notify_issue(cfg, live_cinema, str(error))
                    continue
                except Exception as error:
                    logger.exception("Unexpected error scanning cinema %s", live_cinema.name)
                    detail = f"程序异常（{type(error).__name__}）：{error}"
                    self._notify_issue(cfg, live_cinema, detail)
                    continue

            # Flush any older pending outbox items even if no new shows were found in this cycle
            latest_cfg, _ = self.snapshot_config()
            self._flush_outbox(latest_cfg)
            self._maybe_cleanup()
            self.events.put(
                ("checked", {"total": total_shows, "time": time.strftime("%H:%M:%S"), "run_id": effective_run_id})
            )
            if not self.stop_event.is_set() and self.running:
                self.events.put(("status", {"text": "监测中", "run_id": effective_run_id}))
        finally:
            self._scan_lock.release()

    def _notify_issue(self, cfg: AppConfig, cinema: Cinema, detail: str) -> None:
        self.events.put(("error", f"{cinema.name}：{detail}"))
        previous = self._active_issues.get(cinema.id)
        self._active_issues[cinema.id] = detail
        if previous is not None:
            self.events.put(("log", f"{cinema.name}：异常仍在持续，本次不重复推送通知。"))
            return
        if not cfg.notification.notify_on_issue or not is_mobile_push_enabled(cfg.notification):
            return
        title = f"排片监测异常：{cinema.name}"
        body = "\n".join(
            (
                f"影院：{cinema.name}",
                f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
                f"情况：{detail}",
                "",
                "程序会继续自动重试；相同异常持续期间不会重复推送，恢复后会另行通知。",
            )
        )
        self._send_status_notification(cfg, title, body, cinema.url)

    def _notify_recovery(self, cfg: AppConfig, cinema: Cinema, show_count: int) -> None:
        previous = self._active_issues.pop(cinema.id, None)
        if previous is None:
            return
        self.events.put(("log", f"{cinema.name}：已从异常恢复，读取到 {show_count} 个未来场次。"))
        if not cfg.notification.notify_on_issue or not is_mobile_push_enabled(cfg.notification):
            return
        title = f"排片监测已恢复：{cinema.name}"
        body = "\n".join(
            (
                f"影院：{cinema.name}",
                f"恢复时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
                f"已重新读取到 {show_count} 个未来场次，实时监测继续运行。",
                f"此前异常：{previous}",
            )
        )
        self._send_status_notification(cfg, title, body, cinema.url)

    def _send_status_notification(self, cfg: AppConfig, title: str, body: str, target_url: str) -> None:
        try:
            result = send_notification(cfg.notification, title, body, target_url)
        except (NotificationError, Exception) as error:
            self.events.put(("error", f"{title}，但推送失败：{error}"))
            return
        self.events.put(("log", f"{title}；{result}"))
