from __future__ import annotations

import random
from contextlib import contextmanager
from datetime import datetime, time, timezone
from typing import Generator, Optional, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from config import (
    DESTINATION_ACCOUNT,
    PERSONAL_ACCOUNT,
    SOURCE_ACCOUNT,
    BotConfig,
    normalize_tiktok_video_url,
    normalize_username,
    validate_account_roles,
)
from models import (
    Account,
    AccountStatus,
    Base,
    DailySchedule,
    PublishingHistory,
    PublishStatus,
    ShareStatus,
    VerificationStatus,
    Video,
    VideoStatus,
    utc_now,
)


class DuplicatePublicationError(RuntimeError):
    pass


def map_video_status_to_share_status(status: str) -> str:
    st = (status or "").upper()
    if st in {
        ShareStatus.NEW,
        ShareStatus.ALREADY_SHARED,
        ShareStatus.PENDING,
        ShareStatus.SHARED,
        ShareStatus.FAILED,
        ShareStatus.NEEDS_MANUAL_REVIEW,
    }:
        return st
    if st in {VideoStatus.QUEUED, VideoStatus.ELIGIBLE, VideoStatus.PUBLISHING}:
        return ShareStatus.PENDING
    if st == VideoStatus.PUBLISHED:
        return ShareStatus.SHARED
    if st in {VideoStatus.FAILED, VideoStatus.INVALID, VideoStatus.UNAVAILABLE}:
        return ShareStatus.FAILED
    return ShareStatus.NEW


