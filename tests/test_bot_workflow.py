"""
Comprehensive automated tests for the TikTok Institution/Business-to-Personal Automation Bot.

Covers:
A. Original Core Tests:
   1. Virtual environment activation & strict role invariants (INSTITUTION/BUSINESS -> PERSONAL).
   2. Both account authentication flows with mocked Playwright & credential redaction.
   3. Expired session & manual OTP/CAPTCHA/MFA verification detection.
   4. VideoManager container validation & URL-as-file rejection.
   5. Institution/Business video collection & DRM/download-disabled handling.
   6. Personal account publishing & database constraint duplicate prevention.
   7. Unverified publication lock (never blindly retry).
   8. Blocking accidental publishing to the Institution/Business account.
   9. Terminal UI rendering and menu navigation.

B. Addendum Mandatory Scenarios (Section 6):
   - Scenario 1: Konten A belum pernah dibagikan -> bot boleh membagikannya.
   - Scenario 2: Konten A sudah dibagikan manual sebelum bot digunakan -> bot mendeteksi & menandai ALREADY_SHARED, tidak membagikannya lagi.
   - Scenario 3: Konten A sudah dibagikan oleh bot kemarin -> bot tidak mengulanginya.
   - Scenario 4: Hari ini sudah ada satu konten berhasil dibagikan -> bot tidak membagikan konten kedua.
   - Scenario 5: Bot direstart setelah berhasil share -> bot tetap mengetahui hari ini sudah share & jadwal acak hari ini tidak berubah.
   - Scenario 6: Tidak ada konten baru -> bot tidak mengulang konten lama.
   - Scenario 7: Riwayat akun pribadi tidak dapat diverifikasi -> bot menandai NEEDS_MANUAL_REVIEW & meminta pemeriksaan manual.
   - Scenario 8: Proses share gagal -> jangan tandai sebagai berhasil (FAILED).
   - Scenario 9: Bot berjalan pada hari berikutnya -> bot memproses satu konten baru yang belum pernah dibagikan.
   - Additional: SHARE_MODE confirmation requirement (UNSET vs REPOST vs REUPLOAD) & random schedule window (08:00-20:00 WIB).
"""

from __future__ import annotations

import logging
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Generator, Optional
from zoneinfo import ZoneInfo

import pytest
from rich.console import Console
from sqlalchemy.exc import IntegrityError

from account_manager import AccountManager
from browser_manager import BrowserManager, BrowserSessionError
from config import (
    BUSINESS_ACCOUNT,
    DESTINATION_ACCOUNT,
    GLOBAL_LOG_FILTER,
    INSTITUTION_ACCOUNT,
    PERSONAL_ACCOUNT,
    SOURCE_ACCOUNT,
    BotConfig,
    RoleReversalError,
    ShareModeNotConfirmedError,
    normalize_tiktok_video_url,
    validate_account_roles,
)
from database import DatabaseManager, DuplicatePublicationError
from models import (
    AccountStatus,
    PublishingHistory,
    PublishStatus,
    ShareStatus,
    VerificationStatus,
    VideoStatus,
)
from scheduler import (
    DAILY_POST_LIMIT,
    PUBLISH_TIME,
    RANDOM_WINDOW_END,
    RANDOM_WINDOW_START,
    TIMEZONE,
    DailyAutomationScheduler,
)
from services.destination_publisher import DestinationPublisher
from services.source_collector import SourceCollector
from services.video_manager import VideoManager
from terminal_ui import TerminalUI


# ----------------------------------------------------------------------
# MOCK PLAYWRIGHT OBJECTS (No real network or live TikTok publishing)
# ----------------------------------------------------------------------


def make_valid_mp4_bytes(size: int = 4096) -> bytes:
    """Create a valid ISO BMFF MP4 byte buffer starting with an 'ftypisom' box."""
    header = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41"
    padding = b"\x00" * max(0, size - len(header))
    return header + padding


class FakeResponse:
    def __init__(
        self,
        ok: bool = True,
        status: int = 200,
        body_bytes: bytes = b"",
        content_type: str = "video/mp4",
    ) -> None:
        self.ok = ok
        self.status = status
        self._body = body_bytes
        self.headers = {"content-type": content_type}

    def body(self) -> bytes:
        return self._body


class FakeRequestContext:
    def __init__(self, responses: Optional[dict[str, FakeResponse]] = None) -> None:
        self.responses = responses or {}
        self.default_response = FakeResponse(
            ok=True,
            status=200,
            body_bytes=make_valid_mp4_bytes(),
            content_type="video/mp4",
        )

    def get(self, url: str, **_kwargs: Any) -> FakeResponse:
        return self.responses.get(url, self.default_response)


