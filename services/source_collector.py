from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from playwright.sync_api import BrowserContext, Page

from account_manager import AccountManager
from browser_manager import (
    TIKTOK_BASE_URL,
    BrowserManager,
    BrowserSessionError,
)
from config import (
    DESTINATION_ACCOUNT,
    SOURCE_ACCOUNT,
    BotConfig,
    normalize_tiktok_video_url,
    normalize_username,
    setup_logging,
    validate_account_roles,
)
from database import DatabaseManager
from models import ShareStatus, VerificationStatus, VideoStatus
from services.video_manager import VideoManager

logger = setup_logging()

VIDEO_URL_REGEX = re.compile(
    r"https?://(?:www\.)?tiktok\.com/@([^/?#]+)/video/(\d+)",
    re.IGNORECASE,
)


@dataclass
class DiscoveredVideoItem:
    source_video_id: str
    source_video_url: str
    author_username: str
    caption: str = ""
    download_url: Optional[str] = None
    download_permitted: bool = True
    drm_protected: bool = False
    unavailable_reason: Optional[str] = None


@dataclass
class CollectionSummary:
    source_account: str
    scanned_count: int = 0
    newly_queued_count: int = 0
    already_known_count: int = 0
    unavailable_count: int = 0
    queued_video_ids: list[str] = field(default_factory=list)
    skipped_video_ids: list[str] = field(default_factory=list)
    unavailable_reasons: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