class DatabaseManager:
    def __init__(self, database_url: str = "sqlite:///tiktok_bot.db") -> None:
        connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
        self.engine: Engine = create_engine(
            database_url,
            connect_args=connect_args,
            future=True,
        )
        if database_url.startswith("sqlite"):
            event.listen(self.engine, "connect", self._enable_sqlite_pragmas)

        self.SessionLocal = sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
            class_=Session,
        )

    @staticmethod
    def _enable_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    def init_db(self, config: Optional[BotConfig] = None) -> None:
        Base.metadata.create_all(bind=self.engine)
        if self.engine.url.get_backend_name() == "sqlite":
            self._ensure_sqlite_columns()
        if config is not None:
            self.ensure_default_accounts(config)

    def _ensure_sqlite_columns(self) -> None:
        expected_video_cols = {
            "content_caption": "TEXT",
            "first_seen_at": "DATETIME",
            "share_status": "VARCHAR(64) DEFAULT 'NEW'",
            "shared_at": "DATETIME",
            "share_method": "VARCHAR(64)",
            "destination_account": "VARCHAR(128)",
            "verification_status": "VARCHAR(64) DEFAULT 'UNVERIFIED'",
            "scheduled_share_at": "DATETIME",
            "share_date": "VARCHAR(16)",
        }
        expected_history_cols = {
            "source_video_url": "VARCHAR(1024)",
            "content_caption": "TEXT",
            "first_seen_at": "DATETIME",
            "shared_at": "DATETIME",
            "scheduled_share_at": "DATETIME",
            "share_date": "VARCHAR(16)",
            "share_method": "VARCHAR(64)",
            "share_status": "VARCHAR(64) DEFAULT 'PENDING'",
            "verification_status": "VARCHAR(64) DEFAULT 'UNVERIFIED'",
        }
        with self.engine.begin() as conn:
            for table_name, col_map in (
                ("videos", expected_video_cols),
                ("publishing_history", expected_history_cols),
            ):
                rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
                existing_cols = {r[1] for r in rows}
                for col_name, col_def in col_map.items():
                    if col_name not in existing_cols:
                        conn.execute(
                            text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")
                        )

            acct_sql_row = conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type='table' AND name='accounts'")
            ).fetchone()
            if acct_sql_row and acct_sql_row[0] and "'SOURCE'" not in acct_sql_row[0]:
                conn.execute(
                    text(
                        "CREATE TABLE accounts_new ("
                        "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
                        "account_type VARCHAR(32) NOT NULL, "
                        "username VARCHAR(128) NOT NULL, "
                        "browser_profile VARCHAR(512) NOT NULL, "
                        "session_status VARCHAR(64) NOT NULL, "
                        "created_at DATETIME NOT NULL, "
                        "CONSTRAINT uq_accounts_account_type UNIQUE (account_type), "
                        "CONSTRAINT ck_accounts_valid_account_type CHECK (account_type IN ('SOURCE', 'PERSONAL'))"
                        ")"
                    )
                )
                conn.execute(
                    text(
                        "INSERT INTO accounts_new (id, account_type, username, browser_profile, session_status, created_at) "
                        "SELECT id, CASE WHEN account_type = 'PERSONAL' THEN 'PERSONAL' ELSE 'SOURCE' END, "
                        "username, browser_profile, session_status, created_at FROM accounts"
                    )
                )
                conn.execute(text("DROP TABLE accounts"))
                conn.execute(text("ALTER TABLE accounts_new RENAME TO accounts"))

    @contextmanager
    def session_scope(self) -> Generator[Session, None, None]:
        session: Session = self.SessionLocal()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    @staticmethod
    def get_wib_date_str(
        tz_name: str = "Asia/Jakarta",
        reference_time: Optional[datetime] = None,
    ) -> str:
        tz = ZoneInfo(tz_name)
        now_dt = reference_time or utc_now()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        return now_dt.astimezone(tz).strftime("%Y-%m-%d")

    def get_daily_schedule(self, share_date: str) -> Optional[DailySchedule]:
        with self.session_scope() as session:
            return session.scalar(
                select(DailySchedule).where(DailySchedule.share_date == share_date)
            )

    def get_or_create_daily_schedule(
        self,
        config: BotConfig,
        reference_time: Optional[datetime] = None,
        rng: Optional[random.Random] = None,
    ) -> DailySchedule:
        tz = ZoneInfo(config.timezone)
        now_utc = reference_time or utc_now()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        now_local = now_utc.astimezone(tz)
        share_date_str = now_local.strftime("%Y-%m-%d")

        with self.session_scope() as session:
            existing = session.scalar(
                select(DailySchedule).where(DailySchedule.share_date == share_date_str)
            )
            if existing is not None:
                if existing.scheduled_share_at and existing.scheduled_share_at.tzinfo is None:
                    existing.scheduled_share_at = existing.scheduled_share_at.replace(
                        tzinfo=timezone.utc
                    )
                return existing

            if config.random_schedule_enabled:
                start_min, end_min = config.random_window_bounds_minutes
                rand_gen = rng or random.SystemRandom()
                chosen_total_minutes = rand_gen.randint(start_min, end_min)
                chosen_hour = chosen_total_minutes // 60
                chosen_minute = chosen_total_minutes % 60
            else:
                chosen_hour, chosen_minute = config.publish_hour_minute

            scheduled_local = datetime.combine(
                now_local.date(),
                time(hour=chosen_hour, minute=chosen_minute, second=0),
                tzinfo=tz,
            )

            schedule_row = DailySchedule(
                share_date=share_date_str,
                timezone=config.timezone,
                window_start=config.random_window_start,
                window_end=config.random_window_end,
                scheduled_share_at=scheduled_local.astimezone(timezone.utc),
                share_status=ShareStatus.PENDING,
            )
            session.add(schedule_row)
            session.flush()
            return schedule_row

    def mark_daily_schedule_shared(
        self,
        share_date: str,
        source_video_id: str,
        shared_at: Optional[datetime] = None,
    ) -> None:
        with self.session_scope() as session:
            sched = session.scalar(
                select(DailySchedule).where(DailySchedule.share_date == share_date)
            )
            if sched is not None:
                sched.share_status = ShareStatus.SHARED
                sched.source_video_id = source_video_id
                sched.shared_at = shared_at or utc_now()
                session.flush()

    def ensure_default_accounts(self, config: BotConfig) -> None:
        validate_account_roles(SOURCE_ACCOUNT, DESTINATION_ACCOUNT)
        with self.session_scope() as session:
            src_acct = session.scalar(
                select(Account).where(Account.account_type == SOURCE_ACCOUNT)
            )
            if not src_acct:
                src_acct = Account(
                    account_type=SOURCE_ACCOUNT,
                    username=normalize_username(config.source_username),
                    browser_profile=str(config.source_profile_dir),
                    session_status=AccountStatus.DISCONNECTED,
                )
                session.add(src_acct)
            else:
                src_acct.browser_profile = str(config.source_profile_dir)
                if config.source_username and src_acct.username == "source_account":
                    src_acct.username = normalize_username(config.source_username)

            pers_acct = session.scalar(
                select(Account).where(Account.account_type == PERSONAL_ACCOUNT)
            )
            if not pers_acct:
                pers_acct = Account(
                    account_type=PERSONAL_ACCOUNT,
                    username=normalize_username(config.personal_username),
                    browser_profile=str(config.personal_profile_dir),
                    session_status=AccountStatus.DISCONNECTED,
                )
                session.add(pers_acct)
            else:
                pers_acct.browser_profile = str(config.personal_profile_dir)
                if config.personal_username and pers_acct.username == "personal_account":
                    pers_acct.username = normalize_username(config.personal_username)

    def upsert_account(
        self,
        account_type: str,
        username: str,
        browser_profile: str,
        session_status: str,
    ) -> Account:
        role = account_type.strip().upper()
        if role not in {SOURCE_ACCOUNT, PERSONAL_ACCOUNT}:
            raise ValueError(f"Invalid account_type '{account_type}'. Must be SOURCE or PERSONAL.")

        clean_user = normalize_username(username)
        with self.session_scope() as session:
            acct = session.scalar(select(Account).where(Account.account_type == role))
            if acct is None:
                acct = Account(
                    account_type=role,
                    username=clean_user,
                    browser_profile=browser_profile,
                    session_status=session_status,
                )
                session.add(acct)
            else:
                if clean_user:
                    acct.username = clean_user
                acct.browser_profile = browser_profile
                acct.session_status = session_status
            session.flush()
            return acct

    def get_account(self, account_type: str) -> Optional[Account]:
        role = account_type.strip().upper()
        with self.session_scope() as session:
            return session.scalar(select(Account).where(Account.account_type == role))

    def get_all_accounts(self) -> list[Account]:
        with self.session_scope() as session:
            return list(session.scalars(select(Account).order_by(Account.id)).all())

    def get_video_by_source_id(self, source_video_id: str) -> Optional[Video]:
        with self.session_scope() as session:
            return session.scalar(
                select(Video).where(Video.source_video_id == str(source_video_id).strip())
            )

    def get_video_by_normalized_url(self, url: str) -> Optional[Video]:
        norm_url = normalize_tiktok_video_url(url)
        if not norm_url:
            return None
        with self.session_scope() as session:
            return session.scalar(select(Video).where(Video.source_video_url == norm_url))

    def is_video_already_published_or_locked(
        self,
        source_video_id: str,
        source_video_url: Optional[str] = None,
    ) -> bool:
        vid_id = str(source_video_id).strip()
        norm_url = normalize_tiktok_video_url(source_video_url) if source_video_url else None

        with self.session_scope() as session:
            video = session.scalar(select(Video).where(Video.source_video_id == vid_id))
            if video is None and norm_url:
                video = session.scalar(select(Video).where(Video.source_video_url == norm_url))

            if video is not None:
                if video.status in {
                    VideoStatus.PUBLISHED,
                    VideoStatus.PUBLISHING,
                    VideoStatus.ALREADY_SHARED,
                    VideoStatus.SHARED,
                    VideoStatus.NEEDS_MANUAL_REVIEW,
                }:
                    return True
                if video.share_status in {
                    ShareStatus.ALREADY_SHARED,
                    ShareStatus.SHARED,
                    ShareStatus.NEEDS_MANUAL_REVIEW,
                }:
                    return True

            history = session.scalar(
                select(PublishingHistory).where(
                    PublishingHistory.source_video_id == vid_id,
                    PublishingHistory.status.in_(
                        [
                            PublishStatus.PUBLISHED,
                            PublishStatus.SHARED,
                            PublishStatus.ALREADY_SHARED,
                            PublishStatus.PUBLISHING,
                            PublishStatus.UNVERIFIED,
                            PublishStatus.NEEDS_MANUAL_REVIEW,
                        ]
                    ),
                )
            )
            return history is not None

    def register_collected_video(
        self,
        source_video_id: str,
        source_video_url: str,
        caption: Optional[str] = None,
        original_file_path: Optional[str] = None,
        status: str = VideoStatus.COLLECTED,
        share_status: Optional[str] = None,
        verification_status: str = VerificationStatus.UNVERIFIED,
        destination_account: Optional[str] = None,
    ) -> tuple[Video, bool]:
        vid_id = str(source_video_id).strip()
        norm_url = normalize_tiktok_video_url(source_video_url)
        if not vid_id or not norm_url:
            raise ValueError("source_video_id and source_video_url are required.")

        resolved_share_status = share_status or map_video_status_to_share_status(status)
        now = utc_now()

        with self.session_scope() as session:
            existing = session.scalar(select(Video).where(Video.source_video_id == vid_id))
            if existing is None:
                existing = session.scalar(select(Video).where(Video.source_video_url == norm_url))

            if existing is not None:
                if existing.status in {
                    VideoStatus.PUBLISHED,
                    VideoStatus.PUBLISHING,
                    VideoStatus.SHARED,
                    VideoStatus.ALREADY_SHARED,
                    VideoStatus.NEEDS_MANUAL_REVIEW,
                } or existing.share_status in {
                    ShareStatus.SHARED,
                    ShareStatus.ALREADY_SHARED,
                    ShareStatus.NEEDS_MANUAL_REVIEW,
                }:
                    return existing, False

                if caption and not existing.caption:
                    existing.caption = caption
                    existing.content_caption = caption
                if original_file_path:
                    existing.original_file_path = original_file_path
                if status in {
                    VideoStatus.QUEUED,
                    VideoStatus.ELIGIBLE,
                    VideoStatus.PENDING,
                    VideoStatus.NEW,
                } and existing.status in {
                    VideoStatus.COLLECTED,
                    VideoStatus.UNAVAILABLE,
                    VideoStatus.FAILED,
                    VideoStatus.NEW,
                }:
                    existing.status = status
                    existing.share_status = resolved_share_status
                session.flush()
                return existing, False

            video = Video(
                source_video_id=vid_id,
                source_video_url=norm_url,
                caption=caption,
                content_caption=caption,
                original_file_path=original_file_path,
                collected_at=now,
                first_seen_at=now,
                status=status,
                share_status=resolved_share_status,
                verification_status=verification_status,
                destination_account=normalize_username(destination_account) if destination_account else None,
            )
            session.add(video)
            session.flush()
            return video, True

    def mark_video_already_shared_manually(
        self,
        source_video_id: str,
        source_video_url: str,
        destination_account: str,
        caption: Optional[str] = None,
        shared_at: Optional[datetime] = None,
    ) -> Video:
        vid_id = str(source_video_id).strip()
        norm_url = normalize_tiktok_video_url(source_video_url)
        dest_clean = normalize_username(destination_account)
        now = utc_now()

        with self.session_scope() as session:
            video = session.scalar(select(Video).where(Video.source_video_id == vid_id))
            if video is None:
                video = Video(
                    source_video_id=vid_id,
                    source_video_url=norm_url,
                    caption=caption,
                    content_caption=caption,
                    collected_at=now,
                    first_seen_at=now,
                    status=VideoStatus.ALREADY_SHARED,
                    share_status=ShareStatus.ALREADY_SHARED,
                    shared_at=shared_at,
                    share_method="MANUAL_PRE_BOT",
                    destination_account=dest_clean,
                    verification_status=VerificationStatus.VERIFIED,
                )
                session.add(video)
                session.flush()
            else:
                video.status = VideoStatus.ALREADY_SHARED
                video.share_status = ShareStatus.ALREADY_SHARED
                video.share_method = video.share_method or "MANUAL_PRE_BOT"
                video.destination_account = dest_clean
                video.verification_status = VerificationStatus.VERIFIED
                if shared_at and not video.shared_at:
                    video.shared_at = shared_at

            history = session.scalar(
                select(PublishingHistory).where(PublishingHistory.source_video_id == vid_id)
            )
            if history is None:
                history = PublishingHistory(
                    source_video_id=vid_id,
                    source_video_url=norm_url,
                    content_caption=caption or (video.content_caption if video else None),
                    first_seen_at=video.first_seen_at if video else now,
                    destination_account=dest_clean,
                    published_at=shared_at or now,
                    shared_at=shared_at,
                    share_method="MANUAL_PRE_BOT",
                    status=PublishStatus.ALREADY_SHARED,
                    share_status=ShareStatus.ALREADY_SHARED,
                    verification_status=VerificationStatus.VERIFIED,
                    error_message="Terdeteksi sudah pernah dibagikan secara manual sebelum bot berjalan.",
                )
                session.add(history)
            session.flush()
            return video

    def mark_video_needs_manual_review(
        self,
        source_video_id: str,
        source_video_url: str,
        destination_account: str,
        reason: str,
        caption: Optional[str] = None,
    ) -> Video:
        vid_id = str(source_video_id).strip()
        norm_url = normalize_tiktok_video_url(source_video_url)
        dest_clean = normalize_username(destination_account) or "personal_account"
        now = utc_now()

        with self.session_scope() as session:
            video = session.scalar(select(Video).where(Video.source_video_id == vid_id))
            if video is None:
                video = Video(
                    source_video_id=vid_id,
                    source_video_url=norm_url,
                    caption=caption,
                    content_caption=caption,
                    collected_at=now,
                    first_seen_at=now,
                    status=VideoStatus.NEEDS_MANUAL_REVIEW,
                    share_status=ShareStatus.NEEDS_MANUAL_REVIEW,
                    destination_account=dest_clean,
                    verification_status=VerificationStatus.NEEDS_MANUAL_REVIEW,
                )
                session.add(video)
                session.flush()
            else:
                if video.share_status not in {ShareStatus.SHARED, ShareStatus.ALREADY_SHARED}:
                    video.status = VideoStatus.NEEDS_MANUAL_REVIEW
                    video.share_status = ShareStatus.NEEDS_MANUAL_REVIEW
                    video.destination_account = dest_clean
                    video.verification_status = VerificationStatus.NEEDS_MANUAL_REVIEW

            history = session.scalar(
                select(PublishingHistory).where(PublishingHistory.source_video_id == vid_id)
            )
            if history is None:
                history = PublishingHistory(
                    source_video_id=vid_id,
                    source_video_url=norm_url,
                    content_caption=caption or video.content_caption,
                    first_seen_at=video.first_seen_at,
                    destination_account=dest_clean,
                    published_at=now,
                    status=PublishStatus.NEEDS_MANUAL_REVIEW,
                    share_status=ShareStatus.NEEDS_MANUAL_REVIEW,
                    verification_status=VerificationStatus.NEEDS_MANUAL_REVIEW,
                    error_message=reason,
                )
                session.add(history)
            else:
                if history.share_status not in {ShareStatus.SHARED, ShareStatus.ALREADY_SHARED}:
                    history.status = PublishStatus.NEEDS_MANUAL_REVIEW
                    history.share_status = ShareStatus.NEEDS_MANUAL_REVIEW
                    history.verification_status = VerificationStatus.NEEDS_MANUAL_REVIEW
                    history.error_message = reason
            session.flush()
            return video

    def update_video_status(
        self,
        source_video_id: str,
        status: str,
        original_file_path: Optional[str] = None,
        caption: Optional[str] = None,
        share_status: Optional[str] = None,
        verification_status: Optional[str] = None,
    ) -> Optional[Video]:
        vid_id = str(source_video_id).strip()
        with self.session_scope() as session:
            video = session.scalar(select(Video).where(Video.source_video_id == vid_id))
            if video is None:
                return None
            video.status = status
            video.share_status = share_status or map_video_status_to_share_status(status)
            if verification_status is not None:
                video.verification_status = verification_status
            if original_file_path is not None:
                video.original_file_path = original_file_path
            if caption is not None:
                video.caption = caption
                video.content_caption = caption
            session.flush()
            return video

    def list_collected_videos(self, limit: int = 100) -> list[Video]:
        with self.session_scope() as session:
            stmt = select(Video).order_by(Video.collected_at.desc(), Video.id.desc()).limit(limit)
            return list(session.scalars(stmt).all())

    def list_publishing_queue(self) -> list[Video]:
        with self.session_scope() as session:
            locked_subq = select(PublishingHistory.source_video_id).where(
                PublishingHistory.status.in_(
                    [
                        PublishStatus.PUBLISHED,
                        PublishStatus.SHARED,
                        PublishStatus.ALREADY_SHARED,
                        PublishStatus.PUBLISHING,
                        PublishStatus.UNVERIFIED,
                        PublishStatus.NEEDS_MANUAL_REVIEW,
                    ]
                )
            )
            stmt = (
                select(Video)
                .where(
                    Video.status.in_(
                        [
                            VideoStatus.QUEUED,
                            VideoStatus.ELIGIBLE,
                            VideoStatus.NEW,
                            VideoStatus.PENDING,
                        ]
                    ),
                    Video.share_status.in_([ShareStatus.NEW, ShareStatus.PENDING]),
                    Video.source_video_id.notin_(locked_subq),
                )
                .order_by(Video.collected_at.asc(), Video.id.asc())
            )
            return list(session.scalars(stmt).all())

    def get_next_eligible_video(self) -> Optional[Video]:
        queue = self.list_publishing_queue()
        return queue[0] if queue else None

    def count_publications_for_day(
        self,
        tz_name: str = "Asia/Jakarta",
        reference_time: Optional[datetime] = None,
    ) -> int:
        tz = ZoneInfo(tz_name)
        now_local = (reference_time or utc_now()).astimezone(tz)
        today_str = now_local.strftime("%Y-%m-%d")
        start_of_day_local = datetime.combine(now_local.date(), time.min, tzinfo=tz)
        end_of_day_local = datetime.combine(now_local.date(), time.max, tzinfo=tz)

        start_utc = start_of_day_local.astimezone(timezone.utc)
        end_utc = end_of_day_local.astimezone(timezone.utc)

        with self.session_scope() as session:
            sched = session.scalar(
                select(DailySchedule).where(
                    DailySchedule.share_date == today_str,
                    DailySchedule.share_status == ShareStatus.SHARED,
                )
            )
            records: Sequence[PublishingHistory] = session.scalars(
                select(PublishingHistory).where(
                    PublishingHistory.status.in_(
                        [
                            PublishStatus.PUBLISHED,
                            PublishStatus.SHARED,
                            PublishStatus.PUBLISHING,
                            PublishStatus.UNVERIFIED,
                        ]
                    )
                )
            ).all()

            count = 0
            for rec in records:
                if rec.share_method == "MANUAL_PRE_BOT":
                    continue
                if rec.share_date == today_str:
                    count += 1
                    continue
                pub_dt = rec.shared_at or rec.published_at
                if pub_dt is not None:
                    if pub_dt.tzinfo is None:
                        pub_dt = pub_dt.replace(tzinfo=timezone.utc)
                    if start_utc <= pub_dt <= end_utc:
                        count += 1

            if count == 0 and sched is not None:
                return 1
            return count

    def has_shared_today(
        self,
        tz_name: str = "Asia/Jakarta",
        reference_time: Optional[datetime] = None,
        daily_limit: int = 1,
    ) -> bool:
        return self.count_publications_for_day(tz_name=tz_name, reference_time=reference_time) >= daily_limit

    def acquire_publication_lock(
        self,
        source_video_id: str,
        destination_account: str,
        source_username: Optional[str] = None,
        share_method: Optional[str] = None,
        scheduled_share_at: Optional[datetime] = None,
        share_date: Optional[str] = None,
    ) -> PublishingHistory:
        vid_id = str(source_video_id).strip()
        dest_clean = normalize_username(destination_account)
        if not dest_clean or dest_clean.upper() == SOURCE_ACCOUNT:
            raise ValueError(
                "Invalid destination_account: Destination must always be the PERSONAL account."
            )
        if source_username and dest_clean.lower() == normalize_username(source_username).lower():
            raise ValueError(
                f"Account role safety error: Destination username '@{dest_clean}' matches "
                "the SOURCE username. Publishing back to the source account is forbidden."
            )

        now = utc_now()
        resolved_date = share_date or self.get_wib_date_str()

        with self.session_scope() as session:
            video = session.scalar(select(Video).where(Video.source_video_id == vid_id))
            if video is None:
                raise ValueError(f"Source video '{vid_id}' does not exist in the database.")

            if video.status in {
                VideoStatus.PUBLISHED,
                VideoStatus.SHARED,
                VideoStatus.ALREADY_SHARED,
                VideoStatus.NEEDS_MANUAL_REVIEW,
            } or video.share_status in {
                ShareStatus.SHARED,
                ShareStatus.ALREADY_SHARED,
                ShareStatus.NEEDS_MANUAL_REVIEW,
            }:
                raise DuplicatePublicationError(
                    f"Video '{vid_id}' cannot be shared (status={video.status}, share_status={video.share_status})."
                )

            existing = session.scalar(
                select(PublishingHistory).where(PublishingHistory.source_video_id == vid_id)
            )
            if existing is not None:
                if existing.status in {
                    PublishStatus.PUBLISHED,
                    PublishStatus.SHARED,
                    PublishStatus.ALREADY_SHARED,
                    PublishStatus.PUBLISHING,
                    PublishStatus.UNVERIFIED,
                    PublishStatus.NEEDS_MANUAL_REVIEW,
                }:
                    raise DuplicatePublicationError(
                        f"Video '{vid_id}' already has a history record with status "
                        f"'{existing.status}'. Refusing to share again to prevent duplicates."
                    )
                existing.destination_account = dest_clean
                existing.published_at = now
                existing.scheduled_share_at = scheduled_share_at
                existing.share_date = resolved_date
                existing.share_method = share_method
                existing.status = PublishStatus.PUBLISHING
                existing.share_status = ShareStatus.PENDING
                existing.verification_status = VerificationStatus.UNVERIFIED
                existing.error_message = None

                video.status = VideoStatus.PUBLISHING
                video.share_status = ShareStatus.PENDING
                video.destination_account = dest_clean
                video.share_method = share_method
                video.scheduled_share_at = scheduled_share_at
                video.share_date = resolved_date
                session.flush()
                return existing

            video.status = VideoStatus.PUBLISHING
            video.share_status = ShareStatus.PENDING
            video.destination_account = dest_clean
            video.share_method = share_method
            video.scheduled_share_at = scheduled_share_at
            video.share_date = resolved_date

            history = PublishingHistory(
                source_video_id=vid_id,
                source_video_url=video.source_video_url,
                content_caption=video.content_caption or video.caption,
                first_seen_at=video.first_seen_at or video.collected_at,
                destination_account=dest_clean,
                published_at=now,
                scheduled_share_at=scheduled_share_at,
                share_date=resolved_date,
                share_method=share_method,
                destination_post_url=None,
                status=PublishStatus.PUBLISHING,
                share_status=ShareStatus.PENDING,
                verification_status=VerificationStatus.UNVERIFIED,
                error_message=None,
            )
            session.add(history)
            try:
                session.flush()
            except IntegrityError as exc:
                raise DuplicatePublicationError(
                    f"Database constraint prevented duplicate share for video '{vid_id}'."
                ) from exc
            return history

    def record_publication_result(
        self,
        source_video_id: str,
        destination_account: str,
        status: str,
        destination_post_url: Optional[str] = None,
        error_message: Optional[str] = None,
        share_method: Optional[str] = None,
        scheduled_share_at: Optional[datetime] = None,
        share_date: Optional[str] = None,
        reference_time: Optional[datetime] = None,
    ) -> PublishingHistory:
        vid_id = str(source_video_id).strip()
        dest_clean = normalize_username(destination_account)
        if not dest_clean or dest_clean.upper() == SOURCE_ACCOUNT:
            raise ValueError("Destination account must be the PERSONAL TikTok account.")

        now = reference_time or utc_now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        resolved_date = share_date or self.get_wib_date_str(reference_time=now)

        is_success = status in {PublishStatus.PUBLISHED, PublishStatus.SHARED}
        if is_success:
            resolved_share_status = ShareStatus.SHARED
            resolved_verify_status = VerificationStatus.VERIFIED
        elif status in {PublishStatus.UNVERIFIED, PublishStatus.NEEDS_MANUAL_REVIEW}:
            resolved_share_status = ShareStatus.NEEDS_MANUAL_REVIEW
            resolved_verify_status = VerificationStatus.NEEDS_MANUAL_REVIEW
        elif status == PublishStatus.ALREADY_SHARED:
            resolved_share_status = ShareStatus.ALREADY_SHARED
            resolved_verify_status = VerificationStatus.VERIFIED
        elif status == PublishStatus.VERIFICATION_REQUIRED:
            resolved_share_status = ShareStatus.PENDING
            resolved_verify_status = VerificationStatus.UNVERIFIED
        else:
            resolved_share_status = ShareStatus.FAILED
            resolved_verify_status = VerificationStatus.VERIFICATION_FAILED

        with self.session_scope() as session:
            video = session.scalar(select(Video).where(Video.source_video_id == vid_id))
            history = session.scalar(
                select(PublishingHistory).where(PublishingHistory.source_video_id == vid_id)
            )

            if (
                history is not None
                and history.status in {PublishStatus.PUBLISHED, PublishStatus.SHARED}
                and is_success
            ):
                raise DuplicatePublicationError(
                    f"Video '{vid_id}' has already been recorded as PUBLISHED/SHARED."
                )

            if history is None:
                history = PublishingHistory(
                    source_video_id=vid_id,
                    source_video_url=video.source_video_url if video else None,
                    content_caption=(video.content_caption or video.caption) if video else None,
                    first_seen_at=(video.first_seen_at or video.collected_at) if video else now,
                    destination_account=dest_clean,
                    published_at=now,
                    shared_at=now if is_success else None,
                    scheduled_share_at=scheduled_share_at,
                    share_date=resolved_date if is_success else None,
                    share_method=share_method,
                    destination_post_url=destination_post_url,
                    status=status,
                    share_status=resolved_share_status,
                    verification_status=resolved_verify_status,
                    error_message=error_message,
                )
                session.add(history)
            else:
                history.destination_account = dest_clean
                history.published_at = now
                if is_success:
                    history.shared_at = now
                    history.share_date = resolved_date
                if scheduled_share_at is not None:
                    history.scheduled_share_at = scheduled_share_at
                if share_method is not None:
                    history.share_method = share_method
                history.destination_post_url = destination_post_url
                history.status = status
                history.share_status = resolved_share_status
                history.verification_status = resolved_verify_status
                history.error_message = error_message

            if video is not None:
                video.destination_account = dest_clean
                if share_method is not None:
                    video.share_method = share_method
                if scheduled_share_at is not None:
                    video.scheduled_share_at = scheduled_share_at
                video.share_status = resolved_share_status
                video.verification_status = resolved_verify_status

                if is_success:
                    video.status = VideoStatus.PUBLISHED
                    video.shared_at = now
                    video.share_date = resolved_date
                elif status == PublishStatus.ALREADY_SHARED:
                    video.status = VideoStatus.ALREADY_SHARED
                elif status == PublishStatus.NEEDS_MANUAL_REVIEW:
                    video.status = VideoStatus.NEEDS_MANUAL_REVIEW
                elif status == PublishStatus.UNVERIFIED:
                    video.status = VideoStatus.FAILED
                elif status == PublishStatus.VERIFICATION_REQUIRED:
                    video.status = VideoStatus.QUEUED
                else:
                    video.status = VideoStatus.FAILED

            if is_success:
                sched = session.scalar(
                    select(DailySchedule).where(DailySchedule.share_date == resolved_date)
                )
                if sched is not None:
                    sched.share_status = ShareStatus.SHARED
                    sched.source_video_id = vid_id
                    sched.shared_at = now

            session.flush()
            return history

    def list_publishing_history(self, limit: int = 100) -> list[PublishingHistory]:
        with self.session_scope() as session:
            stmt = (
                select(PublishingHistory)
                .order_by(PublishingHistory.published_at.desc(), PublishingHistory.id.desc())
                .limit(limit)
            )
            return list(session.scalars(stmt).all())
