from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from playwright.sync_api import BrowserContext, Page

from account_manager import AccountManager
from browser_manager import (
    TIKTOK_BASE_URL,
    TIKTOK_CREATOR_FALLBACK_URL,
    TIKTOK_UPLOAD_URL,
    BrowserManager,
    BrowserSessionError,
)
from config import (
    DESTINATION_ACCOUNT,
    PERSONAL_ACCOUNT,
    SOURCE_ACCOUNT,
    BotConfig,
    ShareModeNotConfirmedError,
    extract_video_id_from_url,
    normalize_tiktok_video_url,
    normalize_username,
    setup_logging,
    validate_account_roles,
)
from database import DatabaseManager, DuplicatePublicationError
from models import PublishStatus, ShareStatus, VerificationStatus, Video, VideoStatus
from services.video_manager import VideoManager

logger = setup_logging()


@dataclass
class PersonalHistoryScanResult:
    verifiable: bool
    shared_video_ids: set[str] = field(default_factory=set)
    shared_normalized_urls: set[str] = field(default_factory=set)
    reason: Optional[str] = None


@dataclass
class PublishOutcome:
    success: bool
    source_video_id: str
    destination_account: str
    status: str
    share_status: str = ShareStatus.FAILED
    verification_status: str = VerificationStatus.UNVERIFIED
    share_method: Optional[str] = None
    destination_post_url: Optional[str] = None
    error_message: Optional[str] = None


