from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values, load_dotenv, set_key

APP_NAME: str = "Automation Repost Konten TikTok"

SOURCE_ACCOUNT: str = "SOURCE"
PERSONAL_ACCOUNT: str = "PERSONAL"
DESTINATION_ACCOUNT: str = PERSONAL_ACCOUNT

VALID_SHARE_MODES = {"UNSET", "REPOST", "REUPLOAD"}

INDONESIAN_MONTHS = {
    1: "Januari",
    2: "Februari",
    3: "Maret",
    4: "April",
    5: "Mei",
    6: "Juni",
    7: "Juli",
    8: "Agustus",
    9: "September",
    10: "Oktober",
    11: "November",
    12: "Desember",
}

BASE_DIR: Path = Path(__file__).resolve().parent
ENV_FILE: Path = BASE_DIR / ".env"

load_dotenv(dotenv_path=ENV_FILE, override=False)


class RoleReversalError(ValueError):
    pass


class ShareModeNotConfirmedError(RuntimeError):
    pass


def validate_account_roles(source_role: str, destination_role: str) -> None:
    src = (source_role or "").strip().upper()
    dst = (destination_role or "").strip().upper()
    if src != SOURCE_ACCOUNT or dst != PERSONAL_ACCOUNT:
        raise RoleReversalError(
            f"Invalid account roles: expected SOURCE='{SOURCE_ACCOUNT}' and "
            f"DESTINATION='{PERSONAL_ACCOUNT}', got SOURCE='{src}' and DESTINATION='{dst}'."
        )


def normalize_username(username: str) -> str:
    cleaned = (username or "").strip()
    profile_match = re.search(r"tiktok\.com/@([^/?#]+)", cleaned, re.IGNORECASE)
    if profile_match:
        cleaned = profile_match.group(1).strip()
    if cleaned.startswith("@"):
        cleaned = cleaned[1:].strip()
    return cleaned


TIKTOK_VIDEO_PATH_RE = re.compile(r"/@([^/?#]+)/video/(\d+)", re.IGNORECASE)


def normalize_tiktok_video_url(url: str, fallback_username: Optional[str] = None) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    match = TIKTOK_VIDEO_PATH_RE.search(raw)
    if match:
        handle = normalize_username(match.group(1)).lower()
        video_id = match.group(2).strip()
        return f"https://www.tiktok.com/@{handle}/video/{video_id}"

    parsed = urlparse(raw)
    clean_path = parsed.path.rstrip("/")
    if fallback_username and clean_path.isdigit():
        handle = normalize_username(fallback_username).lower()
        return f"https://www.tiktok.com/@{handle}/video/{clean_path}"
    if parsed.scheme and parsed.netloc:
        return f"https://www.tiktok.com{clean_path}"
    return raw


def extract_video_id_from_url(url: str) -> Optional[str]:
    match = TIKTOK_VIDEO_PATH_RE.search(url or "")
    if match:
        return match.group(2).strip()
    return None


def format_date_indonesian(dt_or_date: date | datetime) -> str:
    d = dt_or_date.date() if isinstance(dt_or_date, datetime) else dt_or_date
    month_name = INDONESIAN_MONTHS.get(d.month, str(d.month))
    return f"{d.day} {month_name} {d.year}"


