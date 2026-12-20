"""
Runs the full TikTok→YouTube pipeline for a single channel.
Called by orchestrator.py — never runs all channels directly.
Returns a result dict so orchestrator can aggregate and notify.

Upload modes (set via upload_mode in channels.yaml):
  short_only   (default) — original 9:16 uploaded as a YouTube Short (or regular if long/horizontal).
                            Zero behaviour change for existing channels.
  dual         — same TikTok source → Short upload + 4:3 blurred-fill longform upload.
                 Both happen in a single slot run. Counts as 2 videos_uploaded.
  longform_only — source converted to 4:3 blurred-fill, uploaded as a regular (non-Short) video.
  split        — slot 1 picks a fresh TikTok and uploads it as a Short (9:16).
                 slot 2 picks a DIFFERENT TikTok and uploads it as a 4:3 longform.
                 Cross-format exclusion: a video uploaded in either format is never re-used.

Horizontal source videos (width >= height) are NEVER converted:
  - short_only:    upload as regular (non-Short) video — unchanged
  - longform_only: upload as regular video (no conversion needed)
  - dual:          upload once as regular video; both format_type rows marked done
"""

import json
import os
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Any, Optional

from googleapiclient.errors import HttpError

from . import db
from .tiktok_downloader import (
    get_profile_videos, download_video, is_watermarked,
    is_short_video, cleanup_download, cleanup_stale_downloads, _PROFILE_BATCH,
)
from .youtube_uploader import get_authenticated_client, upload_video
from . import youtube_channel_index as yt_index
from .video_converter import (convert_to_4_3_blurred, trim_video, is_ffmpeg_available,
                              is_vertical as _file_is_vertical, get_video_duration)

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent
DOWNLOADS_DIR = PROJECT_ROOT / "downloads"

VALID_UPLOAD_MODES = {"short_only", "dual", "longform_only", "split", "trim_dual", "tiered_split", "popular_split",
                      "viral_long_short", "long_alternate"}


class TikTokUnreachableError(Exception):
    """Raised when the TikTok profile fetch fails after all retries."""


def run_channel(channel: Dict[str, Any], slot: int, dry_run: bool = False) -> Dict[str, Any]:
    """
    Full pipeline for one channel, one slot.
    Returns: {channel_id, slot, status, video_uploaded, youtube_url,
              youtube_url_longform, error}
    Never raises — all exceptions are caught and returned in the result dict.
    """
    channel_id = channel["id"]
    upload_mode = channel.get("upload_mode", "short_only")

    result = {
        "channel_id": channel_id,
        "slot": slot,
        "status": "skipped",
        "video_uploaded": None,
        "youtube_url": None,
        "youtube_url_longform": None,
        "error": None,
    }

    run_id = db.start_run(channel_id, slot)

    try:
        # Guard: don't double-run a slot that already succeeded today
        if db.slot_already_ran(channel_id, slot):
            logger.info("[%s] Slot %d already ran successfully today — skipping", channel_id, slot)
            db.finish_run(run_id, "skipped")
            result["status"] = "skipped"
            return result

        # Sync channel to DB registry
        db.upsert_channel(channel)

        # Clean up any stale files from previous failed runs
        cleanup_stale_downloads(DOWNLOADS_DIR, max_age_days=7)

        # Pick a video and run it, with multi-candidate download fallback.
        # If the chosen video can't be DOWNLOADED (e.g. TikTok IP-blocks that
        # specific post), try the next eligible video so the slot still posts on
        # time. The blocked video stays queued for retry on a later run, which
        # gets a fresh runner IP. Profile listing already succeeded to reach here,
        # so such a block is post-specific — a different video almost always
        # downloads fine on the same run. Tune depth via max_download_candidates.
        max_candidates = int(channel.get("max_download_candidates", 3))
        tried_ids: set = set()

        while True:
            # ── Pick one video for this slot (excluding any already tried) ──
            # trim_dual slot 2 may not need a fresh video (uses today's longform from DB).
            if upload_mode == "trim_dual" and slot == 2:
                today_longform = db.get_todays_longform_video(channel_id)
                if today_longform is not None:
                    video = None  # slot 2 will use today's longform — no fresh pick needed
                else:
                    # Slot 1 failed — pick a fresh video for self-heal
                    video = _pick_next_video(channel, 1, upload_mode, exclude_ids=tried_ids)
                    if video is None:
                        logger.info("[%s] No unposted videos available for slot 2 self-heal", channel_id)
                        db.finish_run(run_id, "no_content")
                        result["status"] = "no_content"
                        return result
            else:
                video = _pick_next_video(channel, slot, upload_mode, exclude_ids=tried_ids)
                # The database only knows what this automation uploaded; ask the
                # channel too, or a clip that arrived some other way goes up twice.
                video = _skip_if_already_on_channel(channel, video, tried_ids)
                if video is None:
                    if tried_ids:
                        # Ran out of fresh candidates after download failures. The
                        # failed videos are already queued for retry; keep the
                        # failed status set by the last attempt.
                        logger.warning("[%s] All %d candidate video(s) failed to download this slot",
                                       channel_id, len(tried_ids))
                        break
                    logger.info("[%s] No unposted videos available for slot %d", channel_id, slot)
                    db.finish_run(run_id, "no_content")
                    result["status"] = "no_content"
                    return result

            if video is not None:
                tried_ids.add(video["id"])
                logger.info("[%s] Selected video: %s | '%s'", channel_id, video["id"], video.get("title", ""))

            # Dispatch to mode-specific runner.
            # NOTE: vertical orientation is determined AFTER download (from the actual
            # file via ffprobe) because extract_flat metadata often omits width/height.
            if upload_mode == "dual":
                _run_dual(channel, video, slot, run_id, dry_run, result)
            elif upload_mode == "longform_only":
                _run_longform_only(channel, video, slot, run_id, dry_run, result)
            elif upload_mode == "split":
                # Slot 1 → Short (9:16); Slot 2 → Longform (4:3 blurred-fill).
                # Each slot picks a completely different TikTok video.
                if slot == 2:
                    _run_longform_only(channel, video, slot, run_id, dry_run, result)
                else:
                    _run_short_only(channel, video, slot, run_id, dry_run, result)
            elif upload_mode == "trim_dual":
                # Slot 1 → upload original 3+ min video as longform.
                # Slot 2 → trim same video to 2:59, upload as Short.
                # Slot 2 is self-healing: if slot 1 failed, it runs slot 1 first then trims.
                _run_trim_dual(channel, video, slot, run_id, dry_run, result)
            elif upload_mode == "tiered_split":
                # Slot 1 → newest Short (respects min_upload_date + min_backlog_for_slot1).
                # Slot 2 → newest not-yet-longformed video ≥ longform_min_age_days old.
                #          CAN re-use videos already uploaded as Short.
                if slot == 2:
                    _run_longform_only(channel, video, slot, run_id, dry_run, result)
                else:
                    _run_short_only(channel, video, slot, run_id, dry_run, result)
            elif upload_mode == "long_alternate":
                # One long video a day; days alternate latest / most popular (AYA).
                _run_long_alternate(channel, video, slot, run_id, dry_run, result)
            elif upload_mode == "viral_long_short":
                # Slot 1 -> the original clip as a normal LONG video (>3 min), slot 2 -> a Short.
                _run_viral_long_short(channel, video, slot, run_id, dry_run, result)
            elif upload_mode == "popular_split":
                # Both slots upload a Short. Slot 1 = newest, slot 2 = most-viewed.
                _run_short_only(channel, video, slot, run_id, dry_run, result)
            else:
                # short_only (default) — original behaviour
                _run_short_only(channel, video, slot, run_id, dry_run, result)

            # Multi-candidate fallback: retry with a DIFFERENT video when either the
            # download failed OR the runner asked to skip this one (e.g. longform
            # below longform_min_seconds), while candidates + budget remain.
            err = (result.get("error") or "").lower()
            wants_next = result.pop("retry_next_candidate", False)
            if (result["status"] == "failed" and (wants_next or "download" in err)
                    and video is not None and len(tried_ids) < max_candidates):
                reason = "too short" if wants_next else "download failed"
                logger.warning("[%s] %s for %s — trying next candidate (%d/%d)",
                               channel_id, reason, video["id"], len(tried_ids), max_candidates)
                continue
            break

    except TikTokUnreachableError as exc:
        error_msg = str(exc)
        logger.error("[%s] %s", channel_id, error_msg)
        db.finish_run(run_id, "failed", error_message=error_msg)
        result["status"] = "failed"
        result["error"] = error_msg

    except HttpError as exc:
        # "Requested entity already exists" = video already on YouTube channel.
        # Mark it as uploaded (skip silently) so the bot never retries it.
        if "already exists" in str(exc).lower() and video is not None:
            logger.warning(
                "[%s] Video %s already exists on YouTube — marking as uploaded and skipping",
                channel_id, video.get("id", "?"),
            )
            db.mark_uploaded(channel_id, video["id"], "already_on_yt",
                             tiktok_url=video.get("url"), tiktok_title=video.get("title"),
                             tiktok_timestamp=video.get("timestamp"))
            db.finish_run(run_id, "skipped")
            result["status"] = "skipped"
        else:
            error_msg = f"YouTube API error: {exc.reason}"
            logger.error("[%s] %s", channel_id, error_msg)
            db.finish_run(run_id, "failed", error_message=error_msg)
            result["status"] = "failed"
            result["error"] = error_msg

    except Exception as exc:
        error_msg = f"Unexpected error: {exc}"
        logger.exception("[%s] %s", channel_id, error_msg)
        db.finish_run(run_id, "failed", error_message=error_msg)
        result["status"] = "failed"
        result["error"] = error_msg

    return result