class SourceCollector:
    SOURCE_ROLE = SOURCE_ACCOUNT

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

    def get_source_username(self) -> str:
        acct = self.db.get_account(SOURCE_ACCOUNT)
        username = acct.username if (acct and acct.username) else self.config.source_username
        clean = normalize_username(username)
        if not clean:
            raise ValueError("SOURCE account username is not configured.")
        personal_clean = normalize_username(self.config.personal_username)
        if personal_clean and clean.lower() == personal_clean.lower() and clean != "source_account":
            raise ValueError(
                f"Account role conflict: SOURCE username '@{clean}' cannot be identical "
                f"to PERSONAL destination username '@{personal_clean}'."
            )
        return clean

    def collect_from_source_account(
        self,
        max_videos: Optional[int] = None,
        headless: Optional[bool] = None,
    ) -> CollectionSummary:
        validate_account_roles(self.SOURCE_ROLE, DESTINATION_ACCOUNT)
        source_username = self.get_source_username()
        limit = max_videos if max_videos is not None else self.config.max_scan_videos
        use_headless = self.config.headless_collect if headless is None else headless

        summary = CollectionSummary(source_account=source_username)
        profile_dir = str(self.browser_manager.get_profile_dir(SOURCE_ACCOUNT))

        logger.info(
            "Starting video collection for source account '@%s' (max_videos=%d)",
            source_username,
            limit,
        )

        try:
            with self.browser_manager.persistent_context(
                account_type=SOURCE_ACCOUNT,
                headless=use_headless,
            ) as (context, page):
                session_check = self.account_manager.verify_session_in_context(
                    account_type=SOURCE_ACCOUNT,
                    username=source_username,
                    profile_dir=profile_dir,
                    context=context,
                    page=page,
                )
                if session_check.requires_verification:
                    msg = (
                        f"SOURCE account '@{source_username}' requires manual verification: "
                        f"{session_check.reason}"
                    )
                    logger.warning(msg)
                    summary.errors.append(msg)
                    return summary

                profile_url = f"{TIKTOK_BASE_URL}/@{source_username}"
                logger.info("Opening SOURCE profile URL: %s", profile_url)
                page.goto(profile_url, wait_until="domcontentloaded")
                page.wait_for_timeout(2000)

                challenge = self.browser_manager.detect_security_challenge(page)
                if challenge:
                    msg = f"TikTok access restriction on SOURCE profile: {challenge}"
                    logger.warning(msg)
                    summary.errors.append(msg)
                    return summary

                discovered_items = self._extract_videos_from_profile_page(
                    page=page,
                    expected_source_username=source_username,
                    max_videos=limit,
                )
                summary.scanned_count = len(discovered_items)
                logger.info(
                    "Discovered %d video(s) on SOURCE profile '@%s'.",
                    summary.scanned_count,
                    source_username,
                )

                for item in discovered_items:
                    self._process_discovered_item(
                        item=item,
                        context=context,
                        page=page,
                        summary=summary,
                    )

        except BrowserSessionError as exc:
            logger.error("Browser error during SOURCE video collection: %s", exc)
            summary.errors.append(str(exc))
        except Exception as exc:
            logger.error("Unexpected error during SOURCE video collection: %s", exc)
            summary.errors.append(f"Unexpected collection error: {exc}")

        return summary

    def _extract_videos_from_profile_page(
        self,
        page: Page,
        expected_source_username: str,
        max_videos: int,
    ) -> list[DiscoveredVideoItem]:
        items_by_id: dict[str, DiscoveredVideoItem] = {}
        expected_lower = expected_source_username.lower()

        embedded_items = self._extract_from_embedded_json(page, expected_source_username)
        for item in embedded_items:
            if item.author_username.lower() == expected_lower:
                items_by_id[item.source_video_id] = item
                if len(items_by_id) >= max_videos:
                    return list(items_by_id.values())

        max_scroll_passes = 5
        for _ in range(max_scroll_passes):
            anchors = page.locator(
                "[data-e2e='user-post-item'] a[href*='/video/'], "
                "[data-e2e='user-post-item-list'] a[href*='/video/'], "
                "a[href*='/video/']"
            )
            count = anchors.count()
            before_len = len(items_by_id)
            for idx in range(count):
                if len(items_by_id) >= max_videos:
                    break
                anchor = anchors.nth(idx)
                href = anchor.get_attribute("href") or ""
                if href.startswith("/"):
                    href = f"{TIKTOK_BASE_URL}{href}"

                match = VIDEO_URL_REGEX.search(href)
                if not match:
                    continue

                author_handle, video_id = match.group(1), match.group(2)
                clean_author = normalize_username(author_handle)
                if clean_author.lower() != expected_lower:
                    continue

                if video_id in items_by_id:
                    continue

                caption_text = (
                    anchor.get_attribute("title")
                    or anchor.get_attribute("aria-label")
                    or ""
                ).strip()
                if not caption_text:
                    try:
                        img_alt = anchor.locator("img").first.get_attribute("alt")
                        if img_alt:
                            caption_text = img_alt.strip()
                    except Exception:
                        pass

                canonical_url = normalize_tiktok_video_url(
                    f"{TIKTOK_BASE_URL}/@{expected_source_username}/video/{video_id}"
                )
                items_by_id[video_id] = DiscoveredVideoItem(
                    source_video_id=video_id,
                    source_video_url=canonical_url,
                    author_username=expected_source_username,
                    caption=caption_text,
                )

            if len(items_by_id) >= max_videos or len(items_by_id) == before_len:
                break

            try:
                page.evaluate("() => window.scrollBy(0, 1200)")
                page.wait_for_timeout(1500)
            except Exception:
                break

        return list(items_by_id.values())

    def _extract_from_embedded_json(
        self,
        page: Page,
        expected_source_username: str,
    ) -> list[DiscoveredVideoItem]:
        results: list[DiscoveredVideoItem] = []
        script_loc = page.locator(
            "script#__UNIVERSAL_DATA_FOR_REHYDRATION__, script#SIGI_STATE"
        )
        if script_loc.count() == 0:
            return results

        try:
            raw_json = script_loc.first.inner_text()
            data = json.loads(raw_json)
        except Exception:
            return results

        for video_obj in self._walk_for_video_objects(data):
            vid_id = str(video_obj.get("id") or "").strip()
            if not vid_id.isdigit():
                continue

            author_raw = video_obj.get("author")
            if isinstance(author_raw, dict):
                author_name = str(author_raw.get("uniqueId") or "")
            else:
                author_name = str(author_raw or expected_source_username)

            clean_author = normalize_username(author_name) or expected_source_username
            caption = str(video_obj.get("desc") or "").strip()

            video_meta = video_obj.get("video") or {}
            download_addr = None
            drm_flag = False
            if isinstance(video_meta, dict):
                download_addr = video_meta.get("downloadAddr") or video_meta.get("playAddr")
                if isinstance(download_addr, dict):
                    url_list = download_addr.get("UrlList") or download_addr.get("urlList") or []
                    download_addr = url_list[0] if url_list else None
                drm_flag = bool(video_meta.get("isDrm") or video_meta.get("drmType"))

            item_control = video_obj.get("itemControl") or {}
            duet_or_dl_disabled = False
            if isinstance(item_control, dict) and item_control.get("can_download") is False:
                duet_or_dl_disabled = True

            download_setting = video_obj.get("downloadSetting")
            if download_setting is not None and int(download_setting) == 3:
                duet_or_dl_disabled = True

            canonical_url = normalize_tiktok_video_url(
                f"{TIKTOK_BASE_URL}/@{clean_author}/video/{vid_id}"
            )
            results.append(
                DiscoveredVideoItem(
                    source_video_id=vid_id,
                    source_video_url=canonical_url,
                    author_username=clean_author,
                    caption=caption,
                    download_url=str(download_addr) if download_addr else None,
                    download_permitted=not duet_or_dl_disabled,
                    drm_protected=drm_flag,
                )
            )
        return results

    def _walk_for_video_objects(self, node: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        if isinstance(node, dict):
            if "id" in node and ("desc" in node or "video" in node):
                found.append(node)
            for val in node.values():
                found.extend(self._walk_for_video_objects(val))
        elif isinstance(node, list):
            for elem in node:
                found.extend(self._walk_for_video_objects(elem))
        return found

    def _process_discovered_item(
        self,
        item: DiscoveredVideoItem,
        context: BrowserContext,
        page: Page,
        summary: CollectionSummary,
    ) -> None:
        vid_id = item.source_video_id
        norm_url = normalize_tiktok_video_url(item.source_video_url)

        if self.db.is_video_already_published_or_locked(vid_id, norm_url):
            summary.already_known_count += 1
            summary.skipped_video_ids.append(vid_id)
            logger.info("Skipping SOURCE video %s (already shared or locked).", vid_id)
            return

        existing = self.db.get_video_by_source_id(vid_id)
        if existing and existing.status in {VideoStatus.QUEUED, VideoStatus.ELIGIBLE, VideoStatus.NEW}:
            if self.config.share_mode == "REPOST":
                summary.already_known_count += 1
                return
            validation = self.video_manager.validate_video_file(existing.original_file_path)
            if validation.is_valid:
                summary.already_known_count += 1
                logger.info(
                    "SOURCE video %s is already queued with verified file %s.",
                    vid_id,
                    existing.original_file_path,
                )
                return

        if self.config.share_mode == "REPOST":
            existing_local = self.video_manager.find_existing_local_file(vid_id)
            self.db.register_collected_video(
                source_video_id=vid_id,
                source_video_url=norm_url,
                caption=item.caption,
                original_file_path=str(existing_local) if existing_local else None,
                status=VideoStatus.QUEUED,
                share_status=ShareStatus.NEW,
                verification_status=VerificationStatus.UNVERIFIED,
                destination_account=self.config.personal_username,
            )
            summary.newly_queued_count += 1
            summary.queued_video_ids.append(vid_id)
            return

        local_file_path, unavailable_reason, enriched_caption = self._retrieve_authorized_video_file(
            item=item,
            context=context,
            page=page,
        )
        final_caption = enriched_caption or item.caption

        if local_file_path is not None:
            self.db.register_collected_video(
                source_video_id=vid_id,
                source_video_url=norm_url,
                caption=final_caption,
                original_file_path=local_file_path,
                status=VideoStatus.QUEUED,
                share_status=ShareStatus.NEW,
                verification_status=VerificationStatus.UNVERIFIED,
                destination_account=self.config.personal_username,
            )
            summary.newly_queued_count += 1
            summary.queued_video_ids.append(vid_id)
            logger.info(
                "Queued eligible SOURCE video %s (file=%s).",
                vid_id,
                local_file_path,
            )
        else:
            reason = unavailable_reason or "Original video file could not be retrieved via authorized methods."
            self.db.register_collected_video(
                source_video_id=vid_id,
                source_video_url=norm_url,
                caption=final_caption,
                original_file_path=None,
                status=VideoStatus.UNAVAILABLE,
                share_status=ShareStatus.FAILED,
                verification_status=VerificationStatus.UNVERIFIED,
                destination_account=self.config.personal_username,
            )
            summary.unavailable_count += 1
            summary.unavailable_reasons[vid_id] = reason
            logger.warning(
                "Marked SOURCE video %s as UNAVAILABLE: %s",
                vid_id,
                reason,
            )

    def _retrieve_authorized_video_file(
        self,
        item: DiscoveredVideoItem,
        context: BrowserContext,
        page: Page,
    ) -> tuple[Optional[str], Optional[str], Optional[str]]:
        vid_id = item.source_video_id

        existing_local = self.video_manager.find_existing_local_file(vid_id)
        if existing_local is not None:
            return str(existing_local), None, item.caption

        if item.drm_protected:
            return None, "Video is DRM-protected; bypassing DRM is strictly prohibited.", item.caption

        if not item.download_permitted:
            return (
                None,
                "Download restriction enabled on video; respecting platform download permissions.",
                item.caption,
            )

        enriched_caption = item.caption
        download_url = item.download_url

        try:
            page.goto(item.source_video_url, wait_until="domcontentloaded")
            page.wait_for_timeout(1200)

            challenge = self.browser_manager.detect_security_challenge(page)
            if challenge:
                return None, f"Verification required while inspecting video: {challenge}", enriched_caption

            if not enriched_caption:
                desc_loc = page.locator(
                    "[data-e2e='browse-video-desc'], [data-e2e='video-desc'], h1[data-e2e='browse-video-desc']"
                )
                if desc_loc.count() > 0:
                    enriched_caption = (desc_loc.first.inner_text() or "").strip()

            detail_items = self._extract_from_embedded_json(page, item.author_username)
            for d_item in detail_items:
                if d_item.source_video_id == vid_id:
                    if d_item.drm_protected:
                        return (
                            None,
                            "Video stream is DRM-protected; refusing to bypass protected media.",
                            enriched_caption,
                        )
                    if not d_item.download_permitted:
                        return (
                            None,
                            "Video owner download setting disables downloads.",
                            enriched_caption,
                        )
                    if d_item.caption and not enriched_caption:
                        enriched_caption = d_item.caption
                    if d_item.download_url and not download_url:
                        download_url = d_item.download_url

            if not download_url:
                video_el = page.locator("video source[src^='http'], video[src^='http']")
                if video_el.count() > 0:
                    candidate_src = video_el.first.get_attribute("src") or ""
                    if candidate_src.startswith("http") and "blob:" not in candidate_src:
                        download_url = candidate_src

            if not download_url:
                return (
                    None,
                    (
                        "No permitted direct video file stream available. "
                        f"Place the authorized original file at media/source/{vid_id}.mp4 to queue."
                    ),
                    enriched_caption,
                )

            response = context.request.get(
                download_url,
                headers={"Referer": item.source_video_url},
                timeout=self.config.browser_timeout_ms,
            )
            if not response.ok:
                return (
                    None,
                    f"Authorized media fetch returned HTTP {response.status}.",
                    enriched_caption,
                )

            content_type = response.headers.get("content-type", "video/mp4")
            body = response.body()
            validation = self.video_manager.save_authorized_video_bytes(
                source_video_id=vid_id,
                content=body,
                content_type=content_type,
            )
            if not validation.is_valid or validation.file_path is None:
                return (
                    None,
                    validation.reason or "Retrieved file failed video container validation.",
                    enriched_caption,
                )

            return str(validation.file_path), None, enriched_caption

        except Exception as exc:
            return (
                None,
                f"Authorized video file retrieval failed: {exc}",
                enriched_caption,
            )