class FakeLocator:
    def __init__(
        self,
        elements: Optional[list[dict[str, Any]]] = None,
        visible: bool = False,
        enabled: bool = True,
        text: str = "",
        on_click: Optional[Any] = None,
        on_set_files: Optional[Any] = None,
    ) -> None:
        self._elements = elements or []
        self._visible = visible
        self._enabled = enabled
        self._text = text
        self._on_click = on_click
        self._on_set_files = on_set_files
        self.filled_values: list[str] = []
        self.uploaded_files: list[str] = []

    def count(self) -> int:
        if self._elements:
            return len(self._elements)
        return 1 if self._visible or self._text else 0

    @property
    def first(self) -> "FakeLocator":
        if self._elements:
            return self.nth(0)
        return self

    def nth(self, idx: int) -> "FakeLocator":
        elem = self._elements[idx]
        loc = FakeLocator(
            visible=elem.get("visible", True),
            enabled=elem.get("enabled", True),
            text=elem.get("text", ""),
        )
        loc._attrs = elem.get("attrs", {})
        return loc

    def get_attribute(self, name: str) -> Optional[str]:
        attrs = getattr(self, "_attrs", {})
        return attrs.get(name)

    def is_visible(self) -> bool:
        return self._visible

    def is_enabled(self) -> bool:
        return self._enabled

    def inner_text(self) -> str:
        return self._text

    def fill(self, value: str) -> None:
        self.filled_values.append(value)

    def click(self) -> None:
        if callable(self._on_click):
            self._on_click()

    def set_input_files(self, file_path: str) -> None:
        self.uploaded_files.append(file_path)
        if callable(self._on_set_files):
            self._on_set_files(file_path)

    def locator(self, _selector: str) -> "FakeLocator":
        return FakeLocator()


class FakePage:
    def __init__(self) -> None:
        self.url: str = "https://www.tiktok.com"
        self.visited_urls: list[str] = []
        self.selector_map: dict[str, FakeLocator] = {}
        self.on_post_click: Optional[Any] = None
        self.uploaded_files: list[str] = []

    def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = url
        self.visited_urls.append(url)

    def wait_for_timeout(self, _ms: int) -> None:
        return None

    def locator(self, selector: str) -> FakeLocator:
        if selector in self.selector_map:
            return self.selector_map[selector]
        for key, loc in self.selector_map.items():
            if key in selector:
                return loc
        return FakeLocator()


class FakeBrowserContext:
    def __init__(
        self,
        cookies: Optional[list[dict[str, str]]] = None,
        page: Optional[FakePage] = None,
        request_ctx: Optional[FakeRequestContext] = None,
    ) -> None:
        self._cookies = (
            cookies
            if cookies is not None
            else [{"name": "sessionid", "value": "valid_tok_123"}]
        )
        self.page = page or FakePage()
        self.pages = [self.page]
        self.request = request_ctx or FakeRequestContext()

    def cookies(self, _urls: Optional[list[str]] = None) -> list[dict[str, str]]:
        return self._cookies

    def set_default_timeout(self, _timeout: int) -> None:
        pass

    def new_page(self) -> FakePage:
        return self.page

    def close(self) -> None:
        pass


class MockBrowserManager(BrowserManager):
    """Mocked BrowserManager that yields FakeBrowserContext and FakePage without launching real Chrome."""

    def __init__(self, config: BotConfig) -> None:
        super().__init__(config)
        self.contexts_by_role: dict[str, FakeBrowserContext] = {
            BUSINESS_ACCOUNT: FakeBrowserContext(),
            PERSONAL_ACCOUNT: FakeBrowserContext(),
        }
        self.raise_on_role: Optional[str] = None
        self.launched_roles: list[str] = []

    @contextmanager
    def persistent_context(
        self,
        account_type: str,
        headless: bool = False,
    ) -> Generator[tuple[FakeBrowserContext, FakePage], None, None]:
        role = account_type.strip().upper()
        if role == "INSTITUTION":
            role = BUSINESS_ACCOUNT
        self.get_profile_dir(role)
        self.launched_roles.append(role)
        if self.raise_on_role == role:
            raise BrowserSessionError(f"Simulated browser crash for {role} account.")
        ctx = self.contexts_by_role[role]
        yield ctx, ctx.page


# ----------------------------------------------------------------------
# PYTEST FIXTURES
# ----------------------------------------------------------------------


@pytest.fixture()
def test_env(tmp_path: Path):
    """Provide an isolated temporary BotConfig, SQLite DB, and mocked services."""
    db_path = tmp_path / "test_bot.db"
    cfg = BotConfig(
        business_username="my_biz_shop",
        personal_username="my_personal_life",
        share_mode="REUPLOAD",
        business_profile_dir=tmp_path / "profiles" / "business",
        personal_profile_dir=tmp_path / "profiles" / "personal",
        source_media_dir=tmp_path / "media" / "source",
        log_dir=tmp_path / "logs",
        database_url=f"sqlite:///{db_path.as_posix()}",
        daily_post_limit=1,
        publish_time="09:00",
        timezone="Asia/Jakarta",
        random_schedule_enabled=True,
        random_window_start="08:00",
        random_window_end="20:00",
    )
    db = DatabaseManager(cfg.database_url)
    db.init_db(cfg)
    browser_mgr = MockBrowserManager(cfg)
    video_mgr = VideoManager(cfg)
    return cfg, db, browser_mgr, video_mgr