# ── Mode-specific runners ─────────────────────────────────────────────────────

def _run_short_only(channel, video, slot, run_id, dry_run, result):
    """Original behaviour — unchanged."""
    channel_id = channel["id"]

    local_file = _download_with_retry(channel, video, dry_run)
    if local_file is None:
        _handle_download_failure(channel, video, "Download failed after retries",
                                 format_type="short")
        db.finish_run(run_id, "failed", error_message="Download failed")
        result["status"] = "failed"
        result["error"] = "Download failed"
        return

    short = is_short_video(
        duration=video.get("duration"),
        width=video.get("width"),
        height=video.get("height"),
        max_seconds=channel.get("shorts_max_seconds", 180),
    )

    youtube_id = _upload_video(channel, video, local_file, short, slot, dry_run)

    if youtube_id:
        if not dry_run:
            db.mark_uploaded(channel_id, video["id"], youtube_id, format_type="short",
                             tiktok_url=video.get("url"), tiktok_title=video.get("title"),
                             tiktok_timestamp=video.get("timestamp"))
            db.finish_run(run_id, "success", videos_uploaded=1)
        else:
            db.finish_run(run_id, "dry_run", videos_uploaded=0)
            logger.info("[%s] [DRY RUN] Would have uploaded: https://www.youtube.com/watch?v=%s",
                        channel_id, youtube_id)
        cleanup_download(local_file)
        result["status"] = "success"
        result["video_uploaded"] = video.get("title", video["id"])
        result["youtube_url"] = f"https://www.youtube.com/watch?v={youtube_id}"
        if not dry_run:
            logger.info("[%s] Uploaded: %s", channel_id, result["youtube_url"])
    else:
        _handle_upload_failure(channel, video, "Upload returned no video ID",
                                format_type="short")
        db.finish_run(run_id, "failed", error_message="Upload failed")
        result["status"] = "failed"
        result["error"] = "Upload returned no video ID"


def _run_longform_only(channel, video, slot, run_id, dry_run, result):
    """
    Upload ONLY the 4:3 blurred-fill version.
    Horizontal videos are uploaded as-is (no conversion needed).
    Orientation is probed from the downloaded file (not from TikTok metadata,
    which is often missing width/height in extract_flat mode).
    """
    channel_id = channel["id"]

    local_file = _download_with_retry(channel, video, dry_run)
    if local_file is None:
        _handle_download_failure(channel, video, "Download failed after retries",
                                 format_type="longform")
        db.finish_run(run_id, "failed", error_message="Download failed")
        result["status"] = "failed"
        result["error"] = "Download failed"
        return

    # Minimum-duration gate (e.g. ch3 longform_min_seconds: 60). Longform is only
    # worthwhile above a threshold — skip clips shorter than that, mark them so they
    # are never re-tried, and signal the orchestrator to try the next candidate.
    min_secs = channel.get("longform_min_seconds")
    if min_secs and not dry_run:
        duration = get_video_duration(local_file)
        if duration and duration < float(min_secs):
            logger.info("[%s] Longform candidate %s is %.0fs (< %ss minimum) — skipping",
                        channel_id, video["id"], duration, min_secs)
            db.mark_skipped(channel_id, video, reason=f"too short ({duration:.0f}s)",
                            format_type="longform")
            cleanup_download(local_file)
            db.finish_run(run_id, "skipped")
            result["status"] = "failed"
            result["error"] = f"too short ({duration:.0f}s)"
            result["retry_next_candidate"] = True
            return

    # Probe orientation from the actual file (reliable even when metadata is absent)
    vertical = _file_is_vertical(local_file) if not dry_run else (
        (video.get("height") or 0) > (video.get("width") or 0)
    )
    logger.info("[%s] Video orientation: %s", channel_id,
                "vertical (will convert to 4:3)" if vertical else "horizontal (upload as-is)")

    # Convert vertical → 4:3 blurred-fill; horizontal passes through unchanged
    upload_file = local_file
    converted_file = None
    if vertical and not dry_run:
        converted_file = _convert_video(channel, video, local_file, format_type="longform")
        if converted_file is None:
            db.finish_run(run_id, "failed", error_message="Conversion failed")
            result["status"] = "failed"
            result["error"] = "4:3 conversion failed"
            cleanup_download(local_file)
            return
        upload_file = converted_file

    # Longform uploads are NEVER Shorts (they are horizontal 4:3)
    title, ai_desc = _longform_metadata(channel, video, local_file, dry_run)
    youtube_id = _upload_video(
        channel, video, upload_file, is_short=False, slot=slot, dry_run=dry_run,
        title_override=title, description_override=ai_desc,
    )

    # Clean up both files
    cleanup_download(local_file)
    if converted_file and converted_file != local_file:
        cleanup_download(converted_file)

    if youtube_id:
        if not dry_run:
            db.mark_uploaded(channel_id, video["id"], youtube_id, format_type="longform",
                             tiktok_url=video.get("url"), tiktok_title=video.get("title"),
                             tiktok_timestamp=video.get("timestamp"))
            db.finish_run(run_id, "success", videos_uploaded=1)
        else:
            db.finish_run(run_id, "dry_run", videos_uploaded=0)
            logger.info("[%s] [DRY RUN] Would have uploaded longform: https://www.youtube.com/watch?v=%s",
                        channel_id, youtube_id)
        result["status"] = "success"
        result["video_uploaded"] = video.get("title", video["id"])
        result["youtube_url"] = f"https://www.youtube.com/watch?v={youtube_id}"
        if not dry_run:
            logger.info("[%s] Longform uploaded: %s", channel_id, result["youtube_url"])
    else:
        _handle_upload_failure(channel, video, "Upload returned no video ID",
                                format_type="longform")
        db.finish_run(run_id, "failed", error_message="Upload failed")
        result["status"] = "failed"
        result["error"] = "Upload returned no video ID"


