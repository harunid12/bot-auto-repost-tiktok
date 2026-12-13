from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class AccountStatus:
    DISCONNECTED = "DISCONNECTED"
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    VERIFICATION_REQUIRED = "VERIFICATION_REQUIRED"
    ERROR = "ERROR"


class ShareStatus:
    NEW = "NEW"
    ALREADY_SHARED = "ALREADY_SHARED"
    PENDING = "PENDING"
    SHARED = "SHARED"
    FAILED = "FAILED"
    NEEDS_MANUAL_REVIEW = "NEEDS_MANUAL_REVIEW"


class VerificationStatus:
    UNVERIFIED = "UNVERIFIED"
    VERIFIED = "VERIFIED"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"
    NEEDS_MANUAL_REVIEW = "NEEDS_MANUAL_REVIEW"


class VideoStatus:
    COLLECTED = "COLLECTED"
    ELIGIBLE = "ELIGIBLE"
    QUEUED = "QUEUED"
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"
    UNAVAILABLE = "UNAVAILABLE"
    INVALID = "INVALID"
    FAILED = "FAILED"

    NEW = ShareStatus.NEW
    ALREADY_SHARED = ShareStatus.ALREADY_SHARED
    PENDING = ShareStatus.PENDING
    SHARED = ShareStatus.SHARED
    NEEDS_MANUAL_REVIEW = ShareStatus.NEEDS_MANUAL_REVIEW


class PublishStatus:
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"
    SHARED = "SHARED"
    ALREADY_SHARED = "ALREADY_SHARED"
    UNVERIFIED = "UNVERIFIED"
    VERIFICATION_REQUIRED = "VERIFICATION_REQUIRED"
    NEEDS_MANUAL_REVIEW = "NEEDS_MANUAL_REVIEW"
    FAILED = "FAILED"


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        UniqueConstraint("account_type", name="uq_accounts_account_type"),
        CheckConstraint(
            "account_type IN ('SOURCE', 'PERSONAL')",
            name="ck_accounts_valid_account_type",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_type: Mapped[str] = mapped_column(String(32), nullable=False)
    username: Mapped[str] = mapped_column(String(128), nullable=False)
    browser_profile: Mapped[str] = mapped_column(String(512), nullable=False)
    session_status: Mapped[str] = mapped_column(
        String(64), nullable=False, default=AccountStatus.DISCONNECTED
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )

    def __repr__(self) -> str:
        return (
            f"<Account(id={self.id}, type='{self.account_type}', "
            f"username='@{self.username}', status='{self.session_status}')>"
        )


class Video(Base):
    __tablename__ = "videos"
    __table_args__ = (
        UniqueConstraint("source_video_id", name="uq_videos_source_video_id"),
        UniqueConstraint("source_video_url", name="uq_videos_source_video_url"),
        CheckConstraint(
            "status IN ('COLLECTED', 'ELIGIBLE', 'QUEUED', 'PUBLISHING', "
            "'PUBLISHED', 'UNAVAILABLE', 'INVALID', 'FAILED', "
            "'NEW', 'ALREADY_SHARED', 'PENDING', 'SHARED', 'NEEDS_MANUAL_REVIEW')",
            name="ck_videos_valid_status",
        ),
        CheckConstraint(
            "share_status IN ('NEW', 'ALREADY_SHARED', 'PENDING', 'SHARED', "
            "'FAILED', 'NEEDS_MANUAL_REVIEW')",
            name="ck_videos_valid_share_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_video_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    source_video_url: Mapped[str] = mapped_column(String(1024), nullable=False)

    caption: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    content_caption: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    original_file_path: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)

    collected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )

    status: Mapped[str] = mapped_column(
        String(64), nullable=False, default=VideoStatus.COLLECTED
    )
    share_status: Mapped[str] = mapped_column(
        String(64), nullable=False, default=ShareStatus.NEW, index=True
    )

    shared_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    share_method: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    destination_account: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    verification_status: Mapped[str] = mapped_column(
        String(64), nullable=False, default=VerificationStatus.UNVERIFIED
    )
    scheduled_share_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    share_date: Mapped[Optional[str]] = mapped_column(String(16), nullable=True, index=True)

    def __repr__(self) -> str:
        return (
            f"<Video(id={self.id}, source_video_id='{self.source_video_id}', "
            f"status='{self.status}', share_status='{self.share_status}')>"
        )


class PublishingHistory(Base):
    __tablename__ = "publishing_history"
    __table_args__ = (
        UniqueConstraint(
            "source_video_id",
            name="uq_publishing_history_source_video_id",
        ),
        CheckConstraint(
            "length(trim(destination_account)) > 0",
            name="ck_publishing_history_non_empty_destination",
        ),
        CheckConstraint(
            "upper(trim(destination_account)) != 'SOURCE'",
            name="ck_publishing_history_never_source_role",
        ),
        Index("ix_publishing_history_published_at", "published_at"),
        Index("ix_publishing_history_share_date", "share_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_video_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("videos.source_video_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    source_video_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    content_caption: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    first_seen_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    destination_account: Mapped[str] = mapped_column(String(128), nullable=False)

    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    shared_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    scheduled_share_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    share_date: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    share_method: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    destination_post_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    status: Mapped[str] = mapped_column(String(64), nullable=False)
    share_status: Mapped[str] = mapped_column(
        String(64), nullable=False, default=ShareStatus.PENDING
    )
    verification_status: Mapped[str] = mapped_column(
        String(64), nullable=False, default=VerificationStatus.UNVERIFIED
    )
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        return (
            f"<PublishingHistory(id={self.id}, source_video_id='{self.source_video_id}', "
            f"destination='@{self.destination_account}', status='{self.status}', "
            f"share_status='{self.share_status}')>"
        )


class DailySchedule(Base):
    __tablename__ = "daily_schedules"
    __table_args__ = (
        UniqueConstraint("share_date", name="uq_daily_schedules_share_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    share_date: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Jakarta")
    window_start: Mapped[str] = mapped_column(String(16), nullable=False, default="08:00")
    window_end: Mapped[str] = mapped_column(String(16), nullable=False, default="20:00")
    scheduled_share_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    share_status: Mapped[str] = mapped_column(
        String(64), nullable=False, default=ShareStatus.PENDING
    )
    source_video_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    shared_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )

    def __repr__(self) -> str:
        return (
            f"<DailySchedule(share_date='{self.share_date}', "
            f"scheduled_share_at='{self.scheduled_share_at}', status='{self.share_status}')>"
        )
