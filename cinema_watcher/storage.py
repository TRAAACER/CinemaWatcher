from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

from .models import AlertRecord, OutboxItem, Show, WatchRule

CURRENT_SCHEMA_VERSION = 2


class StateStore:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=15000")
        return connection

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        finally:
            connection.close()

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._write_tx() as db:
            existing_tables = {
                row[0]
                for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            had_legacy_seen = "seen_show" in existing_tables and "meta" not in existing_tables

            db.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS baseline (
                    cinema_id TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    needs_rebaseline INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (cinema_id, rule_id)
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_show (
                    cinema_id TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    show_key TEXT NOT NULL,
                    movie_id TEXT NOT NULL DEFAULT '',
                    movie_title TEXT NOT NULL,
                    show_date TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    hall TEXT NOT NULL DEFAULT '',
                    language TEXT NOT NULL DEFAULT '',
                    key_version INTEGER NOT NULL DEFAULT 2,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    PRIMARY KEY (cinema_id, rule_id, show_key)
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    detected_at TEXT NOT NULL,
                    cinema_id TEXT NOT NULL,
                    cinema_name TEXT NOT NULL,
                    movie_title TEXT NOT NULL,
                    show_date TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL,
                    language TEXT NOT NULL,
                    hall TEXT NOT NULL,
                    booking_url TEXT NOT NULL,
                    push_result TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS notification_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    target_url TEXT NOT NULL,
                    alert_ids TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 5,
                    next_retry_at TEXT NOT NULL,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

            # Schema upgrades for older databases
            baseline_cols = {row[1] for row in db.execute("PRAGMA table_info(baseline)").fetchall()}
            if "needs_rebaseline" not in baseline_cols:
                db.execute("ALTER TABLE baseline ADD COLUMN needs_rebaseline INTEGER NOT NULL DEFAULT 0")

            seen_cols = {row[1] for row in db.execute("PRAGMA table_info(seen_show)").fetchall()}
            if "movie_id" not in seen_cols:
                db.execute("ALTER TABLE seen_show ADD COLUMN movie_id TEXT NOT NULL DEFAULT ''")
            if "hall" not in seen_cols:
                db.execute("ALTER TABLE seen_show ADD COLUMN hall TEXT NOT NULL DEFAULT ''")
            if "language" not in seen_cols:
                db.execute("ALTER TABLE seen_show ADD COLUMN language TEXT NOT NULL DEFAULT ''")
            if "key_version" not in seen_cols:
                db.execute("ALTER TABLE seen_show ADD COLUMN key_version INTEGER NOT NULL DEFAULT 1")

            db.execute("CREATE INDEX IF NOT EXISTS idx_seen_show_last_seen ON seen_show(last_seen)")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_alert_history_detected_at ON alert_history(detected_at DESC, id DESC)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_status_retry ON notification_outbox(status, next_retry_at)"
            )

            version_row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            old_version = int(version_row[0]) if version_row else (1 if had_legacy_seen else CURRENT_SCHEMA_VERSION)
            if old_version < CURRENT_SCHEMA_VERSION:
                # Legacy v1 rows lack hall/language and hashed booking_url, so URL rotation cannot
                # be reconstructed reliably. Mark active v1 baselines for a one-time silent upgrade
                # on the next complete scan so existing shows are never falsely re-alerted.
                db.execute("UPDATE baseline SET needs_rebaseline = 1")
                db.execute("UPDATE seen_show SET key_version = 1 WHERE hall = '' AND language = ''")
            db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(CURRENT_SCHEMA_VERSION),),
            )

    def _upsert_seen_in_tx(
        self,
        db: sqlite3.Connection,
        cinema_id: str,
        rule_id: str,
        show: Show,
        now: str,
        baseline_exists: bool,
        needs_rebaseline: bool,
    ) -> bool:
        """Upsert show into seen_show inside an active BEGIN IMMEDIATE tx. Returns True if newly discovered."""
        canonical_key = show.key
        existing_canonical = db.execute(
            "SELECT first_seen FROM seen_show WHERE cinema_id=? AND rule_id=? AND show_key=?",
            (cinema_id, rule_id, canonical_key),
        ).fetchone()

        legacy_keys = show.legacy_keys
        matched_legacy_keys: list[str] = []
        earliest_first_seen = now
        if existing_canonical is not None:
            earliest_first_seen = str(existing_canonical[0])

        for lkey in legacy_keys:
            row = db.execute(
                "SELECT first_seen FROM seen_show WHERE cinema_id=? AND rule_id=? AND show_key=?",
                (cinema_id, rule_id, lkey),
            ).fetchone()
            if row is not None:
                matched_legacy_keys.append(lkey)
                if str(row[0]) < earliest_first_seen:
                    earliest_first_seen = str(row[0])

        if existing_canonical is not None:
            db.execute(
                """
                UPDATE seen_show
                SET movie_id=?, movie_title=?, show_date=?, start_time=?, hall=?, language=?,
                    key_version=?, first_seen=?, last_seen=?
                WHERE cinema_id=? AND rule_id=? AND show_key=?
                """,
                (
                    show.movie_id,
                    show.movie_title,
                    show.show_date,
                    show.start_time,
                    show.hall,
                    show.language,
                    CURRENT_SCHEMA_VERSION,
                    earliest_first_seen,
                    now,
                    cinema_id,
                    rule_id,
                    canonical_key,
                ),
            )
            for lkey in matched_legacy_keys:
                db.execute(
                    "DELETE FROM seen_show WHERE cinema_id=? AND rule_id=? AND show_key=?",
                    (cinema_id, rule_id, lkey),
                )
            return False

        if matched_legacy_keys:
            # Merge legacy row(s) safely into canonical row (never UPDATE primary key directly)
            db.execute(
                """
                INSERT OR REPLACE INTO seen_show
                (cinema_id, rule_id, show_key, movie_id, movie_title, show_date, start_time,
                 hall, language, key_version, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cinema_id,
                    rule_id,
                    canonical_key,
                    show.movie_id,
                    show.movie_title,
                    show.show_date,
                    show.start_time,
                    show.hall,
                    show.language,
                    CURRENT_SCHEMA_VERSION,
                    earliest_first_seen,
                    now,
                ),
            )
            for lkey in matched_legacy_keys:
                db.execute(
                    "DELETE FROM seen_show WHERE cinema_id=? AND rule_id=? AND show_key=?",
                    (cinema_id, rule_id, lkey),
                )
            return False

        cursor = db.execute(
            """
            INSERT OR IGNORE INTO seen_show
            (cinema_id, rule_id, show_key, movie_id, movie_title, show_date, start_time,
             hall, language, key_version, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cinema_id,
                rule_id,
                canonical_key,
                show.movie_id,
                show.movie_title,
                show.show_date,
                show.start_time,
                show.hall,
                show.language,
                CURRENT_SCHEMA_VERSION,
                now,
                now,
            ),
        )
        return baseline_exists and not needs_rebaseline and cursor.rowcount == 1

    def process(self, cinema_id: str, rule: WatchRule, shows: list[Show]) -> tuple[bool, list[Show]]:
        now = datetime.now().isoformat(timespec="seconds")
        with self._write_tx() as db:
            row = db.execute(
                "SELECT needs_rebaseline FROM baseline WHERE cinema_id=? AND rule_id=?",
                (cinema_id, rule.id),
            ).fetchone()
            baseline_exists = row is not None
            needs_rebaseline = bool(row[0]) if row is not None else False
            new_shows: list[Show] = []
            for show in shows:
                is_new = self._upsert_seen_in_tx(
                    db, cinema_id, rule.id, show, now, baseline_exists, needs_rebaseline
                )
                if is_new:
                    new_shows.append(show)
            if not baseline_exists:
                db.execute(
                    "INSERT OR IGNORE INTO baseline (cinema_id, rule_id, created_at, needs_rebaseline) VALUES (?, ?, ?, 0)",
                    (cinema_id, rule.id, now),
                )
            elif needs_rebaseline:
                db.execute(
                    "DELETE FROM seen_show WHERE cinema_id=? AND rule_id=? AND key_version < ?",
                    (cinema_id, rule.id, CURRENT_SCHEMA_VERSION),
                )
                db.execute(
                    "UPDATE baseline SET needs_rebaseline = 0 WHERE cinema_id=? AND rule_id=?",
                    (cinema_id, rule.id),
                )
            return (not baseline_exists or needs_rebaseline), new_shows

    def commit_cinema_scan(
        self,
        cinema_id: str,
        rule_matches: list[tuple[WatchRule, list[Show]]],
        should_enqueue_mobile: bool,
        initial_push_status: str,
    ) -> tuple[list[tuple[WatchRule, int]], dict[str, Show], list[tuple[str, str, list[Show], str, list[int]]]]:
        """
        Atomically commit baseline/seen_show, insert alert_history, and enqueue mobile outbox items
        in a single BEGIN IMMEDIATE transaction so discoveries are never lost across crashes or push failures.
        """
        now_iso = datetime.now().isoformat(timespec="seconds")
        now_display = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        baselined_rules: list[tuple[WatchRule, int]] = []
        new_unique: dict[str, Show] = {}

        with self._write_tx() as db:
            for rule, matched in rule_matches:
                row = db.execute(
                    "SELECT needs_rebaseline FROM baseline WHERE cinema_id=? AND rule_id=?",
                    (cinema_id, rule.id),
                ).fetchone()
                baseline_exists = row is not None
                needs_rebaseline = bool(row[0]) if row is not None else False
                for show in matched:
                    is_new = self._upsert_seen_in_tx(
                        db, cinema_id, rule.id, show, now_iso, baseline_exists, needs_rebaseline
                    )
                    if is_new:
                        new_unique[show.key] = show
                if not baseline_exists:
                    db.execute(
                        "INSERT OR IGNORE INTO baseline (cinema_id, rule_id, created_at, needs_rebaseline) VALUES (?, ?, ?, 0)",
                        (cinema_id, rule.id, now_iso),
                    )
                    baselined_rules.append((rule, len(matched)))
                elif needs_rebaseline:
                    db.execute(
                        "DELETE FROM seen_show WHERE cinema_id=? AND rule_id=? AND key_version < ?",
                        (cinema_id, rule.id, CURRENT_SCHEMA_VERSION),
                    )
                    db.execute(
                        "UPDATE baseline SET needs_rebaseline = 0 WHERE cinema_id=? AND rule_id=?",
                        (cinema_id, rule.id),
                    )
                    baselined_rules.append((rule, len(matched)))

            grouped_payloads: list[tuple[str, str, list[Show], str, list[int]]] = []
            if new_unique:
                ordered = sorted(
                    new_unique.values(),
                    key=lambda item: (item.movie_title, item.show_date, item.start_time),
                )
                groups: dict[tuple[str, str], list[Show]] = {}
                for show in ordered:
                    groups.setdefault((show.cinema_name, show.movie_title), []).append(show)

                for (cinema_name, movie_title), items in groups.items():
                    lines = [f"影院：{cinema_name}", f"影片：{movie_title}", ""]
                    for show in items[:15]:
                        detail = " · ".join(value for value in (show.language, show.hall) if value)
                        lines.append(f"{show.show_date} {show.start_time}  {detail}".rstrip())
                    if len(items) > 15:
                        lines.append(f"另有 {len(items) - 15} 个新增场次")
                    body = "\n".join(lines)
                    title = f"发现新排片：{movie_title}（{len(items)}场）"
                    target = items[0].booking_url or items[0].cinema_url

                    alert_ids: list[int] = []
                    for show in items:
                        cursor = db.execute(
                            """
                            INSERT INTO alert_history
                            (detected_at, cinema_id, cinema_name, movie_title, show_date, start_time,
                             end_time, language, hall, booking_url, push_result)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                now_display,
                                show.cinema_id,
                                show.cinema_name,
                                show.movie_title,
                                show.show_date,
                                show.start_time,
                                show.end_time,
                                show.language,
                                show.hall,
                                show.booking_url,
                                initial_push_status,
                            ),
                        )
                        if cursor.lastrowid is not None:
                            alert_ids.append(int(cursor.lastrowid))

                    if should_enqueue_mobile:
                        db.execute(
                            """
                            INSERT INTO notification_outbox
                            (title, body, target_url, alert_ids, status, attempts, max_attempts,
                             next_retry_at, last_error, created_at, updated_at)
                            VALUES (?, ?, ?, ?, 'pending', 0, 5, ?, '', ?, ?)
                            """,
                            (
                                title,
                                body,
                                target,
                                json.dumps(alert_ids),
                                now_iso,
                                now_iso,
                                now_iso,
                            ),
                        )
                    grouped_payloads.append((title, body, items, target, alert_ids))

            return baselined_rules, new_unique, grouped_payloads

    def list_due_outbox(self, limit: int = 20) -> list[OutboxItem]:
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._read_conn() as db:
            rows = db.execute(
                """
                SELECT id, title, body, target_url, alert_ids, attempts, max_attempts
                FROM notification_outbox
                WHERE status = 'pending' AND next_retry_at <= ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (now_iso, max(1, int(limit))),
            ).fetchall()
        items: list[OutboxItem] = []
        for row in rows:
            try:
                parsed_ids = tuple(int(x) for x in json.loads(row[4]))
            except (ValueError, TypeError):
                parsed_ids = ()
            items.append(
                OutboxItem(
                    id=int(row[0]),
                    title=str(row[1]),
                    body=str(row[2]),
                    target_url=str(row[3]),
                    alert_ids=parsed_ids,
                    attempts=int(row[5]),
                    max_attempts=int(row[6]),
                )
            )
        return items

    def mark_outbox_sent(self, item: OutboxItem, push_result: str) -> None:
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._write_tx() as db:
            db.execute(
                """
                UPDATE notification_outbox
                SET status='sent', attempts=attempts+1, last_error='', updated_at=?
                WHERE id=?
                """,
                (now_iso, item.id),
            )
            if item.alert_ids:
                placeholders = ",".join("?" for _ in item.alert_ids)
                db.execute(
                    f"UPDATE alert_history SET push_result=? WHERE id IN ({placeholders})",
                    [push_result, *item.alert_ids],
                )

    def mark_outbox_failed_attempt(self, item: OutboxItem, error_message: str) -> tuple[bool, int]:
        """Record a failed delivery attempt. Returns (exhausted, retry_delay_seconds)."""
        next_attempts = item.attempts + 1
        exhausted = next_attempts >= item.max_attempts
        delays = (30, 120, 300, 600, 900)
        delay_seconds = delays[min(next_attempts - 1, len(delays) - 1)]
        now = datetime.now()
        now_iso = now.isoformat(timespec="seconds")
        retry_at = (now + timedelta(seconds=delay_seconds)).isoformat(timespec="seconds")
        status = "failed" if exhausted else "pending"
        summary = (
            f"推送失败（已重试 {next_attempts} 次）：{error_message}"
            if exhausted
            else f"推送重试中（{next_attempts}/{item.max_attempts}）：{error_message}"
        )
        with self._write_tx() as db:
            db.execute(
                """
                UPDATE notification_outbox
                SET status=?, attempts=?, next_retry_at=?, last_error=?, updated_at=?
                WHERE id=?
                """,
                (status, next_attempts, retry_at, error_message[:500], now_iso, item.id),
            )
            if item.alert_ids:
                placeholders = ",".join("?" for _ in item.alert_ids)
                db.execute(
                    f"UPDATE alert_history SET push_result=? WHERE id IN ({placeholders})",
                    [summary, *item.alert_ids],
                )
        return exhausted, delay_seconds

    def record_alerts(self, shows: list[Show], push_result: str) -> None:
        if not shows:
            return
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._write_tx() as db:
            db.executemany(
                """
                INSERT INTO alert_history
                (detected_at, cinema_id, cinema_name, movie_title, show_date, start_time, end_time, language, hall, booking_url, push_result)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        now,
                        show.cinema_id,
                        show.cinema_name,
                        show.movie_title,
                        show.show_date,
                        show.start_time,
                        show.end_time,
                        show.language,
                        show.hall,
                        show.booking_url,
                        push_result,
                    )
                    for show in shows
                ],
            )

    def list_alerts(self, limit: int = 300) -> list[AlertRecord]:
        with self._read_conn() as db:
            rows = db.execute(
                """
                SELECT id, detected_at, cinema_id, cinema_name, movie_title, show_date,
                       start_time, end_time, language, hall, booking_url, push_result
                FROM alert_history
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [AlertRecord(*row) for row in rows]

    def clear_alerts(self) -> None:
        with self._write_tx() as db:
            db.execute("DELETE FROM alert_history")

    def reset_baseline(self, cinema_id: str | None = None, rule_id: str | None = None) -> None:
        conditions: list[str] = []
        values: list[str] = []
        if cinema_id:
            conditions.append("cinema_id=?")
            values.append(cinema_id)
        if rule_id:
            conditions.append("rule_id=?")
            values.append(rule_id)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        with self._write_tx() as db:
            db.execute("DELETE FROM baseline" + where, values)
            db.execute("DELETE FROM seen_show" + where, values)

    def cleanup(self, days: int = 120, alert_days: int = 365, outbox_days: int = 30) -> None:
        cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        alert_cutoff = (datetime.now() - timedelta(days=alert_days)).strftime("%Y-%m-%d %H:%M:%S")
        outbox_cutoff = (datetime.now() - timedelta(days=outbox_days)).isoformat(timespec="seconds")
        with self._write_tx() as db:
            db.execute("DELETE FROM seen_show WHERE last_seen < ?", (cutoff,))
            db.execute("DELETE FROM alert_history WHERE detected_at < ?", (alert_cutoff,))
            db.execute(
                "DELETE FROM notification_outbox WHERE status IN ('sent', 'failed') AND updated_at < ?",
                (outbox_cutoff,),
            )