def _run_dual(channel, video, slot, run_id, dry_run, result):
    """
    Upload BOTH the original Short (9:16) AND the 4:3 blurred-fill longform.
    Horizontal videos are uploaded once and marked done for both formats.
    Orientation is probed from the downloaded file (reliable vs. extract_flat metadata).
    """
    channel_id = channel["id"]

    # Check which formats are already done (handles partial-failure retries)
    short_status = db.get_format_status(channel_id, video["id"], "short")
    longform_status = db.get_format_status(channel_id, video["id"], "longform")

    short_done = short_status in ("uploaded", "failed_permanent", "skipped")
    longform_done = longform_status in ("uploaded", "failed_permanent", "skipped")

    if short_done and longform_done:
        logger.info("[%s] Both formats already done for %s — skipping",
                    channel_id, video["id"])
        db.finish_run(run_id, "skipped")
        result["status"] = "skipped"
        return

    # Download once (shared between both uploads)
    local_file = _download_with_retry(channel, video, dry_run)
    if local_file is None:
        if not short_done:
            _handle_download_failure(channel, video, "Download failed after retries",
                                     format_type="short")
        if not longform_done:
            _handle_download_failure(channel, video, "Download failed after retries",
                                     format_type="longform")
        db.finish_run(run_id, "failed", error_message="Download failed")
        result["status"] = "failed"
        result["error"] = "Download failed"
        return

    # Probe orientation from the actual file
    vertical = _file_is_vertical(local_file) if not dry_run else (
        (video.get("height") or 0) > (video.get("width") or 0)
    )
    logger.info("[%s] Video orientation: %s", channel_id,
                "vertical" if vertical else "horizontal (upload once, mark both formats done)")

    videos_uploaded = 0
    short_yt_id = None
    longform_yt_id = None

    # ── Short upload ───────────────────────────────────────────────────────────
    if not short_done:
        if vertical:
            short_is_short = is_short_video(
                duration=video.get("duration"),
                width=video.get("width"),
                height=video.get("height"),
                max_seconds=channel.get("shorts_max_seconds", 180),
            )
        else:
            short_is_short = False  # horizontal → regular video

        short_yt_id = _upload_video(channel, video, local_file,
                                     is_short=short_is_short, slot=slot, dry_run=dry_run)
        if short_yt_id:
            if not dry_run:
                db.mark_uploaded(channel_id, video["id"], short_yt_id, format_type="short",
                                 tiktok_url=video.get("url"), tiktok_title=video.get("title"),
                                 tiktok_timestamp=video.get("timestamp"))
            videos_uploaded += 1
            result["youtube_url"] = f"https://www.youtube.com/watch?v={short_yt_id}"
            logger.info("[%s] Short uploaded: %s", channel_id, result["youtube_url"])
        else:
            _handle_upload_failure(channel, video, "Short upload returned no video ID",
                                    format_type="short")
            logger.warning("[%s] Short upload failed for %s", channel_id, video["id"])

    # ── Longform upload ────────────────────────────────────────────────────────
    if not longform_done:
        converted_file = None
        upload_file = local_file

        if vertical and not dry_run:
            converted_file = _convert_video(channel, video, local_file, format_type="longform")
            if converted_file is None:
                # Conversion failed — mark longform for retry, continue
                _handle_upload_failure(channel, video, "4:3 conversion failed",
                                        format_type="longform")
                logger.warning("[%s] Longform conversion failed for %s", channel_id, video["id"])
            else:
                upload_file = converted_file

        if converted_file is not None or not vertical or dry_run:
            # Horizontal videos: upload original file directly (no conversion)
            longform_title, ai_desc = _longform_metadata(channel, video, local_file, dry_run)
            longform_yt_id = _upload_video(
                channel, video, upload_file, is_short=False, slot=slot, dry_run=dry_run,
                title_override=longform_title, description_override=ai_desc,
            )
            if longform_yt_id:
                if not dry_run:
                    db.mark_uploaded(channel_id, video["id"], longform_yt_id, format_type="longform",
                                     tiktok_url=video.get("url"), tiktok_title=video.get("title"),
                                     tiktok_timestamp=video.get("timestamp"))
                    if not vertical:
                        # Horizontal: also mark short as done (same upload serves both)
                        db.mark_uploaded(channel_id, video["id"], longform_yt_id, format_type="short",
                                         tiktok_url=video.get("url"), tiktok_title=video.get("title"),
                                         tiktok_timestamp=video.get("timestamp"))
                videos_uploaded += 1
                result["youtube_url_longform"] = f"https://www.youtube.com/watch?v={longform_yt_id}"
                logger.info("[%s] Longform uploaded: %s", channel_id, result["youtube_url_longform"])
            else:
                _handle_upload_failure(channel, video, "Longform upload returned no video ID",
                                        format_type="longform")
                logger.warning("[%s] Longform upload failed for %s", channel_id, video["id"])

            if converted_file and converted_file != local_file:
                cleanup_download(converted_file)

    cleanup_download(local_file)

    # ── Result ─────────────────────────────────────────────────────────────────
    if videos_uploaded > 0:
        if not dry_run:
            db.finish_run(run_id, "success", videos_uploaded=videos_uploaded)
        else:
            db.finish_run(run_id, "dry_run", videos_uploaded=0)
        result["status"] = "success"
        result["video_uploaded"] = video.get("title", video["id"])
    else:
        db.finish_run(run_id, "failed", error_message="All uploads failed")
        result["status"] = "failed"
        result["error"] = "All uploads failed"


def _run_trim_dual(channel, video, slot, run_id, dry_run, result):
    """
    trim_dual mode — for channels with 3+ min TikTok videos:
      Slot 1: upload original video as longform (3+ min → not a Short automatically).
      Slot 2: download same video, trim to 2:59, upload as Short.
              Self-healing: if slot 1 failed, slot 2 runs slot 1 first then trims.
    """
    channel_id = channel["id"]
    videos_uploaded = 0

    if slot == 1:
        # Upload original as longform (no conversion — 3+ min vertical uploads as regular video)
        local_file = _download_with_retry(channel, video, dry_run)
        if local_file is None:
            _handle_download_failure(channel, video, "Download failed after retries", format_type="longform")
            db.finish_run(run_id, "failed", error_message="Download failed")
            result["status"] = "failed"
            result["error"] = "Download failed"
            return

        lf_title, ai_desc = _longform_metadata(channel, video, local_file, dry_run)
        youtube_id = _upload_video(channel, video, local_file, is_short=False, slot=slot, dry_run=dry_run,
                                   title_override=lf_title, description_override=ai_desc)
        cleanup_download(local_file)

        if youtube_id:
            if not dry_run:
                db.mark_uploaded(channel_id, video["id"], youtube_id, format_type="longform",
                                 tiktok_url=video.get("url"), tiktok_title=video.get("title"),
                                 tiktok_timestamp=video.get("timestamp"))
                db.finish_run(run_id, "success", videos_uploaded=1)
            else:
                db.finish_run(run_id, "dry_run", videos_uploaded=0)
            result["status"] = "success"
            result["video_uploaded"] = video.get("title", video["id"])
            result["youtube_url"] = f"https://www.youtube.com/watch?v={youtube_id}"
            logger.info("[%s] Longform uploaded: %s", channel_id, result["youtube_url"])
        else:
            _handle_upload_failure(channel, video, "Upload returned no video ID", format_type="longform")
            db.finish_run(run_id, "failed", error_message="Upload failed")
            result["status"] = "failed"
            result["error"] = "Longform upload failed"

    else:  # slot == 2
        # Find today's longform video (slot 1 may or may not have run)
        longform_row = db.get_todays_longform_video(channel_id)

        if longform_row is None:
            # Slot 1 failed — run it now before trimming
            logger.warning("[%s] Slot 2 (trim_dual): no longform found today — running slot 1 first", channel_id)
            if video is None:
                logger.error("[%s] No video available to recover slot 1", channel_id)
                db.finish_run(run_id, "failed", error_message="No video available for slot 1 recovery")
                result["status"] = "failed"
                result["error"] = "No video available"
                return

            local_file = _download_with_retry(channel, video, dry_run)
            if local_file is None:
                _handle_download_failure(channel, video, "Download failed after retries", format_type="longform")
                db.finish_run(run_id, "failed", error_message="Download failed")
                result["status"] = "failed"
                result["error"] = "Download failed"
                return

            lf_title, ai_desc = _longform_metadata(channel, video, local_file, dry_run)
            lf_youtube_id = _upload_video(channel, video, local_file, is_short=False, slot=1, dry_run=dry_run,
                                          title_override=lf_title, description_override=ai_desc)
            if not lf_youtube_id:
                _handle_upload_failure(channel, video, "Longform upload failed", format_type="longform")
                db.finish_run(run_id, "failed", error_message="Longform upload failed")
                result["status"] = "failed"
                result["error"] = "Longform upload failed"
                cleanup_download(local_file)
                return

            if not dry_run:
                db.mark_uploaded(channel_id, video["id"], lf_youtube_id, format_type="longform",
                                 tiktok_url=video.get("url"), tiktok_title=video.get("title"),
                                 tiktok_timestamp=video.get("timestamp"))
            videos_uploaded += 1
            result["youtube_url"] = f"https://www.youtube.com/watch?v={lf_youtube_id}"
            logger.info("[%s] Recovered slot 1 longform: %s", channel_id, result["youtube_url"])

            # Re-use the already-downloaded file for trimming below
            longform_video = {"id": video["id"], "url": video.get("url"),
                              "title": video.get("title"), "timestamp": video.get("timestamp")}
            trim_source = local_file
        else:
            # Slot 1 already ran — download the same video again for trimming
            longform_video = {
                "id": longform_row["tiktok_video_id"],
                "url": longform_row.get("tiktok_url"),
                "title": longform_row.get("tiktok_title"),
                "timestamp": longform_row.get("tiktok_timestamp"),
            }
            trim_source = _download_with_retry(channel, longform_video, dry_run)
            if trim_source is None:
                _handle_download_failure(channel, longform_video, "Download failed for trim", format_type="short")
                db.finish_run(run_id, "failed", error_message="Download failed for trim")
                result["status"] = "failed"
                result["error"] = "Download failed for trim"
                return

        # Trim to 2:59 (179 seconds) and upload as Short
        trimmed_file = None
        try:
            if not dry_run:
                trimmed_file = trim_source.parent / f"{trim_source.stem}_short.mp4"
                trim_video(trim_source, trimmed_file, duration_seconds=179)
                upload_file = trimmed_file
            else:
                upload_file = trim_source

            short_youtube_id = _upload_video(channel, longform_video, upload_file,
                                              is_short=True, slot=slot, dry_run=dry_run)
            if short_youtube_id:
                if not dry_run:
                    db.mark_uploaded(channel_id, longform_video["id"], short_youtube_id,
                                     format_type="short",
                                     tiktok_url=longform_video.get("url"),
                                     tiktok_title=longform_video.get("title"),
                                     tiktok_timestamp=longform_video.get("timestamp"))
                videos_uploaded += 1
                result["youtube_url_longform"] = result.get("youtube_url")
                result["youtube_url"] = f"https://www.youtube.com/watch?v={short_youtube_id}"
                logger.info("[%s] Trimmed Short uploaded: %s", channel_id, result["youtube_url"])
            else:
                _handle_upload_failure(channel, longform_video, "Short upload failed", format_type="short")
                logger.warning("[%s] Trimmed Short upload failed", channel_id)

        except Exception as exc:
            logger.error("[%s] Trim/upload error: %s", channel_id, exc)
            _handle_upload_failure(channel, longform_video, f"Trim error: {exc}", format_type="short")
        finally:
            cleanup_download(trim_source)
            if trimmed_file and trimmed_file.exists():
                cleanup_download(trimmed_file)

        if videos_uploaded > 0:
            if not dry_run:
                db.finish_run(run_id, "success", videos_uploaded=videos_uploaded)
            else:
                db.finish_run(run_id, "dry_run", videos_uploaded=0)
            result["status"] = "success"
            result["video_uploaded"] = longform_video.get("title", longform_video["id"])
        else:
            db.finish_run(run_id, "failed", error_message="All uploads failed")
            result["status"] = "failed"
            result["error"] = "All uploads failed"