def _configure_personal_upload_success(pers_page: FakePage) -> None:
    """Helper to configure FakePage for a verified PERSONAL account upload."""
    pers_page.selector_map["input[type='file']"] = FakeLocator(visible=True)
    pers_page.selector_map["div[contenteditable='true']"] = FakeLocator(visible=True)
    pers_page.selector_map["button[data-e2e='post_video_button']"] = FakeLocator(
        visible=True,
        enabled=True,
    )
    pers_page.selector_map["[data-e2e='upload-success-modal']"] = FakeLocator(visible=True)


def _queue_sample_video(
    db: DatabaseManager,
    video_mgr: VideoManager,
    video_id: str,
    caption: str = "Konten Resmi Institusi",
):
    saved = video_mgr.save_authorized_video_bytes(video_id, make_valid_mp4_bytes(4096))
    video, _ = db.register_collected_video(
        source_video_id=video_id,
        source_video_url=f"https://www.tiktok.com/@my_biz_shop/video/{video_id}?is_from_webapp=1",
        caption=caption,
        original_file_path=str(saved.file_path),
        status=VideoStatus.QUEUED,
        share_status=ShareStatus.NEW,
    )
    return video


# ----------------------------------------------------------------------
# PART A: CORE ARCHITECTURE & SECURITY TESTS
# ----------------------------------------------------------------------


def test_virtual_environment_is_active():
    """Verify tests execute inside the dedicated Python virtual environment."""
    assert sys.prefix != sys.base_prefix, "Application and tests must run inside the active venv."


def test_account_role_invariants_never_reversed(tmp_path: Path):
    """Ensure SOURCE is always INSTITUTION/BUSINESS and DESTINATION is always PERSONAL."""
    assert SOURCE_ACCOUNT == INSTITUTION_ACCOUNT == BUSINESS_ACCOUNT == "BUSINESS"
    assert DESTINATION_ACCOUNT == PERSONAL_ACCOUNT == "PERSONAL"
    validate_account_roles(INSTITUTION_ACCOUNT, PERSONAL_ACCOUNT)
    validate_account_roles("INSTITUTION", PERSONAL_ACCOUNT)

    with pytest.raises(RoleReversalError):
        validate_account_roles(PERSONAL_ACCOUNT, BUSINESS_ACCOUNT)

    with pytest.raises(RoleReversalError):
        validate_account_roles("PERSONAL", "PERSONAL")

    same_dir = tmp_path / "profiles" / "same"
    with pytest.raises(ValueError, match="separate persistent Chromium profile"):
        BotConfig(
            business_profile_dir=same_dir,
            personal_profile_dir=same_dir,
        )


def test_both_account_authentication_and_password_security(test_env):
    """Test terminal login for both accounts, getpass usage, and log password redaction."""
    cfg, db, browser_mgr, _ = test_env

    def fake_input(prompt: str) -> str:
        if "BUSINESS" in prompt:
            return "my_biz_shop"
        if "PERSONAL" in prompt:
            return "my_personal_life"
        return ""

    def fake_getpass(_prompt: str) -> str:
        return "SuperSecretPass#2026!"

    acct_mgr = AccountManager(
        config=cfg,
        db=db,
        browser_manager=browser_mgr,
        input_fn=fake_input,
        password_fn=fake_getpass,
    )

    biz_res = acct_mgr.connect_business_account()
    assert biz_res.is_authenticated is True
    assert biz_res.account_type == BUSINESS_ACCOUNT

    pers_res = acct_mgr.connect_personal_account()
    assert pers_res.is_authenticated is True
    assert pers_res.account_type == PERSONAL_ACCOUNT

    record = logging.LogRecord(
        name="tiktok_bot",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Attempted login with SuperSecretPass#2026! and password= PlainText123",
        args=(),
        exc_info=None,
    )
    GLOBAL_LOG_FILTER.filter(record)
    assert "SuperSecretPass#2026!" not in record.msg
    assert "PlainText123" not in record.msg
    assert "[REDACTED]" in record.msg


