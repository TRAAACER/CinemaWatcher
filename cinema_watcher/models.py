from __future__ import annotations

import datetime as dt
import functools
import hashlib
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

MAOYAN_ALLOWED_HOSTS = {"maoyan.com", "www.maoyan.com", "m.maoyan.com", "i.maoyan.com"}
VALID_RULE_MODES = {"contains", "exact", "regex"}
VALID_SCOPE_MODES = {"all", "selected"}
VALID_PROVIDERS = {
    "none",
    "bark",
    "pushplus",
    "serverchan",
    "wecom",
    "feishu",
    "dingtalk",
    "webhook",
}

MAX_REGEX_LENGTH = 200
# Detects nested quantifiers like (.+)+, (a+)*, ([a-z]+){2,}, (a|aa)+ that trigger ReDoS
_NESTED_QUANTIFIER_RE = re.compile(
    r"\((?:[^()\\]|\\.)*(?:[+*]|\{\d+,\d*\})(?:[^()\\]|\\.)*\)(?:[+*]|\{\d+,)"
)
_BACKREF_RE = re.compile(r"(?<!\\)\\[1-9]")


def normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "")
    return re.sub(r"\s+", "", normalized).casefold()


def clean_display_text(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "")).strip()


def validate_regex_pattern(pattern: str) -> re.Pattern[str]:
    cleaned = (pattern or "").strip()
    if not cleaned:
        raise ValueError("正则表达式不能为空。")
    if len(cleaned) > MAX_REGEX_LENGTH:
        raise ValueError(f"正则表达式过长（最多 {MAX_REGEX_LENGTH} 个字符）。")
    if _NESTED_QUANTIFIER_RE.search(cleaned):
        raise ValueError("检测到可能导致卡顿的嵌套量词（如 (.+)+），请简化正则表达式。")
    if _BACKREF_RE.search(cleaned):
        raise ValueError("为防止匹配卡顿，不支持正则反向引用（\\1 等）。")
    try:
        return _compile_regex_cached(cleaned)
    except re.error as error:
        raise ValueError(f"正则表达式语法错误：{error}") from error


@functools.lru_cache(maxsize=256)
def _compile_regex_cached(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, flags=re.IGNORECASE)


def extract_maoyan_cinema_id(value: str) -> str:
    """Extract numeric Maoyan cinema ID from a URL or bare numeric ID."""
    raw = (value or "").strip()
    if not raw:
        raise ValueError("请输入猫眼影院页面链接或数字影院 ID。")
    if re.fullmatch(r"\d{1,12}", raw):
        return raw
    candidate = raw
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", candidate):
        candidate = "https://" + candidate.lstrip("/")
    parsed = urlparse(candidate)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or host not in MAOYAN_ALLOWED_HOSTS:
        raise ValueError(
            "目前仅支持猫眼影院链接（如 https://www.maoyan.com/cinema/12345）或纯数字影院 ID（如 12345）。"
        )
    for pattern in (r"/cinema/(\d+)", r"/shows/(\d+)"):
        match = re.search(pattern, parsed.path)
        if match:
            return match.group(1)
    query_ids = parse_qs(parsed.query).get("cinemaId") or parse_qs(parsed.query).get("cinemaid")
    if query_ids and re.fullmatch(r"\d{1,12}", query_ids[0].strip()):
        return query_ids[0].strip()
    raise ValueError("URL 中未找到猫眼影院编号，例如 /cinema/12345 或 cinemaId=12345。")


def normalize_cinema_url(value: str) -> str:
    cinema_id = extract_maoyan_cinema_id(value)
    return f"https://www.maoyan.com/cinema/{cinema_id}?cinemaId={cinema_id}"