class DestinationPublisher:
    DESTINATION_ROLE = PERSONAL_ACCOUNT

    def __init__(
        self,
        config: BotConfig,
        db: DatabaseManager,
        browser_manager: BrowserManager,
        account_manager: AccountManager,
        video_manager: VideoManager,
    ) -> None:
        validate_account_roles(SOURCE_ACCOUNT, DESTINATION_ACCOUNT)
        self.config = config
        self.db = db
        self.browser_manager = browser_manager
        self.account_manager = account_manager
        self.video_manager = video_manager

    def get_personal_username(self) -> str:
        pers_acct = self.db.get_account(PERSONAL_ACCOUNT)
        src_acct = self.db.get_account(SOURCE_ACCOUNT)

        pers_username = (
            pers_acct.username
            if (pers_acct and pers_acct.username)
            else self.config.personal_username
        )
        src_username = (
            src_acct.username
            if (src_acct and src_acct.username)
            else self.config.source_username
        )

        clean_pers = normalize_username(pers_username)
        clean_src = normalize_username(src_username)

        if not clean_pers or clean_pers.upper() == SOURCE_ACCOUNT:
            raise ValueError("PERSONAL destination account username is not configured.")

        if clean_src and clean_pers.lower() == clean_src.lower():
            raise ValueError(
                f"Account role safety error: PERSONAL destination '@{clean_pers}' matches "
                f"SOURCE '@{clean_src}'. Never publish back to the source account."
            )
        return clean_pers

    def inspect_personal_account_history(
        self,
        candidate_videos: Optional[list[Video]] = None,
        headless: Optional[bool] = None,
    ) -> PersonalHistoryScanResult:
        personal_username = self.get_personal_username()
        use_headless = self.config.headless_publish if headless is None else headless
        profile_dir = str(self.browser_manager.get_profile_dir(PERSONAL_ACCOUNT))

        try:
            with self.browser_manager.persistent_context(
                account_type=PERSONAL_ACCOUNT,
                headless=use_headless,
            ) as (context, page):
                return self.inspect_personal_history_in_context(
                    context=context,
                    page=page,
                    personal_username=personal_username,
                    profile_dir=profile_dir,
                    candidate_videos=candidate_videos,
                )
        except BrowserSessionError as exc:
            return PersonalHistoryScanResult(
                verifiable=False,
                reason=f"Gagal mengakses browser akun pribadi untuk memeriksa riwayat: {exc}",
            )
        except Exception as exc:
            return PersonalHistoryScanResult(
                verifiable=False,
                reason=f"Tidak dapat memverifikasi riwayat akun pribadi: {exc}",
            )

    def inspect_personal_history_in_context(
        self,
        context: BrowserContext,
        page: Page,
        personal_username: str,
        profile_dir: str,
        candidate_videos: Optional[list[Video]] = None,
    ) -> PersonalHistoryScanResult:
        session_check = self.account_manager.verify_session_in_context(
            account_type=PERSONAL_ACCOUNT,
            username=personal_username,
            profile_dir=profile_dir,
            context=context,
            page=page,
        )
        if not session_check.is_authenticated:
            return PersonalHistoryScanResult(
                verifiable=False,
                reason=(
                    f"Sesi akun pribadi '@{personal_username}' tidak aktif ({session_check.status}): "
                    f"{session_check.reason}"
                ),
            )

        profile_url = f"{TIKTOK_BASE_URL}/@{personal_username}"
        page.goto(profile_url, wait_until="domcontentloaded")
        page.wait_for_timeout(1200)

        challenge = self.browser_manager.detect_security_challenge(page)
        if challenge:
            return PersonalHistoryScanResult(
                verifiable=False,
                reason=f"TikTok meminta verifikasi keamanan saat memeriksa riwayat akun pribadi: {challenge}",
            )

        unverifiable_marker = page.locator(
            "[data-e2e='history-unverifiable'], div:has-text('Something went wrong'), "
            "div:has-text('Couldn\\'t load')"
        )
        if unverifiable_marker.count() > 0 and unverifiable_marker.first.is_visible():
            return PersonalHistoryScanResult(
                verifiable=False,
                reason="Halaman riwayat/profil akun pribadi gagal dimuat oleh TikTok.",
            )

        shared_ids: set[str] = set()
        shared_urls: set[str] = set()

        self._collect_history_identifiers_from_page(page, shared_ids, shared_urls)

        repost_tab = page.locator(
            "[data-e2e='repost-tab'], p:has-text('Reposts'), span:has-text('Reposts')"
        )
        if repost_tab.count() > 0 and repost_tab.first.is_visible():
            try:
                try:
                    page.evaluate(
                        """() => {
                            const tab = document.querySelector("[data-e2e='repost-tab']");
                            if (tab) tab.click();
                        }"""
                    )
                except Exception:
                    repost_tab.first.click()
                page.wait_for_timeout(2500)
                for _ in range(6):
                    before_cnt = len(shared_ids)
                    self._collect_history_identifiers_from_page(page, shared_ids, shared_urls)
                    if len(shared_ids) == before_cnt:
                        break
                    try:
                        page.evaluate("() => window.scrollBy(0, 1400)")
                        page.wait_for_timeout(1200)
                    except Exception:
                        break
            except Exception:
                pass

        if candidate_videos:
            for cand in candidate_videos:
                norm_url = normalize_tiktok_video_url(cand.source_video_url)
                if cand.source_video_id in shared_ids or norm_url in shared_urls:
                    self.db.mark_video_already_shared_manually(
                        source_video_id=cand.source_video_id,
                        source_video_url=norm_url,
                        destination_account=personal_username,
                        caption=cand.content_caption or cand.caption,
                    )

        return PersonalHistoryScanResult(
            verifiable=True,
            shared_video_ids=shared_ids,
            shared_normalized_urls=shared_urls,
            reason="Riwayat akun pribadi berhasil diverifikasi.",
        )

    def _collect_history_identifiers_from_page(
        self,
        page: Page,
        shared_ids: set[str],
        shared_urls: set[str],
    ) -> None:
        script_loc = page.locator(
            "script#__UNIVERSAL_DATA_FOR_REHYDRATION__, script#SIGI_STATE"
        )
        if script_loc.count() > 0:
            try:
                raw_json = script_loc.first.inner_text()
                data = json.loads(raw_json)
                for obj in self._walk_json_objects(data):
                    for key in ("id", "itemId", "source_video_id", "repostItemId", "originalItemId"):
                        val = str(obj.get(key) or "").strip()
                        if val.isdigit():
                            shared_ids.add(val)
                    for url_key in ("shareUrl", "source_video_url", "canonicalUrl", "webVideoUrl"):
                        u_val = str(obj.get(url_key) or "").strip()
                        if "/video/" in u_val:
                            norm = normalize_tiktok_video_url(u_val)
                            shared_urls.add(norm)
                            vid = extract_video_id_from_url(norm)
                            if vid:
                                shared_ids.add(vid)
            except Exception:
                pass

        anchors = page.locator(
            "[data-e2e='user-repost-item'] a[href*='/video/'], "
            "[data-e2e='user-post-item'] a[href*='/video/'], "
            "a[href*='/video/']"
        )
        count = anchors.count()
        for i in range(count):
            anchor = anchors.nth(i)
            href = anchor.get_attribute("href") or ""
            if href.startswith("/"):
                href = f"{TIKTOK_BASE_URL}{href}"
            if "/video/" in href:
                norm = normalize_tiktok_video_url(href)
                shared_urls.add(norm)
                vid = extract_video_id_from_url(norm)
                if vid:
                    shared_ids.add(vid)

            src_id_attr = anchor.get_attribute("data-source-video-id")
            if src_id_attr and src_id_attr.strip():
                shared_ids.add(src_id_attr.strip())

    def _walk_json_objects(self, node: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        if isinstance(node, dict):
            found.append(node)
            for val in node.values():
                found.extend(self._walk_json_objects(val))
        elif isinstance(node, list):
            for elem in node:
                found.extend(self._walk_json_objects(elem))
        return found

    def is_video_already_reposted_on_page(self, page: Page, source_video_id: str) -> bool:
        repost_link = page.locator("[data-e2e='video-share-repost']")
        if repost_link.count() > 0:
            aria_val = (repost_link.first.get_attribute("aria-label") or "").strip().lower()
            if "remove repost" in aria_val or "hapus posting ulang" in aria_val:
                return True

        already_reposted_selectors = [
            "[data-e2e='repost-remove']",
            "[data-e2e='repost-active']",
            "div:has-text('Remove repost')",
            "span:has-text('Reposted')",
        ]
        for sel in already_reposted_selectors:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                return True
        return False

    def publish_next_eligible_video(
        self,
        headless: Optional[bool] = None,
    ) -> Optional[PublishOutcome]:
        next_video = self.db.get_next_eligible_video()
        if next_video is None:
            logger.info("No eligible video available in the publishing queue.")
            return None
        return self.publish_video(next_video, headless=headless)

    def publish_video(
        self,
        video: Video,
        headless: Optional[bool] = None,
        verify_history_in_browser: bool = True,
        scheduled_share_at: Optional[datetime] = None,
        share_date: Optional[str] = None,
        reference_time: Optional[datetime] = None,
    ) -> PublishOutcome:
        validate_account_roles(SOURCE_ACCOUNT, self.DESTINATION_ROLE)

        if not self.config.is_share_mode_confirmed:
            raise ShareModeNotConfirmedError(
                "SHARE_MODE belum dikonfirmasi (saat ini 'UNSET'). "
                "Silakan pilih SHARE_MODE ('REPOST' atau 'REUPLOAD') melalui menu Settings atau konfirmasi terminal sebelum membagikan konten."
            )

        share_mode = self.config.share_mode
        vid_id = video.source_video_id
        norm_url = normalize_tiktok_video_url(video.source_video_url)
        personal_username = self.get_personal_username()
        source_username = normalize_username(self.config.source_username)

        if self.db.is_video_already_published_or_locked(vid_id, norm_url):
            msg = (
                f"Refusing to share video '{vid_id}': already shared (`SHARED`/`ALREADY_SHARED`) "
                "or locked (`NEEDS_MANUAL_REVIEW`/`UNVERIFIED`)."
            )
            logger.warning(msg)
            raise DuplicatePublicationError(msg)

        validation = None
        if share_mode == "REUPLOAD":
            validation = self.video_manager.validate_video_file(video.original_file_path)
            if not validation.is_valid or validation.file_path is None:
                err = f"Invalid or missing video file for '{vid_id}': {validation.reason}"
                logger.error(err)
                self.db.update_video_status(
                    vid_id,
                    VideoStatus.INVALID,
                    share_status=ShareStatus.FAILED,
                    verification_status=VerificationStatus.VERIFICATION_FAILED,
                )
                return PublishOutcome(
                    success=False,
                    source_video_id=vid_id,
                    destination_account=personal_username,
                    status=PublishStatus.FAILED,
                    share_status=ShareStatus.FAILED,
                    verification_status=VerificationStatus.VERIFICATION_FAILED,
                    share_method=share_mode,
                    error_message=err,
                )

        use_headless = self.config.headless_publish if headless is None else headless
        profile_dir = str(self.browser_manager.get_profile_dir(PERSONAL_ACCOUNT))
        submitted_share_action = False

        try:
            with self.browser_manager.persistent_context(
                account_type=PERSONAL_ACCOUNT,
                headless=use_headless,
            ) as (context, page):
                if verify_history_in_browser:
                    hist_scan = self.inspect_personal_history_in_context(
                        context=context,
                        page=page,
                        personal_username=personal_username,
                        profile_dir=profile_dir,
                        candidate_videos=[video],
                    )
                    if not hist_scan.verifiable:
                        reason = (
                            hist_scan.reason
                            or "Riwayat akun pribadi tidak dapat diverifikasi."
                        )
                        logger.warning(
                            "Marking video %s as NEEDS_MANUAL_REVIEW: %s",
                            vid_id,
                            reason,
                        )
                        self.db.mark_video_needs_manual_review(
                            source_video_id=vid_id,
                            source_video_url=norm_url,
                            destination_account=personal_username,
                            reason=reason,
                            caption=video.content_caption or video.caption,
                        )
                        return PublishOutcome(
                            success=False,
                            source_video_id=vid_id,
                            destination_account=personal_username,
                            status=PublishStatus.NEEDS_MANUAL_REVIEW,
                            share_status=ShareStatus.NEEDS_MANUAL_REVIEW,
                            verification_status=VerificationStatus.NEEDS_MANUAL_REVIEW,
                            share_method=share_mode,
                            error_message=reason,
                        )

                    if (
                        vid_id in hist_scan.shared_video_ids
                        or norm_url in hist_scan.shared_normalized_urls
                    ):
                        msg = (
                            f"Video {vid_id} terdeteksi sudah pernah dibagikan secara manual "
                            f"di akun pribadi @{personal_username} sebelum bot berjalan."
                        )
                        logger.info(msg)
                        self.db.mark_video_already_shared_manually(
                            source_video_id=vid_id,
                            source_video_url=norm_url,
                            destination_account=personal_username,
                            caption=video.content_caption or video.caption,
                        )
                        return PublishOutcome(
                            success=False,
                            source_video_id=vid_id,
                            destination_account=personal_username,
                            status=PublishStatus.ALREADY_SHARED,
                            share_status=ShareStatus.ALREADY_SHARED,
                            verification_status=VerificationStatus.VERIFIED,
                            share_method="MANUAL_PRE_BOT",
                            error_message=msg,
                        )
                else:
                    session_check = self.account_manager.verify_session_in_context(
                        account_type=PERSONAL_ACCOUNT,
                        username=personal_username,
                        profile_dir=profile_dir,
                        context=context,
                        page=page,
                    )
                    if not session_check.is_authenticated:
                        status = (
                            PublishStatus.VERIFICATION_REQUIRED
                            if session_check.requires_verification
                            else PublishStatus.FAILED
                        )
                        err = (
                            f"PERSONAL account '@{personal_username}' session is not active "
                            f"({session_check.status}): {session_check.reason}"
                        )
                        self.db.record_publication_result(
                            source_video_id=vid_id,
                            destination_account=personal_username,
                            status=status,
                            error_message=err,
                            share_method=share_mode,
                            scheduled_share_at=scheduled_share_at,
                            share_date=share_date,
                            reference_time=reference_time,
                        )
                        return PublishOutcome(
                            success=False,
                            source_video_id=vid_id,
                            destination_account=personal_username,
                            status=status,
                            share_status=ShareStatus.FAILED,
                            verification_status=VerificationStatus.VERIFICATION_FAILED,
                            share_method=share_mode,
                            error_message=err,
                        )

                self.db.acquire_publication_lock(
                    source_video_id=vid_id,
                    destination_account=personal_username,
                    source_username=source_username,
                    share_method=share_mode,
                    scheduled_share_at=scheduled_share_at,
                    share_date=share_date,
                )

                if share_mode == "REPOST":
                    return self._execute_repost_in_context(
                        page=page,
                        video=video,
                        personal_username=personal_username,
                        scheduled_share_at=scheduled_share_at,
                        share_date=share_date,
                        reference_time=reference_time,
                    )

                caption = self.video_manager.prepare_caption(
                    raw_caption=video.content_caption or video.caption,
                    source_video_id=vid_id,
                )
                assert validation is not None and validation.file_path is not None

                page.goto(TIKTOK_UPLOAD_URL, wait_until="domcontentloaded")
                page.wait_for_timeout(2000)

                if self.browser_manager.is_login_prompt_visible(page):
                    err = "TikTok redirected PERSONAL upload page to login; session expired."
                    self.db.record_publication_result(
                        source_video_id=vid_id,
                        destination_account=personal_username,
                        status=PublishStatus.FAILED,
                        error_message=err,
                        share_method=share_mode,
                        scheduled_share_at=scheduled_share_at,
                        share_date=share_date,
                        reference_time=reference_time,
                    )
                    return PublishOutcome(
                        success=False,
                        source_video_id=vid_id,
                        destination_account=personal_username,
                        status=PublishStatus.FAILED,
                        share_status=ShareStatus.FAILED,
                        verification_status=VerificationStatus.VERIFICATION_FAILED,
                        share_method=share_mode,
                        error_message=err,
                    )

                challenge = self.browser_manager.detect_security_challenge(page)
                if challenge:
                    err = f"TikTok requires manual verification on upload page: {challenge}"
                    self.db.record_publication_result(
                        source_video_id=vid_id,
                        destination_account=personal_username,
                        status=PublishStatus.VERIFICATION_REQUIRED,
                        error_message=err,
                        share_method=share_mode,
                        scheduled_share_at=scheduled_share_at,
                        share_date=share_date,
                        reference_time=reference_time,
                    )
                    return PublishOutcome(
                        success=False,
                        source_video_id=vid_id,
                        destination_account=personal_username,
                        status=PublishStatus.VERIFICATION_REQUIRED,
                        share_status=ShareStatus.PENDING,
                        verification_status=VerificationStatus.UNVERIFIED,
                        share_method=share_mode,
                        error_message=err,
                    )

                file_input = self._locate_upload_input(page)
                if file_input is None:
                    page.goto(TIKTOK_CREATOR_FALLBACK_URL, wait_until="domcontentloaded")
                    page.wait_for_timeout(2000)
                    file_input = self._locate_upload_input(page)

                if file_input is None:
                    err = (
                        "Supported TikTok upload file input was not found on the publishing page. "
                        "TikTok may have restricted automated upload access for this session."
                    )
                    self.db.record_publication_result(
                        source_video_id=vid_id,
                        destination_account=personal_username,
                        status=PublishStatus.FAILED,
                        error_message=err,
                        share_method=share_mode,
                        scheduled_share_at=scheduled_share_at,
                        share_date=share_date,
                        reference_time=reference_time,
                    )
                    return PublishOutcome(
                        success=False,
                        source_video_id=vid_id,
                        destination_account=personal_username,
                        status=PublishStatus.FAILED,
                        share_status=ShareStatus.FAILED,
                        verification_status=VerificationStatus.VERIFICATION_FAILED,
                        share_method=share_mode,
                        error_message=err,
                    )

                file_input.set_input_files(str(validation.file_path))
                page.wait_for_timeout(2500)
                self._fill_caption(page, caption)

                pre_post_challenge = self.browser_manager.detect_security_challenge(page)
                if pre_post_challenge:
                    err = f"Manual verification required before posting: {pre_post_challenge}"
                    self.db.record_publication_result(
                        source_video_id=vid_id,
                        destination_account=personal_username,
                        status=PublishStatus.VERIFICATION_REQUIRED,
                        error_message=err,
                        share_method=share_mode,
                        scheduled_share_at=scheduled_share_at,
                        share_date=share_date,
                        reference_time=reference_time,
                    )
                    return PublishOutcome(
                        success=False,
                        source_video_id=vid_id,
                        destination_account=personal_username,
                        status=PublishStatus.VERIFICATION_REQUIRED,
                        share_status=ShareStatus.PENDING,
                        verification_status=VerificationStatus.UNVERIFIED,
                        share_method=share_mode,
                        error_message=err,
                    )

                post_button = self._locate_post_button(page)
                if post_button is None:
                    err = "Post submit button is unavailable or disabled on the upload page."
                    self.db.record_publication_result(
                        source_video_id=vid_id,
                        destination_account=personal_username,
                        status=PublishStatus.FAILED,
                        error_message=err,
                        share_method=share_mode,
                        scheduled_share_at=scheduled_share_at,
                        share_date=share_date,
                        reference_time=reference_time,
                    )
                    return PublishOutcome(
                        success=False,
                        source_video_id=vid_id,
                        destination_account=personal_username,
                        status=PublishStatus.FAILED,
                        share_status=ShareStatus.FAILED,
                        verification_status=VerificationStatus.VERIFICATION_FAILED,
                        share_method=share_mode,
                        error_message=err,
                    )

                post_button.click()
                submitted_share_action = True
                page.wait_for_timeout(3000)

                verified, post_url, verify_reason = self._verify_publication(
                    page=page,
                    personal_username=personal_username,
                )
                if verified:
                    self.db.record_publication_result(
                        source_video_id=vid_id,
                        destination_account=personal_username,
                        status=PublishStatus.PUBLISHED,
                        destination_post_url=post_url,
                        error_message=None,
                        share_method=share_mode,
                        scheduled_share_at=scheduled_share_at,
                        share_date=share_date,
                        reference_time=reference_time,
                    )
                    return PublishOutcome(
                        success=True,
                        source_video_id=vid_id,
                        destination_account=personal_username,
                        status=PublishStatus.PUBLISHED,
                        share_status=ShareStatus.SHARED,
                        verification_status=VerificationStatus.VERIFIED,
                        share_method=share_mode,
                        destination_post_url=post_url,
                    )

                err = (
                    f"Publication verification did not confirm completion ({verify_reason}). "
                    "Marked UNVERIFIED / NEEDS_MANUAL_REVIEW to prevent duplicate retry."
                )
                self.db.record_publication_result(
                    source_video_id=vid_id,
                    destination_account=personal_username,
                    status=PublishStatus.UNVERIFIED,
                    destination_post_url=post_url,
                    error_message=err,
                    share_method=share_mode,
                    scheduled_share_at=scheduled_share_at,
                    share_date=share_date,
                    reference_time=reference_time,
                )
                return PublishOutcome(
                    success=False,
                    source_video_id=vid_id,
                    destination_account=personal_username,
                    status=PublishStatus.UNVERIFIED,
                    share_status=ShareStatus.NEEDS_MANUAL_REVIEW,
                    verification_status=VerificationStatus.NEEDS_MANUAL_REVIEW,
                    share_method=share_mode,
                    destination_post_url=post_url,
                    error_message=err,
                )

        except BrowserSessionError as exc:
            final_status = (
                PublishStatus.UNVERIFIED if submitted_share_action else PublishStatus.FAILED
            )
            err = f"Browser session error during PERSONAL share: {exc}"
            self.db.record_publication_result(
                source_video_id=vid_id,
                destination_account=personal_username,
                status=final_status,
                error_message=err,
                share_method=share_mode,
                scheduled_share_at=scheduled_share_at,
                share_date=share_date,
                reference_time=reference_time,
            )
            return PublishOutcome(
                success=False,
                source_video_id=vid_id,
                destination_account=personal_username,
                status=final_status,
                share_status=(
                    ShareStatus.NEEDS_MANUAL_REVIEW
                    if submitted_share_action
                    else ShareStatus.FAILED
                ),
                verification_status=(
                    VerificationStatus.NEEDS_MANUAL_REVIEW
                    if submitted_share_action
                    else VerificationStatus.VERIFICATION_FAILED
                ),
                share_method=share_mode,
                error_message=err,
            )
        except Exception as exc:
            final_status = (
                PublishStatus.UNVERIFIED if submitted_share_action else PublishStatus.FAILED
            )
            err = f"Unexpected share error: {exc}"
            self.db.record_publication_result(
                source_video_id=vid_id,
                destination_account=personal_username,
                status=final_status,
                error_message=err,
                share_method=share_mode,
                scheduled_share_at=scheduled_share_at,
                share_date=share_date,
                reference_time=reference_time,
            )
            return PublishOutcome(
                success=False,
                source_video_id=vid_id,
                destination_account=personal_username,
                status=final_status,
                share_status=(
                    ShareStatus.NEEDS_MANUAL_REVIEW
                    if submitted_share_action
                    else ShareStatus.FAILED
                ),
                verification_status=(
                    VerificationStatus.NEEDS_MANUAL_REVIEW
                    if submitted_share_action
                    else VerificationStatus.VERIFICATION_FAILED
                ),
                share_method=share_mode,
                error_message=err,
            )

    def _execute_repost_in_context(
        self,
        page: Page,
        video: Video,
        personal_username: str,
        scheduled_share_at: Optional[datetime],
        share_date: Optional[str],
        reference_time: Optional[datetime],
    ) -> PublishOutcome:
        vid_id = video.source_video_id
        norm_url = normalize_tiktok_video_url(video.source_video_url)
        source_username = normalize_username(self.config.source_username)

        opened_modal = False
        if source_username:
            try:
                profile_url = f"{TIKTOK_BASE_URL}/@{source_username}"
                page.goto(profile_url, wait_until="domcontentloaded")
                page.wait_for_timeout(3000)
                card_loc = page.locator(f"a[href*='/video/{vid_id}']")
                if card_loc.count() > 0:
                    try:
                        page.evaluate(
                            f"""() => {{
                                const a = document.querySelector("a[href*='/video/{vid_id}']");
                                if (a) a.click();
                            }}"""
                        )
                        page.wait_for_timeout(3000)
                        opened_modal = True
                    except Exception:
                        pass
            except Exception:
                pass

        if not opened_modal:
            page.goto(norm_url, wait_until="domcontentloaded")
            page.wait_for_timeout(2000)

        challenge = self.browser_manager.detect_security_challenge(page)
        if challenge:
            err = f"TikTok requires manual verification on video page: {challenge}"
            self.db.record_publication_result(
                source_video_id=vid_id,
                destination_account=personal_username,
                status=PublishStatus.NEEDS_MANUAL_REVIEW,
                error_message=err,
                share_method="REPOST",
                scheduled_share_at=scheduled_share_at,
                share_date=share_date,
                reference_time=reference_time,
            )
            return PublishOutcome(
                success=False,
                source_video_id=vid_id,
                destination_account=personal_username,
                status=PublishStatus.NEEDS_MANUAL_REVIEW,
                share_status=ShareStatus.NEEDS_MANUAL_REVIEW,
                verification_status=VerificationStatus.NEEDS_MANUAL_REVIEW,
                share_method="REPOST",
                error_message=err,
            )

        share_grp = page.locator("[data-e2e='browse-share-group'], [data-e2e='share-icon']")
        if share_grp.count() > 0 and share_grp.first.is_visible():
            try:
                share_grp.first.hover()
                page.wait_for_timeout(1000)
            except Exception:
                pass

        if self.is_video_already_reposted_on_page(page, vid_id):
            msg = f"Video {vid_id} sudah berstatus Reposted di akun pribadi @{personal_username}."
            self.db.mark_video_already_shared_manually(
                source_video_id=vid_id,
                source_video_url=norm_url,
                destination_account=personal_username,
                caption=video.content_caption or video.caption,
            )
            return PublishOutcome(
                success=False,
                source_video_id=vid_id,
                destination_account=personal_username,
                status=PublishStatus.ALREADY_SHARED,
                share_status=ShareStatus.ALREADY_SHARED,
                verification_status=VerificationStatus.VERIFIED,
                share_method="MANUAL_PRE_BOT",
                error_message=msg,
            )

        repost_selectors = [
            "[data-e2e='video-share-repost']",
            "[data-e2e='share-repost']",
            "a[aria-label='Repost']",
            "button:has-text('Repost')",
        ]
        repost_btn = None
        for sel in repost_selectors:
            loc = page.locator(sel)
            if loc.count() > 0:
                repost_btn = loc.first
                break

        if repost_btn is None:
            err = "Tombol native Repost tidak ditemukan atau tidak tersedia pada halaman video."
            self.db.record_publication_result(
                source_video_id=vid_id,
                destination_account=personal_username,
                status=PublishStatus.FAILED,
                error_message=err,
                share_method="REPOST",
                scheduled_share_at=scheduled_share_at,
                share_date=share_date,
                reference_time=reference_time,
            )
            return PublishOutcome(
                success=False,
                source_video_id=vid_id,
                destination_account=personal_username,
                status=PublishStatus.FAILED,
                share_status=ShareStatus.FAILED,
                verification_status=VerificationStatus.VERIFICATION_FAILED,
                share_method="REPOST",
                error_message=err,
            )

        clicked_via_js = False
        if hasattr(page, "evaluate"):
            try:
                page.evaluate(
                    """() => {
                        const el = document.querySelector("[data-e2e='video-share-repost']");
                        if (el) el.click();
                    }"""
                )
                clicked_via_js = True
            except Exception:
                clicked_via_js = False
        if not clicked_via_js:
            repost_btn.click()
        page.wait_for_timeout(3000)

        if self.is_video_already_reposted_on_page(page, vid_id):
            self.db.record_publication_result(
                source_video_id=vid_id,
                destination_account=personal_username,
                status=PublishStatus.PUBLISHED,
                destination_post_url=norm_url,
                error_message=None,
                share_method="REPOST",
                scheduled_share_at=scheduled_share_at,
                share_date=share_date,
                reference_time=reference_time,
            )
            return PublishOutcome(
                success=True,
                source_video_id=vid_id,
                destination_account=personal_username,
                status=PublishStatus.PUBLISHED,
                share_status=ShareStatus.SHARED,
                verification_status=VerificationStatus.VERIFIED,
                share_method="REPOST",
                destination_post_url=norm_url,
            )

        err = "Klik tombol Repost telah dilakukan tetapi status Reposted tidak terverifikasi pada halaman."
        self.db.record_publication_result(
            source_video_id=vid_id,
            destination_account=personal_username,
            status=PublishStatus.UNVERIFIED,
            destination_post_url=norm_url,
            error_message=err,
            share_method="REPOST",
            scheduled_share_at=scheduled_share_at,
            share_date=share_date,
            reference_time=reference_time,
        )
        return PublishOutcome(
            success=False,
            source_video_id=vid_id,
            destination_account=personal_username,
            status=PublishStatus.UNVERIFIED,
            share_status=ShareStatus.NEEDS_MANUAL_REVIEW,
            verification_status=VerificationStatus.NEEDS_MANUAL_REVIEW,
            share_method="REPOST",
            destination_post_url=norm_url,
            error_message=err,
        )

    @staticmethod
    def _locate_upload_input(page: Page):
        selectors = [
            "input[type='file'][accept*='video']",
            "input[type='file']",
        ]
        for sel in selectors:
            loc = page.locator(sel)
            if loc.count() > 0:
                return loc.first
        return None

    @staticmethod
    def _fill_caption(page: Page, caption: str) -> None:
        if not caption:
            return
        caption_selectors = [
            "[data-e2e='caption-editor'] [contenteditable='true']",
            ".public-DraftEditor-content[contenteditable='true']",
            "div[contenteditable='true']",
            "textarea[placeholder*='caption']",
        ]
        for sel in caption_selectors:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click()
                loc.first.fill(caption)
                return

    @staticmethod
    def _locate_post_button(page: Page):
        post_selectors = [
            "button[data-e2e='post_video_button']",
            "button:has-text('Post')",
            "button[type='submit']:has-text('Post')",
        ]
        for sel in post_selectors:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible() and loc.first.is_enabled():
                return loc.first
        return None

    def _verify_publication(
        self,
        page: Page,
        personal_username: str,
    ) -> tuple[bool, Optional[str], str]:
        challenge = self.browser_manager.detect_security_challenge(page)
        if challenge:
            return False, None, f"Security verification triggered after submission: {challenge}"

        confirmation_selectors = [
            "[data-e2e='upload-success-modal']",
            "div:has-text('Your video is being uploaded to TikTok')",
            "div:has-text('Your videos are being uploaded')",
            "div:has-text('Video published')",
            "div:has-text('Manage your posts')",
            "a:has-text('View profile')",
        ]
        confirmed_ui = False
        for sel in confirmation_selectors:
            loc = page.locator(sel)
            if loc.count() > 0 and loc.first.is_visible():
                confirmed_ui = True
                break

        current_url = (page.url or "").lower()
        if "tiktokstudio/content" in current_url or "creator-center/content" in current_url:
            confirmed_ui = True

        profile_url = f"{TIKTOK_BASE_URL}/@{personal_username}"
        try:
            page.goto(profile_url, wait_until="domcontentloaded")
            page.wait_for_timeout(1500)
            post_link = page.locator(
                f"a[href*='/@{personal_username}/video/'], [data-e2e='user-post-item'] a[href*='/video/']"
            )
            if post_link.count() > 0:
                href = post_link.first.get_attribute("href") or ""
                if href.startswith("/"):
                    href = f"{TIKTOK_BASE_URL}{href}"
                if confirmed_ui or href:
                    return True, href or profile_url, "Verified on PERSONAL profile."
        except Exception as exc:
            if confirmed_ui:
                return True, profile_url, f"Upload confirmation modal verified ({exc})."

        if confirmed_ui:
            return True, profile_url, "Upload confirmation modal verified."

        return False, None, "No upload confirmation modal or personal profile post link detected."