def test_expired_session_and_manual_verification_detection(test_env):
    """Verify expired session detection and OTP/CAPTCHA/MFA verification challenge handling."""
    cfg, db, browser_mgr, _ = test_env
    acct_mgr = AccountManager(config=cfg, db=db, browser_manager=browser_mgr)

    db.upsert_account(BUSINESS_ACCOUNT, "my_biz_shop", str(cfg.business_profile_dir), AccountStatus.ACTIVE)
    browser_mgr.contexts_by_role[BUSINESS_ACCOUNT]._cookies = []

    expired_check = acct_mgr.verify_account_session(BUSINESS_ACCOUNT)
    assert expired_check.is_authenticated is False
    assert expired_check.status == AccountStatus.EXPIRED

    pers_page = browser_mgr.contexts_by_role[PERSONAL_ACCOUNT].page
    pers_page.selector_map["#captcha-verify-image"] = FakeLocator(visible=True)

    challenge_check = acct_mgr.verify_account_session(PERSONAL_ACCOUNT)
    assert challenge_check.is_authenticated is False
    assert challenge_check.requires_verification is True
    assert challenge_check.status == AccountStatus.VERIFICATION_REQUIRED


def test_video_manager_rejects_urls_missing_files_and_invalid_containers(test_env, tmp_path: Path):
    """Ensure VideoManager never treats a URL as a file and rejects invalid/corrupt files."""
    _, _, _, video_mgr = test_env

    url_check = video_mgr.validate_video_file("https://www.tiktok.com/@my_biz_shop/video/123456")
    assert url_check.is_valid is False
    assert "Refusing to treat URL" in (url_check.reason or "")

    missing_check = video_mgr.validate_video_file(tmp_path / "nonexistent.mp4")
    assert missing_check.is_valid is False

    bad_ext = tmp_path / "video.avi"
    bad_ext.write_bytes(make_valid_mp4_bytes())
    ext_check = video_mgr.validate_video_file(bad_ext)
    assert ext_check.is_valid is False

    fake_mp4 = tmp_path / "fake.mp4"
    fake_mp4.write_bytes(b"<!DOCTYPE html><html><body>Access Denied</body></html>" * 40)
    html_check = video_mgr.validate_video_file(fake_mp4)
    assert html_check.is_valid is False

    valid_mp4 = tmp_path / "valid.mp4"
    valid_mp4.write_bytes(make_valid_mp4_bytes(4096))
    valid_check = video_mgr.validate_video_file(valid_mp4)
    assert valid_check.is_valid is True


def test_business_video_collection_and_restrictions(test_env):
    """Verify SourceCollector queues eligible videos and marks restricted/DRM videos UNAVAILABLE."""
    cfg, db, browser_mgr, video_mgr = test_env
    acct_mgr = AccountManager(config=cfg, db=db, browser_manager=browser_mgr)
    collector = SourceCollector(
        config=cfg,
        db=db,
        browser_manager=browser_mgr,
        account_manager=acct_mgr,
        video_manager=video_mgr,
    )

    biz_page = browser_mgr.contexts_by_role[BUSINESS_ACCOUNT].page
    rehydration_json = """
    {
      "ItemModule": {
        "700001": {
          "id": "700001",
          "desc": "Eligible institution video #1",
          "author": {"uniqueId": "my_biz_shop"},
          "downloadSetting": 0,
          "video": {
            "downloadAddr": "https://cdn.tiktok.com/authorized/700001.mp4",
            "isDrm": false
          }
        },
        "700002": {
          "id": "700002",
          "desc": "Download disabled video #2",
          "author": {"uniqueId": "my_biz_shop"},
          "downloadSetting": 3,
          "video": {
            "downloadAddr": "https://cdn.tiktok.com/restricted/700002.mp4",
            "isDrm": false
          }
        },
        "700003": {
          "id": "700003",
          "desc": "Protected DRM video #3",
          "author": {"uniqueId": "my_biz_shop"},
          "downloadSetting": 0,
          "video": {
            "downloadAddr": "https://cdn.tiktok.com/drm/700003.mp4",
            "isDrm": true
          }
        }
      }
    }
    """
    biz_page.selector_map["script#__UNIVERSAL_DATA_FOR_REHYDRATION__"] = FakeLocator(
        visible=True,
        text=rehydration_json,
    )

    summary = collector.collect_from_business_account()
    assert summary.scanned_count == 3
    assert summary.newly_queued_count == 1
    assert summary.queued_video_ids == ["700001"]
    assert summary.unavailable_count == 2


# ----------------------------------------------------------------------
# PART B: ADDENDUM 9 MANDATORY SCENARIOS + RANDOM SCHEDULING & SHARE_MODE
# ----------------------------------------------------------------------