# ── Helpers ───────────────────────────────────────────────────────────────────

def _convert_video(channel: Dict[str, Any], video: Dict[str, Any],
                   local_file: Path, format_type: str) -> Optional[Path]:
    """
    Convert to 4:3 blurred-fill. Returns converted path, or None on failure.
    """
    channel_id = channel["id"]
    converted_path = local_file.parent / f"{local_file.stem}_longform.mp4"
    try:
        return convert_to_4_3_blurred(local_file, converted_path)
    except Exception as exc:
        logger.error("[%s] Conversion error for %s: %s", channel_id, video["id"], exc)
        _handle_upload_failure(channel, video, f"Conversion failed: {exc}",
                                format_type=format_type)
        return None


def _resolve_longform_title(channel: Dict[str, Any], video: Dict[str, Any]) -> str:
    """
    Title for the longform (4:3) upload.
    Appends longform_title_suffix from channel config (default: empty string).
    """
    base = _resolve_title(channel, video)
    suffix = (channel.get("longform_title_suffix") or "").strip()
    if suffix:
        # Ensure total length stays within YouTube's 100-char limit
        combined = f"{base} {suffix}"
        if len(combined) <= 100:
            return combined
        # Truncate base to fit suffix
        max_base = 100 - len(suffix) - 1
        return f"{base[:max_base].rstrip()} {suffix}"
    return base


def _longform_metadata(channel: Dict[str, Any], video: Dict[str, Any], source_file: Path,
                       dry_run: bool):
    """(title, description) for a long-form upload. Channels with ai_longform_metadata set
    get a Claude-written title + description; on any failure the caption title is kept."""
    title = _resolve_longform_title(channel, video)
    lang = channel.get("ai_longform_metadata")
    if not lang or dry_run:
        return title, None
    from . import ai_metadata
    meta = ai_metadata.write(source_file, video.get("title") or "", lang, channel["id"],
                             video["id"], db._get_db_path())
    if not meta:
        return title, None
    return meta["title"], meta["description"]


# ── Video selection ───────────────────────────────────────────────────────────

def _skip_if_already_on_channel(channel: Dict[str, Any],
                                video: Optional[Dict[str, Any]],
                                tried_ids: set) -> Optional[Dict[str, Any]]:
    """Drop a pick whose title is already on the YouTube channel.

    The database only records what this automation uploaded. A channel that was
    filled by hand, or by an earlier tool, or before its database was reset,
    holds videos no rule here can see — and their TikTok sources look new. That
    is how the same clip ended up in the Shorts tab twice.

    Returns the video to upload, or None when there is nothing left to try.
    The caller's loop then picks again with this one excluded.
    """
    if video is None:
        return None

    channel_id = channel["id"]
    known = None
    try:
        # The cache remembers which YouTube channel this is, so the extra lookup
        # only happens the first time or after the cache is deleted.
        known = yt_index.load_index(channel_id, None)
        if known is None:
            latest = db.get_any_uploaded_youtube_id(channel_id)
            yt_channel = yt_index.resolve_youtube_channel(latest) if latest else None
            known = yt_index.load_index(channel_id, yt_channel)
    except Exception as exc:                       # never block a run on this
        logger.warning("[%s] channel check unavailable (%s) — relying on the database",
                       channel_id, exc)
        return video

    if known is None:
        logger.warning("[%s] could not read the channel listing — relying on the database",
                       channel_id)
        return video

    title = _resolve_title(channel, video)
    if yt_index.normalise(title) not in known:
        return video

    logger.info("[%s] %s is already on the channel under this title — skipping it",
                channel_id, video["id"])
    db.mark_skipped(channel_id, video,
                    "already on the YouTube channel under the same title")
    tried_ids.add(video["id"])
    return None


def _pick_next_video(channel: Dict[str, Any], slot: int,
                     upload_mode: str = "short_only",
                     exclude_ids: Optional[set] = None) -> Optional[Dict[str, Any]]:
    """
    Priority order:
      1. Videos in pending_retry state that are due today (retries take priority)
      2. New unposted videos, sorted newest-first

    Supports optional channel config keys:
      min_upload_date       YYYY-MM-DD — ignore TikTok videos older than this date.
      min_backlog_for_slot1 int — slot 1 is skipped unless at least this many
                            unuploaded eligible videos exist.

    exclude_ids: TikTok video IDs to skip — used by the multi-candidate download
                 fallback so a video that just failed to download this run is not
                 re-picked on the next attempt.
    """
    channel_id = channel["id"]
    today = date.today()
    exclude_ids = exclude_ids or set()

    # tiered_split slot 2 has its own dedicated picker — handle it separately.
    if upload_mode == "tiered_split" and slot == 2:
        return _pick_tiered_split_longform(channel, exclude_ids=exclude_ids)

    # viral_long_short (owner 2026-12-18, ch1): slot 1 = one LONG clip, slot 2 = one Short;
    # recent viral clips first, then the all-time most viewed. Has its own retry handling.
    if upload_mode == "viral_long_short":
        return _pick_viral_long_short(channel, slot, exclude_ids=exclude_ids)
    if upload_mode == "long_alternate":
        return _pick_long_alternate(channel, slot, exclude_ids=exclude_ids)

    # popular_split slot 2 = the most-VIEWED unposted TikTok (slot 1 stays newest).
    if upload_mode == "popular_split" and slot == 2:
        return _pick_most_popular(channel, exclude_ids=exclude_ids)

    # Resolve optional date filter → Unix timestamp
    min_ts = _parse_min_upload_date(channel.get("min_upload_date"))

    # Check for pending retries first (apply date filter if configured)
    retries = db.get_videos_for_retry(channel_id, today)
    if min_ts is not None:
        retries = [r for r in retries if (r.get("tiktok_timestamp") or 0) >= min_ts]
    retries = [r for r in retries if r["tiktok_video_id"] not in exclude_ids]
    if retries:
        logger.info("[%s] Found %d video(s) due for retry", channel_id, len(retries))
        return {
            "id": retries[0]["tiktok_video_id"],
            "url": retries[0]["tiktok_url"],
            "title": retries[0]["tiktok_title"],
            "timestamp": retries[0]["tiktok_timestamp"],
        }

    # Resolve TikTok username — support tiktok_username_slot2 for dual-source channels.
    # Slot 1 always uses the primary tiktok_username.
    # Slot 2 uses tiktok_username_slot2 if configured, otherwise falls back to primary.
    tiktok_user = channel["tiktok_username"]
    if slot == 2 and channel.get("tiktok_username_slot2"):
        tiktok_user = channel["tiktok_username_slot2"]
        logger.info("[%s] Slot 2 using secondary TikTok account: @%s", channel_id, tiktok_user)

    # Fetch first batch (fast path — newest _PROFILE_BATCH videos only)
    raw_batch = get_profile_videos(tiktok_user)  # default end=_PROFILE_BATCH
    if raw_batch is None:
        raise TikTokUnreachableError(
            f"TikTok profile @{tiktok_user} is unreachable after retries"
        )
    if not raw_batch:
        return None

    already_posted = db.get_posted_video_ids(
        channel_id, upload_mode=upload_mode,
        allow_repost_other_format=channel.get("allow_repost_other_format", False))

    def _filter(vids):
        if min_ts is not None:
            vids = [v for v in vids if (v.get("timestamp") or 0) >= min_ts]
        return [v for v in vids
                if v["id"] not in already_posted and v["id"] not in exclude_ids]

    eligible = _filter(raw_batch)

    # If all videos in the batch are already posted and we got a full batch,
    # there may be older unposted videos — fall back to fetching the full profile.
    if not eligible and len(raw_batch) >= _PROFILE_BATCH:
        logger.info(
            "[%s] All %d videos in first batch already posted — fetching full profile",
            channel_id, _PROFILE_BATCH,
        )
        all_videos = get_profile_videos(tiktok_user, end=None)
        if all_videos is None:
            raise TikTokUnreachableError(
                f"TikTok profile @{tiktok_user} is unreachable after retries"
            )
        if min_ts is not None:
            before = len(all_videos)
            all_videos = [v for v in all_videos if (v.get("timestamp") or 0) >= min_ts]
            filtered = before - len(all_videos)
            if filtered:
                logger.info(
                    "[%s] Filtered %d video(s) older than min_upload_date (%s)",
                    channel_id, filtered, channel["min_upload_date"],
                )
        eligible = [v for v in all_videos if v["id"] not in already_posted]

    # Slot throttle: skip slot 1 when backlog is too small
    min_backlog = channel.get("min_backlog_for_slot1")
    if slot == 1 and min_backlog is not None and len(eligible) < int(min_backlog):
        logger.info(
            "[%s] Slot 1 throttled — %d eligible video(s) available, "
            "need %d (min_backlog_for_slot1). Reserving for slot 2.",
            channel_id, len(eligible), int(min_backlog),
        )
        return None

    for video in eligible:
        # Record it in DB so we can track it even if download fails.
        # Use format_type matching what this slot will actually upload so
        # get_posted_video_ids() correctly excludes it on the next run.
        # dual:         create the 'short' row (the 'longform' row is created by mark_uploaded upsert)
        # longform_only: create the 'longform' row directly
        # short_only:   create the 'short' row (legacy, unchanged)
        # split:        slot 1 → 'short'; slot 2 → 'longform'
        if upload_mode in ("longform_only", "trim_dual"):
            seen_format = "longform"
        elif upload_mode in ("split", "tiered_split"):
            seen_format = "longform" if slot == 2 else "short"
        else:
            seen_format = "short"
        db.record_video_seen(channel_id, video, format_type=seen_format)
        return video

    return None


