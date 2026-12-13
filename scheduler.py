"""
APScheduler Daily Random Automation & 10-Step Daily Status Check Service (`scheduler.py`).

Configuration Defaults:
- SOURCE_ACCOUNT = INSTITUTION_ACCOUNT / BUSINESS_ACCOUNT
- DESTINATION_ACCOUNT = PERSONAL_ACCOUNT
- DAILY_POST_LIMIT = 1
- TIMEZONE = "Asia/Jakarta" (WIB)
- RANDOM_WINDOW_START = "08:00"
- RANDOM_WINDOW_END = "20:00"

Key Features:
1. Persistent Random Daily Schedule:
   - Selects one random share time per day within 08:00–20:00 WIB (configurable).
   - Stores `scheduled_share_at` and `share_date` in SQLite (`daily_schedules`) so
     restarting the bot on the same day NEVER alters today's random time.
2. Late-Start & Periodic Check Safety:
   - Periodically checks schedule status.
   - If the bot is started after today's scheduled share time has passed, it runs the
     Daily Status Check first (never sharing blindly without checking today's status & history).
3. 10-Step Daily Status Check & Pre-Share History Verification:
   - Checks today's WIB date and whether 1 share has already been completed today.
   - Fetches content from `INSTITUTION_ACCOUNT`.
   - Verifies each item against `PERSONAL_ACCOUNT` pre-bot manual history and bot SQLite history.
   - Marks unverifiable items as `NEEDS_MANUAL_REVIEW`.
   - Selects 1 unshared video (`NEW`/`PENDING`), shares via `SHARE_MODE`, verifies, and saves to SQLite.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from config import (
    BUSINESS_ACCOUNT,
    INDONESIAN_MONTHS,
    INSTITUTION_ACCOUNT,
    PERSONAL_ACCOUNT,
    BotConfig,
    ShareModeNotConfirmedError,
    format_date_indonesian,
    normalize_tiktok_video_url,
    setup_logging,
    validate_account_roles,
)
from database import DatabaseManager, DuplicatePublicationError
from models import DailySchedule, ShareStatus, VerificationStatus, Video, VideoStatus, utc_now
from services.destination_publisher import DestinationPublisher, PublishOutcome
from services.source_collector import CollectionSummary, SourceCollector
from services.video_manager import VideoManager

logger = setup_logging()

# Required module-level configuration constants
SOURCE_ACCOUNT: str = INSTITUTION_ACCOUNT
DESTINATION_ACCOUNT: str = PERSONAL_ACCOUNT
DAILY_POST_LIMIT: int = 1
PUBLISH_TIME: str = "09:00"
RANDOM_WINDOW_START: str = "08:00"
RANDOM_WINDOW_END: str = "20:00"
TIMEZONE: str = "Asia/Jakarta"

DAILY_JOB_ID = "daily_business_to_personal_publish"
PERIODIC_CHECK_JOB_ID = "periodic_daily_schedule_monitor"


@dataclass
class DailyCycleResult:
    """Result of executing the 10-step Daily Status Check and Share cycle."""

    status: str
    # Status values:
    # - 'PUBLISHED' / 'SHARED'
    # - 'SKIPPED_QUOTA_REACHED'
    # - 'SKIPPED_NO_ELIGIBLE_VIDEO'
    # - 'WAITING_FOR_SCHEDULE'
    # - 'NEEDS_MANUAL_REVIEW'
    # - 'FAILED'
    reason: str
    share_date: Optional[str] = None
    scheduled_share_at: Optional[datetime] = None
    collection_summary: Optional[CollectionSummary] = None
    publish_outcome: Optional[PublishOutcome] = None
    terminal_logs: list[str] = field(default_factory=list)


class DailyAutomationScheduler:
    """
    Manages the APScheduler random daily schedule and executes the 10-step daily
    status & history verification workflow.
    """

    def __init__(
        self,
        config: BotConfig,
        db: DatabaseManager,
        collector: SourceCollector,
        publisher: DestinationPublisher,
        video_manager: VideoManager,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> None:
        validate_account_roles(SOURCE_ACCOUNT, DESTINATION_ACCOUNT)
        self.config = config
        self.db = db
        self.collector = collector
        self.publisher = publisher
        self.video_manager = video_manager
        self._log_callback = log_callback

        self._scheduler: BackgroundScheduler = BackgroundScheduler(
            timezone=ZoneInfo(self.config.timezone)
        )
        self._is_paused: bool = False
        self._last_cycle_result: Optional[DailyCycleResult] = None

    def _emit(self, message: str, logs_list: Optional[list[str]] = None) -> None:
        """Record a formatted status line to logger, optional result log list, and terminal callback."""
        logger.info(message)
        if logs_list is not None:
            logs_list.append(message)
        if self._log_callback is not None:
            self._log_callback(message)

    @property
    def is_running(self) -> bool:
        """Return True if the background scheduler is running and not paused."""
        return bool(self._scheduler.running and not self._is_paused)

    @property
    def is_paused(self) -> bool:
        """Return True if the background scheduler is currently paused."""
        return bool(self._scheduler.running and self._is_paused)

    @property
    def last_cycle_result(self) -> Optional[DailyCycleResult]:
        return self._last_cycle_result

    def get_or_create_today_schedule(
        self,
        reference_time: Optional[datetime] = None,
        rng: Optional[random.Random] = None,
    ) -> DailySchedule:
        """
        Get or create today's random share schedule in `Asia/Jakarta` (WIB).
        Persisted in SQLite so restarts never alter today's scheduled time.
        """
        return self.db.get_or_create_daily_schedule(
            config=self.config,
            reference_time=reference_time,
            rng=rng,
        )

    def get_next_run_time(self) -> Optional[datetime]:
        """Return the scheduled execution time for today's random job or periodic monitor."""
        job = self._scheduler.get_job(DAILY_JOB_ID)
        if job is not None and getattr(job, "next_run_time", None) is not None:
            return getattr(job, "next_run_time", None)
        sched = self.get_or_create_today_schedule()
        tz = ZoneInfo(self.config.timezone)
        sched_dt = sched.scheduled_share_at
        if sched_dt.tzinfo is None:
            sched_dt = sched_dt.replace(tzinfo=timezone.utc)
        return sched_dt.astimezone(tz)

    def start(self, reference_time: Optional[datetime] = None) -> datetime | None:
        """
        Start or resume the daily automation scheduler:
        1. Persists (or loads) today's random share schedule in SQLite.
        2. Schedules today's run at `scheduled_share_at` (or runs late-start status check
           if `scheduled_share_at` has already passed today).
        3. Registers a periodic monitor job that ensures the schedule stays active across midnight rollovers.
        """
        validate_account_roles(SOURCE_ACCOUNT, DESTINATION_ACCOUNT)
        tz = ZoneInfo(self.config.timezone)
        now_utc = reference_time or utc_now()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        now_wib = now_utc.astimezone(tz)

        today_schedule = self.get_or_create_today_schedule(reference_time=now_utc)
        sched_utc = today_schedule.scheduled_share_at
        if sched_utc.tzinfo is None:
            sched_utc = sched_utc.replace(tzinfo=timezone.utc)
        sched_wib = sched_utc.astimezone(tz)

        # Schedule today's target run time if in the future, or next day rollover check
        if sched_wib > now_wib:
            trigger = DateTrigger(run_date=sched_wib, timezone=tz)
        else:
            hour, minute = sched_wib.hour, sched_wib.minute
            trigger = CronTrigger(hour=hour, minute=minute, timezone=tz)

        self._scheduler.add_job(
            func=self.run_daily_cycle,
            trigger=trigger,
            id=DAILY_JOB_ID,
            name="TikTok Institution to Personal Random Daily Share",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

        # Periodic monitor job to ensure daily random schedule is created & late-starts are checked
        self._scheduler.add_job(
            func=self.periodic_schedule_check,
            trigger=IntervalTrigger(
                seconds=max(15, self.config.scheduler_check_interval_seconds),
                timezone=tz,
            ),
            id=PERIODIC_CHECK_JOB_ID,
            name="Periodic Schedule & Status Monitor",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

        if not self._scheduler.running:
            self._scheduler.start()
        elif self._is_paused:
            self._scheduler.resume()

        self._is_paused = False
        logger.info(
            "Daily automation started (date=%s, random_schedule=%s WIB, window=%s-%s, limit=%d).",
            today_schedule.share_date,
            sched_wib.strftime("%H:%M"),
            self.config.random_window_start,
            self.config.random_window_end,
            self.config.daily_post_limit,
        )
        return sched_wib

    def periodic_schedule_check(
        self,
        reference_time: Optional[datetime] = None,
    ) -> Optional[DailyCycleResult]:
        """
        Periodic check called by APScheduler (or on startup after scheduled time has passed):
        - Ensures today's random schedule exists in SQLite.
        - If today's `scheduled_share_at` has not yet arrived, logs waiting status and does NOT share early.
        - If today's `scheduled_share_at` has arrived/passed, runs the 10-step Daily Status Check
          first (checking whether today already shared before taking any action).
        """
        tz = ZoneInfo(self.config.timezone)
        now_utc = reference_time or utc_now()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        now_wib = now_utc.astimezone(tz)

        today_schedule = self.get_or_create_today_schedule(reference_time=now_utc)
        sched_utc = today_schedule.scheduled_share_at
        if sched_utc.tzinfo is None:
            sched_utc = sched_utc.replace(tzinfo=timezone.utc)
        sched_wib = sched_utc.astimezone(tz)

        if now_wib < sched_wib:
            logs: list[str] = []
            self._emit(f"[INFO] Tanggal: {format_date_indonesian(now_wib)}", logs)
            self._emit(f"[INFO] Zona waktu: {self.config.timezone}", logs)
            self._emit(f"[INFO] Jadwal share hari ini: {sched_wib.strftime('%H:%M')} WIB", logs)
            self._emit("[INFO] Menunggu jadwal share...", logs)
            result = DailyCycleResult(
                status="WAITING_FOR_SCHEDULE",
                reason=f"Menunggu jadwal share hari ini pukul {sched_wib.strftime('%H:%M')} WIB.",
                share_date=today_schedule.share_date,
                scheduled_share_at=sched_wib,
                terminal_logs=logs,
            )
            self._last_cycle_result = result
            return result

        # Scheduled time has arrived or passed -> Run full Daily Status Check first!
        return self.run_daily_cycle(
            collect_first=True,
            reference_time=now_utc,
        )

    def pause(self) -> bool:
        """Pause the running daily automation scheduler."""
        if self._scheduler.running and not self._is_paused:
            self._scheduler.pause()
            self._is_paused = True
            logger.info("Daily automation paused.")
            return True
        return False

    def shutdown(self) -> None:
        """Cleanly stop the background scheduler if running."""
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
            self._is_paused = False
            logger.info("Daily automation scheduler shut down.")

    def update_schedule(
        self,
        publish_time: Optional[str] = None,
        timezone: Optional[str] = None,
        daily_post_limit: Optional[int] = None,
        random_window_start: Optional[str] = None,
        random_window_end: Optional[str] = None,
        random_schedule_enabled: Optional[bool] = None,
    ) -> None:
        """Update schedule configuration settings dynamically."""
        if publish_time is not None:
            self.config.publish_time = publish_time.strip()
        if timezone is not None:
            self.config.timezone = timezone.strip()
        if daily_post_limit is not None:
            self.config.daily_post_limit = int(daily_post_limit)
        if random_window_start is not None:
            self.config.random_window_start = random_window_start.strip()
        if random_window_end is not None:
            self.config.random_window_end = random_window_end.strip()
        if random_schedule_enabled is not None:
            self.config.random_schedule_enabled = bool(random_schedule_enabled)

        self.config.validate()

    def run_daily_cycle(
        self,
        collect_first: bool = True,
        reference_time: Optional[datetime] = None,
        verify_history_in_browser: bool = True,
    ) -> DailyCycleResult:
        """
        Execute the 10-Step Daily Status Check & Share Workflow:
        1. Check today's date in WIB (`Asia/Jakarta`).
        2. Check whether today already has a shared content item in SQLite.
        3. If already shared today, stop immediately (`SKIPPED_QUOTA_REACHED`).
        4. If not, collect content list from `INSTITUTION_ACCOUNT` (when `collect_first=True`).
        5. Check each content item's history against `PERSONAL_ACCOUNT` history and SQLite.
        6. Filter out (`[SKIP]`) all content already shared (`ALREADY_SHARED` / `SHARED`).
        7. Select 1 content item that has never been shared.
        8. Perform share according to `SHARE_MODE`.
        9. Verify that the share succeeded.
        10. Save permanent result to SQLite.
        """
        validate_account_roles(SOURCE_ACCOUNT, DESTINATION_ACCOUNT)
        logs: list[str] = []

        tz = ZoneInfo(self.config.timezone)
        now_utc = reference_time or utc_now()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        now_wib = now_utc.astimezone(tz)
        today_str = now_wib.strftime("%Y-%m-%d")

        today_schedule = self.get_or_create_today_schedule(reference_time=now_utc)
        sched_utc = today_schedule.scheduled_share_at
        if sched_utc.tzinfo is None:
            sched_utc = sched_utc.replace(tzinfo=timezone.utc)
        sched_wib = sched_utc.astimezone(tz)

        # Step 1: Log WIB Date, Timezone, and Today's Random Schedule
        self._emit(f"[INFO] Tanggal: {format_date_indonesian(now_wib)}", logs)
        self._emit(f"[INFO] Zona waktu: {self.config.timezone}", logs)
        self._emit(f"[INFO] Jadwal share hari ini: {sched_wib.strftime('%H:%M')} WIB", logs)
        self._emit("[INFO] Memeriksa status share harian...", logs)

        # Step 2 & 3: Check if today already has a shared content item
        published_today = self.db.count_publications_for_day(
            tz_name=self.config.timezone,
            reference_time=now_utc,
        )
        if published_today >= self.config.daily_post_limit:
            msg = (
                f"Hari ini ({today_str}) sudah ada {published_today}/{self.config.daily_post_limit} "
                f"konten yang berhasil dibagikan di zona waktu {self.config.timezone}. "
                "Menghentikan proses share untuk hari ini."
            )
            self._emit(f"[SKIP] {msg}", logs)
            result = DailyCycleResult(
                status="SKIPPED_QUOTA_REACHED",
                reason=msg,
                share_date=today_str,
                scheduled_share_at=sched_wib,
                terminal_logs=logs,
            )
            self._last_cycle_result = result
            return result

        self._emit("[SUCCESS] Hari ini belum melakukan share.", logs)

        # Step 4: Collect content from INSTITUTION_ACCOUNT if requested
        collection_summary: Optional[CollectionSummary] = None
        if collect_first:
            try:
                collection_summary = self.collector.collect_from_business_account()
            except Exception as exc:
                logger.warning(
                    "Collection step encountered an error (will check existing queue): %s",
                    exc,
                )

        # Step 5: Check content history against SQLite and live PERSONAL_ACCOUNT history
        self._emit("[INFO] Memeriksa riwayat konten...", logs)
        all_videos = sorted(
            self.db.list_collected_videos(limit=200),
            key=lambda v: (v.collected_at or now_utc, v.id),
        )

        # Inspect live PERSONAL_ACCOUNT history for pre-bot manual shares
        candidate_queue = self.db.list_publishing_queue()
        if verify_history_in_browser and candidate_queue:
            hist_scan = self.publisher.inspect_personal_account_history(
                candidate_videos=candidate_queue
            )
            if not hist_scan.verifiable:
                reason = (
                    hist_scan.reason
                    or "Riwayat akun pribadi tidak dapat diverifikasi."
                )
                for cand in candidate_queue:
                    self.db.mark_video_needs_manual_review(
                        source_video_id=cand.source_video_id,
                        source_video_url=cand.source_video_url,
                        destination_account=self.config.personal_username,
                        reason=reason,
                        caption=cand.content_caption or cand.caption,
                    )
                self._emit(
                    f"[WARNING] Riwayat akun pribadi tidak dapat diverifikasi ({reason}). "
                    "Konten ditandai sebagai NEEDS_MANUAL_REVIEW.",
                    logs,
                )
                result = DailyCycleResult(
                    status="NEEDS_MANUAL_REVIEW",
                    reason=reason,
                    share_date=today_str,
                    scheduled_share_at=sched_wib,
                    collection_summary=collection_summary,
                    terminal_logs=logs,
                )
                self._last_cycle_result = result
                return result

        # Refresh video list after personal history scan and log [SKIP] for already shared videos
        all_videos = sorted(
            self.db.list_collected_videos(limit=200),
            key=lambda v: (v.collected_at or now_utc, v.id),
        )
        for v in all_videos:
            if v.share_status in {ShareStatus.ALREADY_SHARED, ShareStatus.SHARED} or v.status in {
                VideoStatus.PUBLISHED,
                VideoStatus.ALREADY_SHARED,
                VideoStatus.SHARED,
            }:
                self._emit(f"[SKIP] Video {v.source_video_id} sudah pernah dibagikan.", logs)
            elif v.share_status == ShareStatus.NEEDS_MANUAL_REVIEW or v.status == VideoStatus.NEEDS_MANUAL_REVIEW:
                self._emit(
                    f"[SKIP] Video {v.source_video_id} membutuhkan pemeriksaan manual (NEEDS_MANUAL_REVIEW).",
                    logs,
                )

        # Step 6, 7, 8, 9, 10: Iterate over unshared candidates in queue until 1 is shared
        # (If a candidate is discovered on the live video page to already have 'Remove repost'
        # from an older manual repost, mark it ALREADY_SHARED, log [SKIP], and try the next candidate!)
        outcome: Optional[PublishOutcome] = None
        selected_video: Optional[Video] = None

        for candidate in self.db.list_publishing_queue():
            if self.db.is_video_already_published_or_locked(
                candidate.source_video_id, candidate.source_video_url
            ):
                self._emit(f"[SKIP] Video {candidate.source_video_id} sudah pernah dibagikan.", logs)
                continue

            if self.config.share_mode == "REUPLOAD":
                validation = self.video_manager.validate_video_file(candidate.original_file_path)
                if not validation.is_valid:
                    logger.warning(
                        "Skipping invalid/incomplete video %s in queue: %s",
                        candidate.source_video_id,
                        validation.reason,
                    )
                    self.db.update_video_status(
                        candidate.source_video_id,
                        VideoStatus.INVALID,
                        share_status=ShareStatus.FAILED,
                        verification_status=VerificationStatus.VERIFICATION_FAILED,
                    )
                    continue

            selected_video = candidate
            self._emit(f"[INFO] Video {selected_video.source_video_id} belum pernah dibagikan.", logs)

            try:
                outcome = self.publisher.publish_video(
                    selected_video,
                    verify_history_in_browser=False,  # Already verified above in Step 5
                    scheduled_share_at=sched_utc,
                    share_date=today_str,
                    reference_time=now_utc,
                )
            except ShareModeNotConfirmedError as exc:
                msg = str(exc)
                self._emit(f"[WARNING] {msg}", logs)
                result = DailyCycleResult(
                    status="FAILED",
                    reason=msg,
                    share_date=today_str,
                    scheduled_share_at=sched_wib,
                    collection_summary=collection_summary,
                    terminal_logs=logs,
                )
                self._last_cycle_result = result
                return result
            except DuplicatePublicationError as exc:
                msg = f"Duplicate prevention stopped publication: {exc}"
                self._emit(f"[SKIP] {msg}", logs)
                continue

            # If on-page inspection discovered the video was already manually reposted (`Remove repost`),
            # log [SKIP] and move on to the next candidate in the queue!
            if outcome.share_status == ShareStatus.ALREADY_SHARED:
                self._emit(
                    f"[SKIP] Video {selected_video.source_video_id} ternyata sudah berstatus Reposted di akun pribadi.",
                    logs,
                )
                outcome = None
                selected_video = None
                continue

            break

        if selected_video is None or outcome is None:
            msg = "Tidak ada konten baru yang memenuhi syarat untuk dibagikan hari ini. Konten lama tidak akan diulang."
            self._emit(f"[SKIP] {msg}", logs)
            result = DailyCycleResult(
                status="SKIPPED_NO_ELIGIBLE_VIDEO",
                reason=msg,
                share_date=today_str,
                scheduled_share_at=sched_wib,
                collection_summary=collection_summary,
                terminal_logs=logs,
            )
            self._last_cycle_result = result
            return result

        if outcome.success:
            self._emit("[SUCCESS] Konten berhasil dibagikan dan diverifikasi.", logs)
            msg = (
                f"Successfully shared video {outcome.source_video_id} from INSTITUTION/BUSINESS "
                f"(@{self.config.business_username}) to PERSONAL (@{outcome.destination_account})."
            )
            result = DailyCycleResult(
                status="PUBLISHED",
                reason=msg,
                share_date=today_str,
                scheduled_share_at=sched_wib,
                collection_summary=collection_summary,
                publish_outcome=outcome,
                terminal_logs=logs,
            )
        elif outcome.share_status == ShareStatus.NEEDS_MANUAL_REVIEW:
            msg = (
                f"Video {outcome.source_video_id} ditandai NEEDS_MANUAL_REVIEW: "
                f"{outcome.error_message}"
            )
            self._emit(f"[WARNING] {msg}", logs)
            result = DailyCycleResult(
                status="NEEDS_MANUAL_REVIEW",
                reason=msg,
                share_date=today_str,
                scheduled_share_at=sched_wib,
                collection_summary=collection_summary,
                publish_outcome=outcome,
                terminal_logs=logs,
            )
        else:
            msg = (
                f"Share video {outcome.source_video_id} ke PERSONAL "
                f"(@{outcome.destination_account}) gagal dengan status '{outcome.status}': "
                f"{outcome.error_message}"
            )
            self._emit(f"[ERROR] {msg}", logs)
            result = DailyCycleResult(
                status="FAILED",
                reason=msg,
                share_date=today_str,
                scheduled_share_at=sched_wib,
                collection_summary=collection_summary,
                publish_outcome=outcome,
                terminal_logs=logs,
            )

        self._last_cycle_result = result
        return result