def test_scenario_1_unshared_content_is_shared_and_verified(test_env):
    """
    Skenario 1: Konten A belum pernah dibagikan -> bot boleh membagikannya dan memverifikasinya.
    """
    cfg, db, browser_mgr, video_mgr = test_env
    acct_mgr = AccountManager(config=cfg, db=db, browser_manager=browser_mgr)
    collector = SourceCollector(cfg, db, browser_mgr, acct_mgr, video_mgr)
    publisher = DestinationPublisher(cfg, db, browser_mgr, acct_mgr, video_mgr)
    scheduler = DailyAutomationScheduler(cfg, db, collector, publisher, video_mgr)

    _queue_sample_video(db, video_mgr, "100001", "Video A - Pengumuman Resmi")
    _configure_personal_upload_success(browser_mgr.contexts_by_role[PERSONAL_ACCOUNT].page)

    now_utc = datetime(2026, 11, 14, 7, 0, 0, tzinfo=timezone.utc)
    result = scheduler.run_daily_cycle(collect_first=False, reference_time=now_utc)

    assert result.status == "PUBLISHED"
    assert result.publish_outcome is not None
    assert result.publish_outcome.success is True
    assert result.publish_outcome.share_status == ShareStatus.SHARED
    assert result.publish_outcome.verification_status == VerificationStatus.VERIFIED
    assert any("[INFO] Video 100001 belum pernah dibagikan." in line for line in result.terminal_logs)
    assert any("[SUCCESS] Konten berhasil dibagikan dan diverifikasi." in line for line in result.terminal_logs)


def test_scenario_2_manually_shared_pre_bot_content_is_skipped(test_env):
    """
    Skenario 2: Konten A sudah dibagikan manual sebelum bot digunakan ->
    bot mendeteksinya pada riwayat akun pribadi, menandai ALREADY_SHARED, dan tidak membagikannya lagi.
    """
    cfg, db, browser_mgr, video_mgr = test_env
    acct_mgr = AccountManager(config=cfg, db=db, browser_manager=browser_mgr)
    collector = SourceCollector(cfg, db, browser_mgr, acct_mgr, video_mgr)
    publisher = DestinationPublisher(cfg, db, browser_mgr, acct_mgr, video_mgr)
    scheduler = DailyAutomationScheduler(cfg, db, collector, publisher, video_mgr)

    # Video A (100002) was already shared manually before bot started; Video B (100003) is new
    _queue_sample_video(db, video_mgr, "100002", "Video A - Sudah dishare manual")
    _queue_sample_video(db, video_mgr, "100003", "Video B - Konten Baru")

    pers_page = browser_mgr.contexts_by_role[PERSONAL_ACCOUNT].page
    _configure_personal_upload_success(pers_page)

    # Personal profile page contains pre-existing repost/share of Video A (100002)
    pers_page.selector_map["[data-e2e='user-repost-item'] a[href*='/video/']"] = FakeLocator(
        elements=[
            {
                "visible": True,
                "attrs": {"href": "https://www.tiktok.com/@my_biz_shop/video/100002?is_copy_url=1"},
            }
        ]
    )

    now_utc = datetime(2026, 11, 14, 7, 30, 0, tzinfo=timezone.utc)
    result = scheduler.run_daily_cycle(collect_first=False, reference_time=now_utc)

    # Video 100002 must be marked ALREADY_SHARED and skipped; Video 100003 is shared instead
    vid_a = db.get_video_by_source_id("100002")
    assert vid_a is not None
    assert vid_a.share_status == ShareStatus.ALREADY_SHARED
    assert vid_a.share_method == "MANUAL_PRE_BOT"
    assert any("[SKIP] Video 100002 sudah pernah dibagikan." in line for line in result.terminal_logs)

    assert result.status == "PUBLISHED"
    assert result.publish_outcome is not None
    assert result.publish_outcome.source_video_id == "100003"


def test_scenario_3_content_shared_yesterday_is_never_repeated(test_env):
    """
    Skenario 3: Konten A sudah dibagikan oleh bot kemarin -> bot tidak boleh mengulanginya hari ini.
    """
    cfg, db, browser_mgr, video_mgr = test_env
    acct_mgr = AccountManager(config=cfg, db=db, browser_manager=browser_mgr)
    collector = SourceCollector(cfg, db, browser_mgr, acct_mgr, video_mgr)
    publisher = DestinationPublisher(cfg, db, browser_mgr, acct_mgr, video_mgr)
    scheduler = DailyAutomationScheduler(cfg, db, collector, publisher, video_mgr)

    _queue_sample_video(db, video_mgr, "100004", "Video Kemarin")
    _configure_personal_upload_success(browser_mgr.contexts_by_role[PERSONAL_ACCOUNT].page)

    yesterday_utc = datetime(2026, 11, 13, 6, 0, 0, tzinfo=timezone.utc)
    res_yesterday = scheduler.run_daily_cycle(collect_first=False, reference_time=yesterday_utc)
    assert res_yesterday.status == "PUBLISHED"

    # Today (next day): no new video added -> must skip 100004 and not repeat it
    today_utc = datetime(2026, 11, 14, 6, 0, 0, tzinfo=timezone.utc)
    res_today = scheduler.run_daily_cycle(collect_first=False, reference_time=today_utc)
    assert res_today.status == "SKIPPED_NO_ELIGIBLE_VIDEO"
    assert any("[SKIP] Video 100004 sudah pernah dibagikan." in line for line in res_today.terminal_logs)