def _pick_most_popular(channel: Dict[str, Any],
                       exclude_ids: Optional[set] = None) -> Optional[Dict[str, Any]]:
    """
    Pick the most-VIEWED unposted TikTok across the WHOLE profile (not just the
    newest batch — the top video may be old). Used by popular_split slot 2.
    Uploaded as a Short, same as short_only. Respects min_upload_date and
    excludes videos already posted (any as a 'short') plus exclude_ids.

    Dual-source channels set tiktok_username_slot2 — slot 2 reads that account
    instead. When the secondary account has no unposted videos left, the slot falls
    back to the primary account on its own, so the channel keeps posting twice a day
    without anyone having to change the config.
    """
    channel_id = channel["id"]
    exclude_ids = exclude_ids or set()

    primary = channel["tiktok_username"]
    secondary = channel.get("tiktok_username_slot2")
    sources = [secondary, primary] if secondary else [primary]

    min_ts = _parse_min_upload_date(channel.get("min_upload_date"))
    already_posted = db.get_posted_video_ids(
        channel_id, upload_mode="popular_split",
        allow_repost_other_format=channel.get("allow_repost_other_format", False))

    for i, tiktok_user in enumerate(sources):
        # Prefer the bounded fetch: TikTok blocks unbounded pagination from CI
        # runners ("Unable to extract secondary user ID"). _PROFILE_BATCH covers a
        # whole profile for these accounts, so only reach past it when the profile
        # really is bigger — and keep the bounded list if that deeper call fails.
        all_videos = get_profile_videos(tiktok_user)
        if all_videos is None:
            raise TikTokUnreachableError(
                f"TikTok profile @{tiktok_user} is unreachable after retries"
            )
        if len(all_videos) >= _PROFILE_BATCH:
            deeper = get_profile_videos(tiktok_user, end=None)
            if deeper:
                all_videos = deeper

        if min_ts is not None:
            all_videos = [v for v in all_videos if (v.get("timestamp") or 0) >= min_ts]

        eligible = [v for v in all_videos
                    if v["id"] not in already_posted and v["id"] not in exclude_ids]
        if not eligible:
            if i + 1 < len(sources):
                logger.info(
                    "[%s] @%s has no unposted videos left — slot 2 falling back to @%s",
                    channel_id, tiktok_user, sources[i + 1],
                )
            continue

        # Highest view_count first (unknown view counts sort last).
        eligible.sort(key=lambda v: (v.get("view_count") or 0), reverse=True)
        video = eligible[0]
        db.record_video_seen(channel_id, video, format_type="short")
        logger.info("[%s] Slot 2 most-popular pick from @%s: %s (%s views) | '%s'",
                    channel_id, tiktok_user, video["id"],
                    video.get("view_count"), video.get("title", ""))
        return video

    return None


def _pick_tiered_split_longform(channel: Dict[str, Any],
                                exclude_ids: Optional[set] = None) -> Optional[Dict[str, Any]]:
    """
    Video picker for tiered_split slot 2 (Longform).

    Selects the newest TikTok video that:
      - Is at least `longform_min_age_days` old (default 15) — avoids very recent content
        already handled by slot 1 as Shorts.
      - Has NOT already been uploaded as longform for this channel.
      - Has NOT been uploaded in ANY format (set allow_repost_other_format: true
        on the channel to allow re-posting old Shorts as longform, which is how
        85 duplicates were created — this creates the long
        version of videos the channel previously posted as Shorts).

    Fetches the FULL TikTok profile every time (required to surface older videos).
    Returns newest-first within the eligible pool.
    """
    channel_id = channel["id"]
    tiktok_user = channel["tiktok_username"]
    min_age_days = int(channel.get("longform_min_age_days", 15))
    exclude_ids = exclude_ids or set()

    # Age cutoff: video must have been posted on TikTok at least min_age_days ago.
    cutoff_ts = int((datetime.now(timezone.utc) - timedelta(days=min_age_days)).timestamp())

    # Check pending longform retries first.
    retries = db.get_videos_for_retry(channel_id, date.today())
    longform_retries = [r for r in retries
                        if (r.get("format_type") == "longform"
                            or "longform" in str(r.get("error_message", "")))
                        and r["tiktok_video_id"] not in exclude_ids]
    if longform_retries:
        logger.info("[%s] Found %d longform retry(s) due", channel_id, len(longform_retries))
        r = longform_retries[0]
        return {
            "id": r["tiktok_video_id"],
            "url": r.get("tiktok_url"),
            "title": r.get("tiktok_title"),
            "timestamp": r.get("tiktok_timestamp"),
        }

    # Fetch full profile — need old videos so can't use the fast 50-video batch.
    logger.info("[%s] tiered_split slot 2: fetching full TikTok profile @%s",
                channel_id, tiktok_user)
    all_videos = get_profile_videos(tiktok_user, end=None)
    if all_videos is None:
        raise TikTokUnreachableError(
            f"TikTok profile @{tiktok_user} is unreachable after retries"
        )

    # Get video IDs already uploaded as longform (the only exclusion for slot 2).
    # Any format counts: a video that already went out as a Short must not come
    # back as a longform. Re-posting old Shorts as longform was intentional once
    # and produced 85 duplicates on this channel; it is now opt-in per channel.
    if channel.get("allow_repost_other_format", False):
        already_longformed = db.get_longformed_video_ids(channel_id)
    else:
        already_longformed = db.get_posted_video_ids(channel_id, upload_mode="tiered_split")

    # Filter: must be old enough + not already longformed + not already tried this run.
    eligible = [
        v for v in all_videos
        if (v.get("timestamp") or 0) <= cutoff_ts
        and v["id"] not in already_longformed
        and v["id"] not in exclude_ids
    ]

    # TikTok returns newest-first, so eligible[0] is the newest video ≥ min_age_days old.
    if not eligible:
        logger.info("[%s] No eligible longform videos found (all ≥%d-day-old videos already longformed)",
                    channel_id, min_age_days)
        return None

    video = eligible[0]
    logger.info("[%s] tiered_split slot 2: selected video %s | '%s' (age cutoff %d days)",
                channel_id, video["id"], video.get("title", "")[:60], min_age_days)
    db.record_video_seen(channel_id, video, format_type="longform")
    return video