class CredentialRedactingFilter(logging.Filter):
    SENSITIVE_PATTERNS = [
        re.compile(r"(password\s*[=:]\s*)([^\s,;\"']+)", re.IGNORECASE),
        re.compile(r"(passwd\s*[=:]\s*)([^\s,;\"']+)", re.IGNORECASE),
        re.compile(r"(secret\s*[=:]\s*)([^\s,;\"']+)", re.IGNORECASE),
        re.compile(r"(sessionid\s*[=:]\s*)([^\s,;\"']+)", re.IGNORECASE),
    ]

    def __init__(self, name: str = "") -> None:
        super().__init__(name)
        self._registered_secrets: set[str] = set()

    def register_secret(self, secret: str) -> None:
        if secret and len(secret) >= 3:
            self._registered_secrets.add(secret)

    def redact_text(self, text: str) -> str:
        if not text:
            return text
        redacted = text
        for secret in self._registered_secrets:
            if secret in redacted:
                redacted = redacted.replace(secret, "[REDACTED]")
        for pattern in self.SENSITIVE_PATTERNS:
            redacted = pattern.sub(r"\1[REDACTED]", redacted)
        return redacted

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self.redact_text(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: self.redact_text(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    self.redact_text(a) if isinstance(a, str) else a for a in record.args
                )
        return True


GLOBAL_LOG_FILTER = CredentialRedactingFilter()


def setup_logging(log_dir: Optional[Path] = None) -> logging.Logger:
    target_dir = Path(log_dir) if log_dir else (BASE_DIR / os.getenv("LOG_DIR", "logs"))
    target_dir.mkdir(parents=True, exist_ok=True)
    log_file = target_dir / "tiktok_bot.log"

    logger = logging.getLogger("tiktok_bot")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not logger.handlers:
        formatter = logging.Formatter(
            fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        file_handler.addFilter(GLOBAL_LOG_FILTER)
        logger.addHandler(file_handler)

    return logger


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _validate_hhmm(value: str, field_name: str) -> tuple[int, int]:
    if not re.match(r"^(?:[01]\d|2[0-3]):[0-5]\d$", value):
        raise ValueError(
            f"Invalid {field_name} '{value}'. Expected 24-hour HH:MM format (e.g., 08:00)."
        )
    parts = value.split(":")
    return int(parts[0]), int(parts[1])


@dataclass
class BotConfig:
    source_account_role: str = field(default=SOURCE_ACCOUNT, init=False)
    destination_account_role: str = field(default=PERSONAL_ACCOUNT, init=False)

    source_username: str = field(
        default_factory=lambda: normalize_username(
            os.getenv("SOURCE_ACCOUNT_USERNAME", "source_account")
        )
    )
    personal_username: str = field(
        default_factory=lambda: normalize_username(
            os.getenv("PERSONAL_ACCOUNT_USERNAME", "personal_account")
        )
    )

    share_mode: str = field(
        default_factory=lambda: os.getenv("SHARE_MODE", "REPOST").strip().upper()
    )

    source_profile_dir: Path = field(
        default_factory=lambda: BASE_DIR / os.getenv("SOURCE_PROFILE_DIR", "profiles/source")
    )
    personal_profile_dir: Path = field(
        default_factory=lambda: BASE_DIR / os.getenv("PERSONAL_PROFILE_DIR", "profiles/personal")
    )
    source_media_dir: Path = field(
        default_factory=lambda: BASE_DIR / os.getenv("SOURCE_MEDIA_DIR", "media/source")
    )
    log_dir: Path = field(
        default_factory=lambda: BASE_DIR / os.getenv("LOG_DIR", "logs")
    )

    database_url: str = field(
        default_factory=lambda: os.getenv(
            "DATABASE_URL", f"sqlite:///{(BASE_DIR / 'tiktok_bot.db').as_posix()}"
        )
    )

    daily_post_limit: int = field(
        default_factory=lambda: int(os.getenv("DAILY_POST_LIMIT", "1"))
    )
    publish_time: str = field(
        default_factory=lambda: os.getenv("PUBLISH_TIME", "09:00").strip()
    )
    timezone: str = field(
        default_factory=lambda: os.getenv("TIMEZONE", "Asia/Jakarta").strip()
    )
    random_schedule_enabled: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("RANDOM_SCHEDULE_ENABLED"), True)
    )
    random_window_start: str = field(
        default_factory=lambda: os.getenv("RANDOM_WINDOW_START", "08:00").strip()
    )
    random_window_end: str = field(
        default_factory=lambda: os.getenv("RANDOM_WINDOW_END", "20:00").strip()
    )
    scheduler_check_interval_seconds: int = field(
        default_factory=lambda: int(os.getenv("SCHEDULER_CHECK_INTERVAL_SECONDS", "60"))
    )

    headless_collect: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("HEADLESS_COLLECT"), False)
    )
    headless_publish: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("HEADLESS_PUBLISH"), False)
    )
    browser_timeout_ms: int = field(
        default_factory=lambda: int(os.getenv("BROWSER_TIMEOUT_MS", "45000"))
    )
    max_scan_videos: int = field(
        default_factory=lambda: int(os.getenv("MAX_SCAN_VIDEOS", "25"))
    )
    append_source_attribution: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("APPEND_SOURCE_ATTRIBUTION"), False)
    )
    custom_caption_suffix: str = field(
        default_factory=lambda: os.getenv("CUSTOM_CAPTION_SUFFIX", "").strip()
    )

    def __post_init__(self) -> None:
        self.source_username = normalize_username(self.source_username) or "source_account"
        self.personal_username = normalize_username(self.personal_username) or "personal_account"
        self.share_mode = (self.share_mode or "UNSET").strip().upper()
        self.source_profile_dir = Path(self.source_profile_dir)
        self.personal_profile_dir = Path(self.personal_profile_dir)
        self.source_media_dir = Path(self.source_media_dir)
        self.log_dir = Path(self.log_dir)
        self.validate()
        self.ensure_directories()

    @property
    def is_share_mode_confirmed(self) -> bool:
        return self.share_mode in {"REPOST", "REUPLOAD"}

    def validate(self) -> None:
        validate_account_roles(self.source_account_role, self.destination_account_role)

        if self.source_profile_dir.resolve() == self.personal_profile_dir.resolve():
            raise ValueError(
                "SOURCE and PERSONAL accounts must use separate persistent Chromium profile directories."
            )

        if self.daily_post_limit < 1:
            raise ValueError("DAILY_POST_LIMIT must be at least 1.")

        if self.share_mode not in VALID_SHARE_MODES:
            raise ValueError(
                f"Invalid SHARE_MODE '{self.share_mode}'. Must be one of: {', '.join(sorted(VALID_SHARE_MODES))}."
            )

        _validate_hhmm(self.publish_time, "PUBLISH_TIME")
        start_h, start_m = _validate_hhmm(self.random_window_start, "RANDOM_WINDOW_START")
        end_h, end_m = _validate_hhmm(self.random_window_end, "RANDOM_WINDOW_END")

        if (start_h * 60 + start_m) >= (end_h * 60 + end_m):
            raise ValueError(
                f"RANDOM_WINDOW_START ({self.random_window_start}) must be earlier than "
                f"RANDOM_WINDOW_END ({self.random_window_end})."
            )

        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid TIMEZONE '{self.timezone}': {exc}") from exc

    @property
    def publish_hour_minute(self) -> tuple[int, int]:
        return _validate_hhmm(self.publish_time, "PUBLISH_TIME")

    @property
    def random_window_bounds_minutes(self) -> tuple[int, int]:
        sh, sm = _validate_hhmm(self.random_window_start, "RANDOM_WINDOW_START")
        eh, em = _validate_hhmm(self.random_window_end, "RANDOM_WINDOW_END")
        return sh * 60 + sm, eh * 60 + em

    def ensure_directories(self) -> None:
        self.source_profile_dir.mkdir(parents=True, exist_ok=True)
        self.personal_profile_dir.mkdir(parents=True, exist_ok=True)
        self.source_media_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)

    def save_to_env(self, env_path: Optional[Path] = None) -> None:
        target = Path(env_path) if env_path else ENV_FILE
        if not target.exists():
            target.write_text(
                "# Automation Repost Konten TikTok Settings\n",
                encoding="utf-8",
            )
        updates = {
            "SOURCE_ACCOUNT_USERNAME": self.source_username,
            "PERSONAL_ACCOUNT_USERNAME": self.personal_username,
            "SHARE_MODE": self.share_mode,
            "DAILY_POST_LIMIT": str(self.daily_post_limit),
            "PUBLISH_TIME": self.publish_time,
            "TIMEZONE": self.timezone,
            "RANDOM_SCHEDULE_ENABLED": "true" if self.random_schedule_enabled else "false",
            "RANDOM_WINDOW_START": self.random_window_start,
            "RANDOM_WINDOW_END": self.random_window_end,
            "HEADLESS_COLLECT": "true" if self.headless_collect else "false",
            "HEADLESS_PUBLISH": "true" if self.headless_publish else "false",
            "MAX_SCAN_VIDEOS": str(self.max_scan_videos),
            "APPEND_SOURCE_ATTRIBUTION": "true" if self.append_source_attribution else "false",
            "CUSTOM_CAPTION_SUFFIX": self.custom_caption_suffix,
        }
        for key, val in updates.items():
            set_key(str(target), key, val)

        existing = dotenv_values(target)
        for forbidden_key in list(existing.keys()):
            if "PASSWORD" in forbidden_key.upper() or "SECRET" in forbidden_key.upper():
                raise ValueError(
                    f"Security policy violation: Plaintext credential key '{forbidden_key}' "
                    "is not allowed in .env."
                )