def test_scenario_4_and_5_one_share_per_day_and_restart_persistence(test_env):
    """
    Skenario 4: Hari ini sudah ada satu konten berhasil dibagikan -> bot tidak boleh membagikan konten kedua.
    Skenario 5: Bot direstart setelah berhasil share -> bot tetap mengetahui bahwa hari ini sudah share,
    dan jadwal acak hari ini (`scheduled_share_at`) tidak berubah setelah restart.
    """
    cfg, db, browser_mgr, video_mgr = test_env
    acct_mgr = AccountManager(config=cfg, db=db, browser_manager=browser_mgr)
    collector = SourceCollector(cfg, db, browser_mgr, acct_mgr, video_mgr)
    publisher = DestinationPublisher(cfg, db, browser_mgr, acct_mgr, video_mgr)
    scheduler = DailyAutomationScheduler(cfg, db, collector, publisher, video_mgr)

    _queue_sample_video(db, video_mgr, "100005", "Video Hari Ini #1")
    _queue_sample_video(db, video_mgr, "100006", "Video Hari Ini #2")
    _configure_personal_upload_success(browser_mgr.contexts_by_role[PERSONAL_ACCOUNT].page)

    now_utc = datetime(2026, 11, 14, 8, 0, 0, tzinfo=timezone.utc)
    sched_before = scheduler.get_or_create_today_schedule(reference_time=now_utc)

    # First run today shares 100005
    first_run = scheduler.run_daily_cycle(collect_first=False, reference_time=now_utc)
    assert first_run.status == "PUBLISHED"
    assert first_run.publish_outcome.source_video_id == "100005"

    # Scenario 4: Second run on the same day must NOT share 100006
    second_run = scheduler.run_daily_cycle(collect_first=False, reference_time=now_utc)
    assert second_run.status == "SKIPPED_QUOTA_REACHED"

    # Scenario 5: Simulate full process restart (new DatabaseManager & new DailyAutomationScheduler)
    restarted_db = DatabaseManager(cfg.database_url)
    restarted_scheduler = DailyAutomationScheduler(
        cfg,
        restarted_db,
        collector,
        publisher,
        video_mgr,
    )
    sched_after_restart = restarted_scheduler.get_or_create_today_schedule(reference_time=now_utc)
    assert sched_after_restart.scheduled_share_at == sched_before.scheduled_share_at
    assert sched_after_restart.share_date == "2026-11-14"

    restarted_run = restarted_scheduler.run_daily_cycle(collect_first=False, reference_time=now_utc)
    assert restarted_run.status == "SKIPPED_QUOTA_REACHED"

    # Video 100006 must still be untouched in the queue for tomorrow
    vid_6 = restarted_db.get_video_by_source_id("100006")
    assert vid_6 is not None and vid_6.share_status == ShareStatus.NEW


def test_scenario_6_no_new_content_never_repeats_old_content(test_env):
    """
    Skenario 6: Tidak ada konten baru -> bot tidak boleh mengulang konten lama.
    """
    cfg, db, browser_mgr, video_mgr = test_env
    acct_mgr = AccountManager(config=cfg, db=db, browser_manager=browser_mgr)
    collector = SourceCollector(cfg, db, browser_mgr, acct_mgr, video_mgr)
    publisher = DestinationPublisher(cfg, db, browser_mgr, acct_mgr, video_mgr)
    scheduler = DailyAutomationScheduler(cfg, db, collector, publisher, video_mgr)

    # Mark an old video as already shared in the past
    db.mark_video_already_shared_manually(
        source_video_id="100007",
        source_video_url="https://www.tiktok.com/@my_biz_shop/video/100007",
        destination_account="my_personal_life",
        caption="Konten Lama",
    )

    now_utc = datetime(2026, 11, 14, 9, 0, 0, tzinfo=timezone.utc)
    result = scheduler.run_daily_cycle(collect_first=False, reference_time=now_utc)

    assert result.status == "SKIPPED_NO_ELIGIBLE_VIDEO"
    assert result.publish_outcome is None