def _parse_min_upload_date(min_date_str: Optional[str]) -> Optional[int]:
    """Convert 'YYYY-MM-DD' string to a Unix timestamp int, or None if not set."""
    if not min_date_str:
        return None
    try:
        return int(datetime.strptime(min_date_str, "%Y-%m-%d").timestamp())
    except ValueError:
        logger.warning(
            "Invalid min_upload_date %r — expected YYYY-MM-DD format, ignoring filter",
            min_date_str,
        )
        return None


# ── Download ──────────────────────────────────────────────────────────────────

def _download_with_retry(channel: Dict[str, Any], video: Dict[str, Any],
                         dry_run: bool) -> Optional[Path]:
    """Attempt download once (yt-dlp has its own internal retries)."""
    if dry_run:
        logger.info("[DRY RUN] Skipping download for %s", video["id"])
        return DOWNLOADS_DIR / f"{video['id']}.mp4"   # fake path

    channel_dir = DOWNLOADS_DIR / channel["id"]
    return download_video(
        video_url=video["url"],
        video_id=video["id"],
        output_dir=channel_dir,
    )


def _handle_download_failure(channel: Dict[str, Any], video: Dict[str, Any],
                              error_msg: str, format_type: str = "short") -> None:
    today = date.today()
    db.mark_retry(
        channel_id=channel["id"],
        tiktok_video_id=video["id"],
        error_message=error_msg,
        next_retry_date=today + timedelta(days=1),
        max_retries=channel.get("max_retry_days", 3),
        format_type=format_type,
    )
    logger.warning("[%s] Video %s / %s queued for retry tomorrow: %s",
                   channel["id"], video["id"], format_type, error_msg)


# ── Upload ────────────────────────────────────────────────────────────────────

def _resolve_title(channel: Dict[str, Any], video: Dict[str, Any]) -> str:
    """
    Return the best available title for a YouTube upload.
    If the channel sets `fixed_title`, that exact title is used on EVERY upload
    (used for channels whose TikToks have no usable titles).
    Otherwise: use the TikTok title, or fall back to
        "{youtube_channel_name} — {Month DD, YYYY}"
    where the date is the TikTok video's upload date (or today if unknown).
    """
    fixed = (channel.get("fixed_title") or "").strip()
    if fixed:
        return fixed
    title = (video.get("title") or "").strip()
    if len(title) >= 5:
        return title
    # Build fallback: channel name + video date
    channel_name = channel.get("youtube_channel_name") or channel.get("id", "")
    ts = video.get("timestamp")
    if ts:
        video_date = date.fromtimestamp(ts).strftime("%B %d, %Y")
    else:
        video_date = date.today().strftime("%B %d, %Y")
    fallback = f"{channel_name} — {video_date}"
    logger.info(
        "[%s] No title for video %s — using fallback: '%s'",
        channel["id"], video["id"], fallback,
    )
    return fallback


def _upload_video(channel: Dict[str, Any], video: Dict[str, Any],
                  local_file: Path, is_short: bool, slot: int,
                  dry_run: bool, title_override: Optional[str] = None,
                  description_override: Optional[str] = None) -> Optional[str]:
    youtube = get_authenticated_client(
        credentials_file=channel["google_credentials_file"],
        token_file=channel["oauth_token_file"],
    )
    if is_short and not title_override and channel.get("ai_longform_metadata") and not dry_run:
        # A clip over 3 min becomes a normal LONG video on YouTube even through the Shorts
        # path -> it gets the AI title + description like every long upload (owner 2026-11-12).
        try:
            long_clip = (get_video_duration(local_file) or 0) > 180
        except Exception:  # noqa: BLE001
            long_clip = False
        if long_clip:
            title_override, description_override = _longform_metadata(channel, video, local_file, dry_run)
    # owner 19 Dec 2026: a long video without our thumbnail must not go Public. Channels whose custom
    # thumbnails are blocked (not phone-verified) have custom_thumbnails: false -> long uploads stay Private.
    try:
        is_long = (not is_short) or (get_video_duration(local_file) or 0) > 180
    except Exception:  # noqa: BLE001
        is_long = not is_short
    hold_private = bool(is_long and channel.get("custom_thumbnails") is False)
    yt_id = upload_video(
        youtube_client=youtube,
        video_path=local_file,
        title=title_override or _resolve_title(channel, video),
        # owner 2026-12-21: "shorts ka sirf title kafi hota hai description ki zrorat ni"
        description=("" if (is_short and channel.get("shorts_title_only"))
                     else (description_override or video.get("description") or "")),
        tags=list(channel.get("default_tags") or []),
        category_id=str(channel.get("youtube_category_id", "22")),
        is_short=is_short,
        description_footer=channel.get("description_footer", ""),
        publish_at=_get_publish_at(channel, slot),
        dry_run=dry_run,
        force_private=hold_private,
    )
    if hold_private and yt_id:
        logger.info("[%s] %s uploaded PRIVATE: channel cannot set custom thumbnails yet (custom_thumbnails: false)",
                    channel["id"], yt_id)
    if yt_id and not dry_run:
        # what this upload is made of, for reposts and later lookups (owner 2026-11-12)
        from . import catalog
        catalog.record(db._get_db_path(), yt_id, channel["id"], "short" if is_short else "longform",
                       title_override or _resolve_title(channel, video),
                       [{"id": video.get("id"), "caption": video.get("title"), "url": video.get("url"),
                         "seconds": video.get("duration")}])
    return yt_id


def _get_publish_at(channel: Dict[str, Any], slot: int) -> Optional[str]:
    """
    Always returns None — videos upload directly as Public.
    cron-job.org fires at the target slot_publish_times_utc time; the video
    goes live immediately when the workflow runs so YouTube's fresh-content
    boost fires at the right moment rather than during a private buffer window.
    """
    return None


def _handle_upload_failure(channel: Dict[str, Any], video: Dict[str, Any],
                            error_msg: str, format_type: str = "short") -> None:
    today = date.today()
    db.mark_retry(
        channel_id=channel["id"],
        tiktok_video_id=video["id"],
        error_message=error_msg,
        next_retry_date=today + timedelta(days=1),
        max_retries=channel.get("max_retry_days", 3),
        format_type=format_type,
    )


# ── viral_long_short (owner 2026-12-18, channel_1 / TikTok @thetacofiend) ─────────────
# One LONG video (the creator's original vertical clip over 3 min, uploaded as a normal long
# video) and one Short a day. Owner: "pehle viral videos upload kro aur latest ho, agr latest
# mein viral khatam ho jaye then popular se b sth sth krty rehna".
# Every day: clips of the last `recent_days` days that already reached the view bar, newest
# first; when none is left, the all-time most viewed clip above the floor. A new viral clip
# therefore always jumps the queue. Adverts are dropped by caption here and by Claude later.

# Not "giveaway"/"free merch": the creator's best clips are free-food buyouts for small vendors.
_AD_RE = re.compile(r"#ad\b|#sponsored|#partner\b|paid partnership|\bsponsored\b|#gifted|"
                    r"use (my )?code|promo code|discount code|link in (my )?bio|merch link|my merch|"
                    r"pre ?order|affiliate|% off", re.I)


_PROMO_CODE_RE = re.compile(r"\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{6,}\b")


def _caption_is_ad(channel: Dict[str, Any], text: str) -> bool:
    """Generic advert words + the channel's own (ad_words, case-insensitive) + capital promo codes
    like BFMBP15EUFY when ad_promo_codes is set (owner 2026-12-18, Caitlin: never ads)."""
    if _AD_RE.search(text):
        return True
    extra = channel.get("ad_words")
    if extra and re.search(extra, text, re.I):
        return True
    return bool(channel.get("ad_promo_codes") and _PROMO_CODE_RE.search(text))


def _viral_cfg(channel: Dict[str, Any]) -> Dict[str, Any]:
    cfg = {"slot_kinds": {1: "long", 2: "short"}, "recent_days": 45,
           "long_min_views": 200_000, "short_min_views": 200_000, "floor_views": 100_000,
           "short_min_seconds": 10}
    cfg.update(channel.get("viral") or {})
    cfg["slot_kinds"] = {int(k): v for k, v in cfg["slot_kinds"].items()}
    return cfg


