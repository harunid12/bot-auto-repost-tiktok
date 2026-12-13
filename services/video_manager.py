from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from config import BotConfig, setup_logging

logger = setup_logging()

SUPPORTED_VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm"}
MIN_VALID_VIDEO_BYTES = 1024
MAX_TIKTOK_CAPTION_LENGTH = 2200


class InvalidVideoFileError(ValueError):
    pass


@dataclass
class VideoValidationResult:
    is_valid: bool
    file_path: Optional[Path] = None
    file_size_bytes: int = 0
    reason: Optional[str] = None


class VideoManager:
    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.media_dir: Path = self.config.source_media_dir
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def get_expected_video_path(self, source_video_id: str, extension: str = ".mp4") -> Path:
        clean_id = "".join(ch for ch in str(source_video_id).strip() if ch.isalnum() or ch in "-_")
        if not clean_id:
            raise ValueError("Invalid source_video_id.")
        ext = extension if extension.startswith(".") else f".{extension}"
        return (self.media_dir / f"{clean_id}{ext.lower()}").resolve()

    def find_existing_local_file(self, source_video_id: str) -> Optional[Path]:
        for ext in sorted(SUPPORTED_VIDEO_EXTENSIONS):
            candidate = self.get_expected_video_path(source_video_id, ext)
            if candidate.exists() and candidate.is_file():
                validation = self.validate_video_file(candidate)
                if validation.is_valid:
                    return candidate
        return None

    def validate_video_file(self, file_path_or_str: Optional[str | Path]) -> VideoValidationResult:
        if not file_path_or_str:
            return VideoValidationResult(
                is_valid=False,
                reason="Missing original_file_path (no local video file available).",
            )

        raw_str = str(file_path_or_str).strip()
        parsed = urlparse(raw_str)
        if parsed.scheme in {"http", "https", "ftp", "blob"}:
            return VideoValidationResult(
                is_valid=False,
                reason=(
                    f"Refusing to treat URL '{raw_str}' as a local video file. "
                    "An actual downloaded video file on disk is required."
                ),
            )

        path = Path(raw_str)
        if not path.exists() or not path.is_file():
            return VideoValidationResult(
                is_valid=False,
                file_path=path,
                reason=f"Video file does not exist on disk: {path}",
            )

        ext = path.suffix.lower()
        if ext not in SUPPORTED_VIDEO_EXTENSIONS:
            return VideoValidationResult(
                is_valid=False,
                file_path=path,
                reason=(
                    f"Unsupported video format '{ext}'. "
                    f"Supported formats: {', '.join(sorted(SUPPORTED_VIDEO_EXTENSIONS))}."
                ),
            )

        size = path.stat().st_size
        if size < MIN_VALID_VIDEO_BYTES:
            return VideoValidationResult(
                is_valid=False,
                file_path=path,
                file_size_bytes=size,
                reason=f"Video file is incomplete or too small ({size} bytes).",
            )

        header_ok, header_reason = self._verify_container_signature(path, ext)
        if not header_ok:
            return VideoValidationResult(
                is_valid=False,
                file_path=path,
                file_size_bytes=size,
                reason=header_reason,
            )

        return VideoValidationResult(
            is_valid=True,
            file_path=path.resolve(),
            file_size_bytes=size,
            reason="Valid local video file verified.",
        )

    @staticmethod
    def _verify_container_signature(path: Path, ext: str) -> tuple[bool, Optional[str]]:
        try:
            with path.open("rb") as fh:
                header = fh.read(64)
        except OSError as exc:
            return False, f"Unable to read video file header: {exc}"

        if len(header) < 12:
            return False, "Video file header is truncated."

        stripped = header.lstrip()
        if stripped.startswith((b"<!DOCTYPE", b"<html", b"<HTML", b"{\"error", b"AccessDenied")):
            return False, "File contains HTML/JSON text instead of binary video data."

        if ext in {".mp4", ".mov"}:
            valid_atoms = (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot")
            if any(atom in header[:32] for atom in valid_atoms):
                return True, None
            return False, f"File '{path.name}' does not have a valid MP4/MOV container header."

        if ext == ".webm":
            if header.startswith(b"\x1a\x45\xdf\xa3"):
                return True, None
            return False, f"File '{path.name}' does not have a valid WebM EBML header."

        return True, None

    def save_authorized_video_bytes(
        self,
        source_video_id: str,
        content: bytes,
        content_type: str = "video/mp4",
    ) -> VideoValidationResult:
        ctype = (content_type or "").lower()
        if "html" in ctype or "json" in ctype or "text/" in ctype:
            return VideoValidationResult(
                is_valid=False,
                reason=f"Authorized download returned non-video content-type '{content_type}'.",
            )

        ext = ".webm" if "webm" in ctype else (".mov" if "quicktime" in ctype else ".mp4")
        target_path = self.get_expected_video_path(source_video_id, ext)
        target_path.write_bytes(content)

        validation = self.validate_video_file(target_path)
        if not validation.is_valid:
            try:
                target_path.unlink(missing_ok=True)
            except OSError:
                pass
        return validation

    def prepare_caption(
        self,
        raw_caption: Optional[str],
        source_video_id: Optional[str] = None,
    ) -> str:
        base = (raw_caption or "").strip()
        parts: list[str] = []
        if base:
            parts.append(base)

        if self.config.custom_caption_suffix:
            parts.append(self.config.custom_caption_suffix.strip())

        if self.config.append_source_attribution and self.config.source_username:
            attribution = f"Source: @{self.config.source_username}"
            if attribution.lower() not in base.lower():
                parts.append(attribution)

        caption = "\n\n".join(p for p in parts if p).strip()
        if not caption:
            caption = f"Shared from @{self.config.source_username}" if self.config.source_username else ""

        if len(caption) > MAX_TIKTOK_CAPTION_LENGTH:
            caption = caption[: MAX_TIKTOK_CAPTION_LENGTH - 3].rstrip() + "..."

        return caption