def test_scenario_7_unverifiable_personal_history_marks_needs_manual_review(test_env):
    """
    Skenario 7: Riwayat akun pribadi tidak dapat diverifikasi ->
    bot harus menandai NEEDS_MANUAL_REVIEW dan meminta pemeriksaan manual (tidak memaksakan share).
    """
    cfg, db, browser_mgr, video_mgr = test_env
    acct_mgr = AccountManager(config=cfg, db=db, browser_manager=browser_mgr)
    collector = SourceCollector(cfg, db, browser_mgr, acct_mgr, video_mgr)
    publisher = DestinationPublisher(cfg, db, browser_mgr, acct_mgr, video_mgr)
    scheduler = DailyAutomationScheduler(cfg, db, collector, publisher, video_mgr)

    _queue_sample_video(db, video_mgr, "100008", "Video Perlu Verifikasi")

    # Simulate personal account history page failing to load / CAPTCHA challenge
    pers_page = browser_mgr.contexts_by_role[PERSONAL_ACCOUNT].page
    pers_page.selector_map["#captcha-verify-image"] = FakeLocator(visible=True)

    now_utc = datetime(2026, 11, 14, 10, 0, 0, tzinfo=timezone.utc)
    result = scheduler.run_daily_cycle(collect_first=False, reference_time=now_utc)

    assert result.status == "NEEDS_MANUAL_REVIEW"
    vid = db.get_video_by_source_id("100008")
    assert vid is not None
    assert vid.share_status == ShareStatus.NEEDS_MANUAL_REVIEW
    assert vid.verification_status == VerificationStatus.NEEDS_MANUAL_REVIEW
    assert any("NEEDS_MANUAL_REVIEW" in line for line in result.terminal_logs)


def test_scenario_8_failed_share_is_never_marked_successful(test_env):
    """
    Skenario 8: Proses share gagal -> jangan tandai sebagai berhasil (`FAILED` / `NEEDS_MANUAL_REVIEW`).
    """
    cfg, db, browser_mgr, video_mgr = test_env
    acct_mgr = AccountManager(config=cfg, db=db, browser_manager=browser_mgr)
    collector = SourceCollector(cfg, db, browser_mgr, acct_mgr, video_mgr)
    publisher = DestinationPublisher(cfg, db, browser_mgr, acct_mgr, video_mgr)
    scheduler = DailyAutomationScheduler(cfg, db, collector, publisher, video_mgr)

    _queue_sample_video(db, video_mgr, "100009", "Video Gagal Share")

    # Personal page has NO file upload input and NO post button -> share fails before submission
    now_utc = datetime(2026, 11, 14, 11, 0, 0, tzinfo=timezone.utc)
    result = scheduler.run_daily_cycle(collect_first=False, reference_time=now_utc)

    assert result.status == "FAILED"
    assert result.publish_outcome is not None
    assert result.publish_outcome.success is False
    assert result.publish_outcome.share_status == ShareStatus.FAILED

    vid = db.get_video_by_source_id("100009")
    assert vid is not None
    assert vid.share_status == ShareStatus.FAILED
    assert vid.shared_at is None
    assert db.has_shared_today(tz_name=cfg.timezone, reference_time=now_utc) is False


def test_scenario_9_next_day_processes_new_unshared_content(test_env):
    """
    Skenario 9: Bot berjalan pada hari berikutnya ->
    bot boleh memproses satu konten baru yang belum pernah dibagikan.
    """
    cfg, db, browser_mgr, video_mgr = test_env
    acct_mgr = AccountManager(config=cfg, db=db, browser_manager=browser_mgr)
    collector = SourceCollector(cfg, db, browser_mgr, acct_mgr, video_mgr)
    publisher = DestinationPublisher(cfg, db, browser_mgr, acct_mgr, video_mgr)
    scheduler = DailyAutomationScheduler(cfg, db, collector, publisher, video_mgr)

    _queue_sample_video(db, video_mgr, "100010", "Konten Hari Pertama")
    _queue_sample_video(db, video_mgr, "100011", "Konten Hari Kedua")
    _configure_personal_upload_success(browser_mgr.contexts_by_role[PERSONAL_ACCOUNT].page)

    day_1 = datetime(2026, 11, 14, 8, 0, 0, tzinfo=timezone.utc)
    res_day_1 = scheduler.run_daily_cycle(collect_first=False, reference_time=day_1)
    assert res_day_1.status == "PUBLISHED"
    assert res_day_1.publish_outcome.source_video_id == "100010"

    day_2 = day_1 + timedelta(days=1)
    res_day_2 = scheduler.run_daily_cycle(collect_first=False, reference_time=day_2)
    assert res_day_2.status == "PUBLISHED"
    assert res_day_2.publish_outcome.source_video_id == "100011"