def _slot_kind(channel: Dict[str, Any], slot: int) -> str:
    return _viral_cfg(channel)["slot_kinds"].get(int(slot), "short")


def _kind_ok(kind: str, dur, cfg: Dict[str, Any], max_short: float) -> bool:
    if not dur:
        return False
    if kind == "long":
        return float(dur) > max_short
    return cfg["short_min_seconds"] <= float(dur) <= max_short


def _source_catalog(channel: Dict[str, Any], user: str) -> list:
    """The creator's whole profile (ids, captions, lengths, views) saved in the repo, because
    GitHub runners often cannot page through a big TikTok profile. Live data overrides it."""
    path = channel.get("source_catalog")
    if not path:
        return []
    try:
        data = json.loads((Path(__file__).resolve().parent.parent / path).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[%s] source catalog %s unreadable: %s", channel["id"], path, exc)
        return []
    out = []
    for e in data:
        e = dict(e)
        e["id"] = str(e["id"])
        e.setdefault("url", f"https://www.tiktok.com/@{user}/video/{e['id']}")
        out.append(e)
    return out


def _pick_viral_long_short(channel: Dict[str, Any], slot: int,
                           exclude_ids: Optional[set] = None) -> Optional[Dict[str, Any]]:
    channel_id = channel["id"]
    exclude_ids = {str(x) for x in (exclude_ids or set())}
    cfg = _viral_cfg(channel)
    kind = _slot_kind(channel, slot)
    max_short = float(channel.get("shorts_max_seconds", 180))
    user = channel["tiktok_username"]

    pool: Dict[str, Dict[str, Any]] = {e["id"]: e for e in _source_catalog(channel, user)}
    n_cat = len(pool)
    live = get_profile_videos(user)
    if live is None and not pool:
        raise TikTokUnreachableError(f"TikTok profile @{user} is unreachable after retries")
    for e in live or []:
        vid = str(e["id"])
        pool[vid] = {**pool.get(vid, {}), **{k: v for k, v in e.items() if v is not None}, "id": vid}
    logger.info("[%s] slot %d (%s): %d clips known (%d live, %d from catalog)",
                channel_id, slot, kind, len(pool), len(live or []), n_cat)

    # A clip that failed before and is due again goes first (only if it fits this slot).
    for r in db.get_videos_for_retry(channel_id, date.today()):
        vid = str(r["tiktok_video_id"])
        e = pool.get(vid)
        if vid in exclude_ids or e is None or not _kind_ok(kind, e.get("duration"), cfg, max_short):
            continue
        logger.info("[%s] slot %d: retrying %s", channel_id, slot, vid)
        return {**e, "url": r.get("tiktok_url") or e.get("url"),
                "title": r.get("tiktok_title") or e.get("title")}

    posted = {str(x) for x in db.get_posted_video_ids(channel_id, upload_mode="viral_long_short")}
    min_views = cfg["long_min_views"] if kind == "long" else cfg["short_min_views"]
    now = time.time()
    cands = [e for e in pool.values()
             if e["id"] not in posted and e["id"] not in exclude_ids
             and _kind_ok(kind, e.get("duration"), cfg, max_short)
             and not _caption_is_ad(channel, f"{e.get('title') or ''} {e.get('description') or ''}")]
    recent = [e for e in cands if (e.get("view_count") or 0) >= min_views
              and now - (e.get("timestamp") or 0) <= cfg["recent_days"] * 86400]
    if recent:
        recent.sort(key=lambda e: e.get("timestamp") or 0, reverse=True)
        video, why = recent[0], "recent viral"
    else:
        popular = [e for e in cands if (e.get("view_count") or 0) >= cfg["floor_views"]]
        if not popular:
            logger.info("[%s] slot %d: no %s clip left above %d views", channel_id, slot, kind,
                        cfg["floor_views"])
            return None
        popular.sort(key=lambda e: e.get("view_count") or 0, reverse=True)
        video, why = popular[0], "most viewed"
    db.record_video_seen(channel_id, video, format_type="longform" if kind == "long" else "short")
    logger.info("[%s] slot %d %s pick (%s): %s | %s views | %ss | %d days old | '%s'",
                channel_id, slot, kind, why, video["id"], video.get("view_count"), video.get("duration"),
                int((now - (video.get("timestamp") or now)) / 86400), (video.get("title") or "")[:80])
    return video


def _run_viral_long_short(channel, video, slot, run_id, dry_run, result):
    channel_id = channel["id"]
    kind = _slot_kind(channel, slot)
    fmt = "longform" if kind == "long" else "short"

    local_file = _download_with_retry(channel, video, dry_run)
    if local_file is None:
        _handle_download_failure(channel, video, "Download failed after retries", format_type=fmt)
        db.finish_run(run_id, "failed", error_message="Download failed")
        result["status"] = "failed"
        result["error"] = "Download failed"
        return

    def _skip(reason):
        db.mark_skipped(channel_id, video, reason=reason, format_type=fmt)
        cleanup_download(local_file)
        db.finish_run(run_id, "skipped")
        result["status"] = "failed"
        result["error"] = reason
        result["retry_next_candidate"] = True

    title = desc = None
    if not dry_run:
        dur = get_video_duration(local_file) or video.get("duration") or 0
        if not _kind_ok(kind, dur, _viral_cfg(channel), float(channel.get("shorts_max_seconds", 180))):
            return _skip(f"length {float(dur):.0f}s does not fit the {kind} slot")
        lang = channel.get("ai_longform_metadata")
        transcript = None
        if kind == "long" and channel.get("ai_meta_transcript"):
            # what she says is the truth about the story (owner rules for Caitlin's long titles)
            try:
                from . import transcribe
                transcript = transcribe.text(transcribe.words(local_file, video["id"]))
            except Exception as exc:  # noqa: BLE001 - titles then come from frames + caption only
                logger.warning("[%s] transcript failed: %s", channel_id, str(exc)[:200])
        if lang:
            from . import ai_metadata
            try:
                meta = ai_metadata.write(local_file, video.get("title") or "", lang, channel_id, video["id"],
                                         db._get_db_path(), niche=channel.get("ai_niche"), kind=kind,
                                         transcript=transcript, skip_rules=channel.get("ai_skip_rules"))
            except ai_metadata.ClaudeUnavailable as exc:
                # owner 2026-12-19: no upload without Claude's supervision; the retry job tries again
                logger.error("[%s] Claude unavailable (API key and subscription) - nothing uploaded: %s",
                             channel_id, exc)
                cleanup_download(local_file)
                db.finish_run(run_id, "failed", error_message="Claude unavailable")
                result["status"] = "failed"
                result["error"] = "Claude unavailable - no upload without AI supervision"
                return
            if meta and meta.get("is_ad"):
                logger.info("[%s] Claude says %s is an advert - skipping it", channel_id, video["id"])
                return _skip("advert / sponsored clip (Claude)")
            if meta and not meta.get("worth_uploading", True):
                logger.info("[%s] Claude passes on %s: %s", channel_id, video["id"], meta.get("why"))
                return _skip(f"Claude: not worth uploading - {meta.get('why', '')[:150]}")
            if meta:
                title, desc = meta["title"], meta["description"]

    youtube_id = _upload_video(channel, video, local_file, kind == "short", slot, dry_run,
                               title_override=title, description_override=desc)
    if youtube_id:
        if not dry_run:
            db.mark_uploaded(channel_id, video["id"], youtube_id, format_type=fmt,
                             tiktok_url=video.get("url"), tiktok_title=video.get("title"),
                             tiktok_timestamp=video.get("timestamp"))
            db.finish_run(run_id, "success", videos_uploaded=1)
        else:
            db.finish_run(run_id, "dry_run", videos_uploaded=0)
        cleanup_download(local_file)
        result["status"] = "success"
        result["video_uploaded"] = title or video.get("title", video["id"])
        result["youtube_url"] = f"https://www.youtube.com/watch?v={youtube_id}"
        logger.info("[%s] Uploaded %s: %s", channel_id, kind, result["youtube_url"])
    else:
        _handle_upload_failure(channel, video, "Upload returned no video ID", format_type=fmt)
        db.finish_run(run_id, "failed", error_message="Upload returned no video ID")
        result["status"] = "failed"
        result["error"] = "Upload returned no video ID"


# ── long_alternate (owner 2026-12-19, channel_4 AYA) ──────────────────────────────────
# One LONG video a day (>= min_seconds, original 9:16, 1080p). Days alternate: LATEST (newest
# unposted clip) and POPULAR (most viewed unposted clip), exactly like the manual uploads that
# grew the channel. Adverts are skipped (caption words + Claude check).

def _alt_cfg(channel: Dict[str, Any]) -> Dict[str, Any]:
    cfg = {"min_seconds": 180, "start_date": "2026-12-19", "start_kind": "popular",
           "latest_requires_1080": True}
    cfg.update(channel.get("alternate") or {})
    return cfg


def _alt_kind(channel: Dict[str, Any], day: Optional[date] = None) -> str:
    cfg = _alt_cfg(channel)
    start = date.fromisoformat(str(cfg["start_date"]))
    first = cfg["start_kind"]
    other = "latest" if first == "popular" else "popular"
    forced = os.environ.get("FORCE_KIND")
    if forced in ("latest", "popular"):
        return forced
    return first if ((day or date.today()) - start).days % 2 == 0 else other


def _pick_long_alternate(channel: Dict[str, Any], slot: int,
                         exclude_ids: Optional[set] = None) -> Optional[Dict[str, Any]]:
    channel_id = channel["id"]
    exclude_ids = {str(x) for x in (exclude_ids or set())}
    cfg = _alt_cfg(channel)
    kind = _alt_kind(channel)
    user = channel["tiktok_username"]

    pool: Dict[str, Dict[str, Any]] = {e["id"]: e for e in _source_catalog(channel, user)}
    n_cat = len(pool)
    live = get_profile_videos(user, secuid=channel.get("tiktok_secuid"))
    if live is None and not pool:
        raise TikTokUnreachableError(f"TikTok profile @{user} is unreachable after retries")
    for e in live or []:
        vid = str(e["id"])
        pool[vid] = {**pool.get(vid, {}), **{k: v for k, v in e.items() if v is not None}, "id": vid}
    for e in pool.values():   # secUid listings give odd profile URLs; use the plain video URL
        e["url"] = f"https://www.tiktok.com/@{user}/video/{e['id']}"
    logger.info("[%s] %s day: %d clips known (%d live, %d from catalog)",
                channel_id, kind, len(pool), len(live or []), n_cat)

    def fits(e):
        try:
            return float(e.get("duration") or 0) >= float(cfg["min_seconds"])
        except (TypeError, ValueError):
            return False

    for r in db.get_videos_for_retry(channel_id, date.today()):
        vid = str(r["tiktok_video_id"])
        e = pool.get(vid)
        if vid in exclude_ids or e is None or not fits(e):
            continue
        logger.info("[%s] retrying %s", channel_id, vid)
        return {**e, "title": r.get("tiktok_title") or e.get("title")}

    posted = {str(x) for x in db.get_posted_video_ids(channel_id, upload_mode="long_alternate")}

    def in_season(e):
        # off_season: [{pattern, months}] - a clip matching pattern is used only in those months
        txt = f"{e.get('title') or ''} {e.get('description') or ''}"
        for rule in channel.get("off_season") or []:
            if re.search(rule["pattern"], txt) and date.today().month not in rule.get("months", []):
                return False
        return True

    cands = [e for e in pool.values()
             if e["id"] not in posted and e["id"] not in exclude_ids and fits(e) and in_season(e)
             and not _caption_is_ad(channel, f"{e.get('title') or ''} {e.get('description') or ''}")]
    if not cands:
        logger.info("[%s] no unposted clip of %ss+ left", channel_id, cfg["min_seconds"])
        return None
    if kind == "latest":
        cands.sort(key=lambda e: int(e.get("timestamp") or 0), reverse=True)
    else:
        cands.sort(key=lambda e: int(e.get("view_count") or 0), reverse=True)
    video = cands[0]
    db.record_video_seen(channel_id, video, format_type="longform")
    logger.info("[%s] %s pick: %s | %s views | %ss | %d days old | '%s'", channel_id, kind,
                video["id"], video.get("view_count"), video.get("duration"),
                int((time.time() - int(video.get("timestamp") or time.time())) / 86400),
                (video.get("title") or "")[:80])
    return video


def _run_long_alternate(channel, video, slot, run_id, dry_run, result):
    channel_id = channel["id"]
    cfg = _alt_cfg(channel)
    kind = _alt_kind(channel)

    local_file = None
    if not dry_run:
        from .tiktok_downloader import download_video_hq
        local_file, note = download_video_hq(video["url"], video["id"], DOWNLOADS_DIR)
        if local_file is None and note == "no_1080" and kind == "latest" and cfg.get("latest_requires_1080"):
            # Not skipped for good: TikTok adds the 1080p version a little later.
            logger.info("[%s] %s has no 1080p yet - passing it over today", channel_id, video["id"])
            db.finish_run(run_id, "skipped")
            result["status"] = "failed"
            result["error"] = "no 1080p yet"
            result["retry_next_candidate"] = True
            return
        if local_file is None:
            logger.info("[%s] 1080p path gave '%s' - normal download", channel_id, note)
    if local_file is None:
        local_file = _download_with_retry(channel, video, dry_run)
    if local_file is None:
        _handle_download_failure(channel, video, "Download failed after retries", format_type="longform")
        db.finish_run(run_id, "failed", error_message="Download failed")
        result["status"] = "failed"
        result["error"] = "Download failed"
        return

    def _skip(reason):
        db.mark_skipped(channel_id, video, reason=reason, format_type="longform")
        cleanup_download(local_file)
        db.finish_run(run_id, "skipped")
        result["status"] = "failed"
        result["error"] = reason
        result["retry_next_candidate"] = True

    title = desc = None
    if not dry_run:
        dur = get_video_duration(local_file) or video.get("duration") or 0
        if float(dur) < float(cfg["min_seconds"]):
            return _skip(f"length {float(dur):.0f}s is under {cfg['min_seconds']}s")
        lang = channel.get("ai_longform_metadata")
        transcript = None
        if channel.get("ai_meta_transcript"):
            # her own words tell the story (and the words file is reused by shorts_from_long.py)
            try:
                from . import transcribe
                transcript = transcribe.text(transcribe.words(local_file, video["id"]))
            except Exception as exc:  # noqa: BLE001 - titles then come from frames + caption only
                logger.warning("[%s] transcript failed: %s", channel_id, str(exc)[:200])
        if lang:
            from . import ai_metadata
            try:
                meta = ai_metadata.write(local_file, video.get("title") or "", lang, channel_id, video["id"],
                                         db._get_db_path(), niche=channel.get("ai_niche"), kind="long",
                                         model=channel.get("ai_meta_model"),
                                         n_frames=channel.get("ai_meta_frames"),
                                         skip_rules=channel.get("ai_skip_rules"),
                                         width=channel.get("ai_meta_width"), transcript=transcript)
            except ai_metadata.ClaudeUnavailable as exc:
                # owner 2026-12-19: no upload without Claude's supervision; the retry job tries again
                logger.error("[%s] Claude unavailable (API key and subscription) - nothing uploaded: %s",
                             channel_id, exc)
                cleanup_download(local_file)
                db.finish_run(run_id, "failed", error_message="Claude unavailable")
                result["status"] = "failed"
                result["error"] = "Claude unavailable - no upload without AI supervision"
                return
            if meta.get("is_ad"):
                logger.info("[%s] Claude says %s is an advert - skipping it", channel_id, video["id"])
                return _skip("advert / sponsored clip (Claude)")
            if not meta.get("worth_uploading", True):
                logger.info("[%s] Claude passes over %s: %s", channel_id, video["id"], meta.get("why"))
                return _skip(f"Claude: not worth uploading - {meta.get('why', '')[:150]}")
            title, desc = meta["title"], meta["description"]

    youtube_id = _upload_video(channel, video, local_file, False, slot, dry_run,
                               title_override=title, description_override=desc)
    if youtube_id:
        if not dry_run:
            db.mark_uploaded(channel_id, video["id"], youtube_id, format_type="longform",
                             tiktok_url=video.get("url"), tiktok_title=video.get("title"),
                             tiktok_timestamp=video.get("timestamp"))
            db.finish_run(run_id, "success", videos_uploaded=1)
        else:
            db.finish_run(run_id, "dry_run", videos_uploaded=0)
        cleanup_download(local_file)
        result["status"] = "success"
        result["video_uploaded"] = title or video.get("title", video["id"])
        result["youtube_url"] = f"https://www.youtube.com/watch?v={youtube_id}"
        logger.info("[%s] Uploaded %s long video: %s", channel_id, kind, result["youtube_url"])
    else:
        _handle_upload_failure(channel, video, "Upload returned no video ID", format_type="longform")
        db.finish_run(run_id, "failed", error_message="Upload returned no video ID")
        result["status"] = "failed"
        result["error"] = "Upload returned no video ID"