def validate_iso_date(value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        return ""
    try:
        parsed = dt.date.fromisoformat(cleaned)
    except ValueError as error:
        raise ValueError(f"日期“{cleaned}”格式无效，请使用 YYYY-MM-DD（例如 2026-12-01）。") from error
    return parsed.isoformat()


def _safe_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
    return default


def _safe_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


@dataclass
class Cinema:
    id: str
    name: str
    url: str
    enabled: bool = True
    note: str = ""

    @property
    def maoyan_id(self) -> str:
        try:
            return extract_maoyan_cinema_id(self.url)
        except ValueError:
            return ""

    @classmethod
    def create(cls, name: str, url: str, enabled: bool = True, note: str = "") -> "Cinema":
        canonical = normalize_cinema_url(url)
        return cls(
            id=uuid.uuid4().hex,
            name=clean_display_text(name),
            url=canonical,
            enabled=bool(enabled),
            note=clean_display_text(note),
        )

    @classmethod
    def from_dict(cls, item: dict[str, Any]) -> "Cinema":
        raw_url = str(item.get("url", "")).strip()
        try:
            url = normalize_cinema_url(raw_url)
        except ValueError:
            url = raw_url
        return cls(
            id=str(item.get("id") or uuid.uuid4().hex),
            name=clean_display_text(str(item.get("name", ""))),
            url=url,
            enabled=_safe_bool(item.get("enabled"), True),
            note=clean_display_text(str(item.get("note", ""))),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "url": self.url,
            "enabled": self.enabled,
            "note": self.note,
        }


@dataclass
class WatchRule:
    id: str
    pattern: str
    mode: str = "contains"
    enabled: bool = True
    scope_mode: str = "all"
    cinema_ids: list[str] = field(default_factory=list)
    hall_or_version: str = ""
    date_from: str = ""
    date_to: str = ""

    @classmethod
    def create(
        cls,
        pattern: str,
        mode: str = "contains",
        enabled: bool = True,
        cinema_ids: list[str] | None = None,
        hall_or_version: str = "",
        date_from: str = "",
        date_to: str = "",
        scope_mode: str | None = None,
    ) -> "WatchRule":
        valid_mode = mode if mode in VALID_RULE_MODES else "contains"
        deduped_cids = list(dict.fromkeys(cid for cid in (cinema_ids or []) if cid))
        if scope_mode in VALID_SCOPE_MODES:
            resolved_scope = scope_mode
        else:
            resolved_scope = "selected" if deduped_cids else "all"
        if resolved_scope == "all":
            deduped_cids = []
        return cls(
            id=uuid.uuid4().hex,
            pattern=pattern.strip(),
            mode=valid_mode,
            enabled=bool(enabled),
            scope_mode=resolved_scope,
            cinema_ids=deduped_cids,
            hall_or_version=clean_display_text(hall_or_version),
            date_from=validate_iso_date(date_from),
            date_to=validate_iso_date(date_to),
        )

    @classmethod
    def from_dict(cls, item: dict[str, Any]) -> "WatchRule":
        mode = str(item.get("mode", "contains"))
        if mode not in VALID_RULE_MODES:
            mode = "contains"
        raw_cids = item.get("cinema_ids", [])
        cinema_ids = (
            [str(cid) for cid in raw_cids if isinstance(cid, str) and cid.strip()]
            if isinstance(raw_cids, list)
            else []
        )
        raw_scope = str(item.get("scope_mode", "")).strip().lower()
        if raw_scope in VALID_SCOPE_MODES:
            scope_mode = raw_scope
        else:
            scope_mode = "selected" if cinema_ids else "all"
        if scope_mode == "all":
            cinema_ids = []
        try:
            date_from = validate_iso_date(str(item.get("date_from", "")))
        except ValueError:
            date_from = ""
        try:
            date_to = validate_iso_date(str(item.get("date_to", "")))
        except ValueError:
            date_to = ""
        return cls(
            id=str(item.get("id") or uuid.uuid4().hex),
            pattern=str(item.get("pattern", "")).strip(),
            mode=mode,
            enabled=_safe_bool(item.get("enabled"), True),
            scope_mode=scope_mode,
            cinema_ids=list(dict.fromkeys(cinema_ids)),
            hall_or_version=clean_display_text(str(item.get("hall_or_version", ""))),
            date_from=date_from,
            date_to=date_to,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "pattern": self.pattern,
            "mode": self.mode,
            "enabled": self.enabled,
            "scope_mode": self.scope_mode,
            "cinema_ids": list(self.cinema_ids),
            "hall_or_version": self.hall_or_version,
            "date_from": self.date_from,
            "date_to": self.date_to,
        }

    def applies_to_cinema(self, cinema_id: str) -> bool:
        if self.scope_mode == "all":
            return True
        return cinema_id in self.cinema_ids

    def matches(self, title: str) -> bool:
        if not self.enabled or not self.pattern.strip():
            return False
        if self.mode == "exact":
            return normalize_text(self.pattern) == normalize_text(title)
        if self.mode == "regex":
            try:
                compiled = validate_regex_pattern(self.pattern)
            except ValueError:
                return False
            return compiled.search(title) is not None
        return normalize_text(self.pattern) in normalize_text(title)

    def matches_show(self, show: "Show") -> bool:
        if not self.enabled or not self.applies_to_cinema(show.cinema_id):
            return False
        if not self.matches(show.movie_title):
            return False
        if self.hall_or_version.strip():
            terms = [
                normalize_text(term)
                for term in re.split(r"[,，|、;；]+", self.hall_or_version)
                if term.strip()
            ]
            if terms:
                haystack = normalize_text(f"{show.language} {show.hall}")
                if not any(term in haystack for term in terms):
                    return False
        if self.date_from or self.date_to:
            # Unparsed or invalid dates must NEVER bypass a configured date range
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", show.show_date):
                return False
            if self.date_from and show.show_date < self.date_from:
                return False
            if self.date_to and show.show_date > self.date_to:
                return False
        return True

    def filter_summary(self) -> str:
        parts: list[str] = []
        if self.hall_or_version:
            parts.append(self.hall_or_version)
        if self.date_from and self.date_to:
            parts.append(f"{self.date_from}~{self.date_to}")
        elif self.date_from:
            parts.append(f"{self.date_from}起")
        elif self.date_to:
            parts.append(f"截至{self.date_to}")
        return " · ".join(parts) if parts else "不限"

    def matching_fingerprint(self) -> tuple[Any, ...]:
        return (
            self.pattern,
            self.mode,
            self.scope_mode,
            tuple(sorted(self.cinema_ids)),
            self.hall_or_version,
            self.date_from,
            self.date_to,
        )


@dataclass(frozen=True)
class Show:
    cinema_id: str
    cinema_name: str
    cinema_url: str
    movie_id: str
    movie_title: str
    show_date: str
    start_time: str
    end_time: str
    language: str
    hall: str
    booking_url: str

    @property
    def key(self) -> str:
        """Canonical v2 show identity: stable across booking_url rotation and transient movie_id omission."""
        stable = "|".join(
            (
                self.cinema_id,
                normalize_text(self.movie_title),
                self.show_date,
                self.start_time,
                normalize_text(self.hall),
                normalize_text(self.language),
            )
        )
        return hashlib.sha256(stable.encode("utf-8")).hexdigest()

    @property
    def legacy_keys(self) -> tuple[str, ...]:
        """Historical key formats for seamless migration from older DBs."""
        movie_part = self.movie_id or normalize_text(self.movie_title)
        v01_with_url = "|".join(
            (
                self.cinema_id,
                movie_part,
                self.show_date,
                self.start_time,
                normalize_text(self.hall),
                normalize_text(self.language),
                self.booking_url,
            )
        )
        v10_with_movie_id = "|".join(
            (
                self.cinema_id,
                movie_part,
                self.show_date,
                self.start_time,
                normalize_text(self.hall),
                normalize_text(self.language),
            )
        )
        candidates = (
            hashlib.sha256(v01_with_url.encode("utf-8")).hexdigest(),
            hashlib.sha256(v10_with_movie_id.encode("utf-8")).hexdigest(),
        )
        return tuple(dict.fromkeys(k for k in candidates if k != self.key))

    @property
    def legacy_key(self) -> str:
        """Primary v0.1.0 show key that included booking_url."""
        stable = "|".join(
            (
                self.cinema_id,
                self.movie_id or normalize_text(self.movie_title),
                self.show_date,
                self.start_time,
                normalize_text(self.hall),
                normalize_text(self.language),
                self.booking_url,
            )
        )
        return hashlib.sha256(stable.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AlertRecord:
    id: int
    detected_at: str
    cinema_id: str
    cinema_name: str
    movie_title: str
    show_date: str
    start_time: str
    end_time: str
    language: str
    hall: str
    booking_url: str
    push_result: str


@dataclass(frozen=True)
class OutboxItem:
    id: int
    title: str
    body: str
    target_url: str
    alert_ids: tuple[int, ...]
    attempts: int
    max_attempts: int


@dataclass
class QuietHours:
    enabled: bool = True
    start_hour: int = 0
    end_hour: int = 8
    allow_manual_check: bool = True

    @classmethod
    def from_dict(cls, data: Any) -> "QuietHours":
        if not isinstance(data, dict):
            return cls()
        return cls(
            enabled=_safe_bool(data.get("enabled"), True),
            start_hour=_safe_int(data.get("start_hour"), 0, 0, 23),
            end_hour=_safe_int(data.get("end_hour"), 8, 0, 23),
            allow_manual_check=_safe_bool(data.get("allow_manual_check"), True),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "start_hour": self.start_hour,
            "end_hour": self.end_hour,
            "allow_manual_check": self.allow_manual_check,
        }


@dataclass
class NotificationSettings:
    provider: str = "none"
    token: str = ""
    webhook_url: str = ""
    desktop_toast: bool = True
    sound: bool = True
    notify_on_issue: bool = True
    # Internal recovery metadata (never serialized directly to config.json)
    secret_load_error: str = field(default="", repr=False, compare=False)
    preserved_token_cipher: str = field(default="", repr=False, compare=False)
    preserved_webhook_cipher: str = field(default="", repr=False, compare=False)

    @classmethod
    def from_dict(cls, data: Any) -> "NotificationSettings":
        if not isinstance(data, dict):
            return cls()
        provider = str(data.get("provider", "none")).strip().lower()
        if provider not in VALID_PROVIDERS:
            provider = "none"
        return cls(
            provider=provider,
            token=str(data.get("token", "")),
            webhook_url=str(data.get("webhook_url", "")),
            desktop_toast=_safe_bool(data.get("desktop_toast"), True),
            sound=_safe_bool(data.get("sound"), True),
            notify_on_issue=_safe_bool(data.get("notify_on_issue"), True),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "token": self.token,
            "webhook_url": self.webhook_url,
            "desktop_toast": self.desktop_toast,
            "sound": self.sound,
            "notify_on_issue": self.notify_on_issue,
        }


@dataclass
class AppConfig:
    poll_seconds: int = 60
    cinemas: list[Cinema] = field(default_factory=list)
    rules: list[WatchRule] = field(default_factory=list)
    notification: NotificationSettings = field(default_factory=NotificationSettings)
    quiet_hours: QuietHours = field(default_factory=QuietHours)

    @classmethod
    def default(cls) -> "AppConfig":
        return cls()

    def to_dict(self) -> dict[str, Any]:
        return {
            "poll_seconds": self.poll_seconds,
            "cinemas": [c.to_dict() for c in self.cinemas],
            "rules": [r.to_dict() for r in self.rules],
            "notification": self.notification.to_dict(),
            "quiet_hours": self.quiet_hours.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        raw_cinemas = data.get("cinemas", [])
        cinemas = [
            Cinema.from_dict(item)
            for item in raw_cinemas
            if isinstance(item, dict) and item.get("url")
        ]
        valid_cinema_ids = {cinema.id for cinema in cinemas}

        raw_rules = data.get("rules", [])
        rules: list[WatchRule] = []
        for item in raw_rules:
            if not isinstance(item, dict) or not str(item.get("pattern", "")).strip():
                continue
            rule = WatchRule.from_dict(item)
            if rule.scope_mode == "selected":
                # Preserve scope_mode='selected' even if all referenced cinemas were removed;
                # never silently expand to all cinemas.
                rule.cinema_ids = [cid for cid in rule.cinema_ids if cid in valid_cinema_ids]
            rules.append(rule)

        return cls(
            poll_seconds=_safe_int(data.get("poll_seconds"), 60, 15, 3600),
            cinemas=cinemas,
            rules=rules,
            notification=NotificationSettings.from_dict(data.get("notification")),
            quiet_hours=QuietHours.from_dict(data.get("quiet_hours")),
        )