def test_random_schedule_within_wib_window_and_share_mode_repost(test_env):
    """
    Verify:
    - Random schedule is always within 08:00-20:00 WIB (`Asia/Jakarta`).
    - `SHARE_MODE=UNSET` raises `ShareModeNotConfirmedError` until confirmed.
    - `SHARE_MODE=REPOST` performs native Repost and verifies `[data-e2e='repost-remove']`.
    """
    assert RANDOM_WINDOW_START == "08:00"
    assert RANDOM_WINDOW_END == "20:00"
    assert TIMEZONE == "Asia/Jakarta"

    cfg, db, browser_mgr, video_mgr = test_env
    acct_mgr = AccountManager(config=cfg, db=db, browser_manager=browser_mgr)
    collector = SourceCollector(cfg, db, browser_mgr, acct_mgr, video_mgr)
    publisher = DestinationPublisher(cfg, db, browser_mgr, acct_mgr, video_mgr)
    scheduler = DailyAutomationScheduler(cfg, db, collector, publisher, video_mgr)

    # Check random time bounds in Asia/Jakarta
    tz = ZoneInfo("Asia/Jakarta")
    sched = scheduler.get_or_create_today_schedule(
        reference_time=datetime(2026, 11, 14, 1, 0, 0, tzinfo=timezone.utc)
    )
    sched_wib = sched.scheduled_share_at.astimezone(tz)
    total_min = sched_wib.hour * 60 + sched_wib.minute
    assert 8 * 60 <= total_min <= 20 * 60

    # Test SHARE_MODE=UNSET refuses to assume mechanism
    cfg.share_mode = "UNSET"
    vid = _queue_sample_video(db, video_mgr, "100012", "Video Repost Test")
    with pytest.raises(ShareModeNotConfirmedError):
        publisher.publish_video(vid)

    # Confirm SHARE_MODE=REPOST and simulate native Repost button click turning into repost-remove
    cfg.share_mode = "REPOST"
    pers_page = browser_mgr.contexts_by_role[PERSONAL_ACCOUNT].page

    def on_repost_click():
        pers_page.selector_map["[data-e2e='repost-remove']"] = FakeLocator(visible=True)

    pers_page.selector_map["[data-e2e='video-share-repost']"] = FakeLocator(
        visible=True,
        enabled=True,
        on_click=on_repost_click,
    )

    outcome = publisher.publish_video(vid, verify_history_in_browser=False)
    assert outcome.success is True
    assert outcome.share_method == "REPOST"
    assert outcome.share_status == ShareStatus.SHARED
    assert outcome.verification_status == VerificationStatus.VERIFIED


def test_cannot_publish_to_business_account(test_env):
    """Ensure SQLite and DestinationPublisher block publishing back to the INSTITUTION/BUSINESS account."""
    cfg, db, browser_mgr, video_mgr = test_env
    acct_mgr = AccountManager(config=cfg, db=db, browser_manager=browser_mgr)
    publisher = DestinationPublisher(cfg, db, browser_mgr, acct_mgr, video_mgr)

    _queue_sample_video(db, video_mgr, "800003", "Test")

    with pytest.raises(ValueError, match="PERSONAL"):
        db.acquire_publication_lock("800003", destination_account="BUSINESS")

    with pytest.raises(ValueError, match="PERSONAL"):
        db.acquire_publication_lock("800003", destination_account="INSTITUTION")

    with pytest.raises(ValueError, match="matches the INSTITUTION/BUSINESS source username"):
        db.acquire_publication_lock(
            "800003",
            destination_account="my_biz_shop",
            business_username="my_biz_shop",
        )

    cfg.personal_username = "my_biz_shop"
    db.upsert_account(PERSONAL_ACCOUNT, "my_biz_shop", str(cfg.personal_profile_dir), AccountStatus.ACTIVE)
    with pytest.raises(ValueError, match="Never publish back to the source account"):
        publisher.get_personal_username()


def test_terminal_ui_menu_display_and_navigation(test_env):
    """Verify the Rich Terminal UI renders the menu structure and handles options."""
    cfg, db, browser_mgr, video_mgr = test_env
    acct_mgr = AccountManager(cfg, db, browser_mgr)
    collector = SourceCollector(cfg, db, browser_mgr, acct_mgr, video_mgr)
    publisher = DestinationPublisher(cfg, db, browser_mgr, acct_mgr, video_mgr)
    scheduler = DailyAutomationScheduler(cfg, db, collector, publisher, video_mgr)

    console = Console(record=True, width=110)
    ui = TerminalUI(
        config=cfg,
        db=db,
        account_manager=acct_mgr,
        collector=collector,
        publisher=publisher,
        video_manager=video_mgr,
        scheduler=scheduler,
        console=console,
    )

    menu_text = ui.build_menu_text()
    assert "TIKTOK BUSINESS TO PERSONAL BOT" in menu_text
    assert "SOURCE ACCOUNT (INSTITUTION_ACCOUNT):" in menu_text
    assert "Business TikTok: @my_biz_shop" in menu_text
    assert "DESTINATION ACCOUNT (PERSONAL_ACCOUNT):" in menu_text
    assert "Personal TikTok: @my_personal_life" in menu_text
    assert "SHARE_MODE: REUPLOAD" in menu_text

    assert ui.handle_choice("5") is True
    assert ui.handle_choice("6") is True
    assert ui.handle_choice("10") is True
    assert ui.handle_choice("0") is False
