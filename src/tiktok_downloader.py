"""
TikTok scraping and downloading via yt-dlp.
Watermark removal is handled by preferring the 'download_addr' format over 'play_addr'.
Never raises â€” returns None on failure so channel_runner can decide retry logic.
"""

import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional, List, Dict, Any

import yt_dlp

logger = logging.getLogger(__name__)

# Format selector that picks the clean (non-watermarked) stream.
#
# yt-dlp TikTok extractor exposes two format families:
#   format_id^=play     â†’ play_addr / play_addr_h264 / play_addr_bytevc1 / play
#                          These are the raw stream URLs â€” NO watermark.
#   format_id^=download â†’ download_addr / download
#                          These are TikTok's "Save Video" URLs â€” explicitly
#                          labeled 'watermarked' in yt-dlp and given preference: -2.
#
# Root cause of historical watermark bug: the old selector used format_id^=download
# which yt-dlp EXPLICITLY marks as watermarked (format_note='watermarked', pref=-2).
# Japanese channels were unaffected because their creators have TikTok downloads
# disabled â†’ no 'download' format exists for them â†’ selector fell through to
# best[ext=mp4] â†’ picked 'play' (clean). Western creators (Raven, Aivanna) have
# downloads enabled â†’ 'download' format was found first â†’ watermarked.
#
# Fix: always prefer format_id^=play. Falls back to best[ext=mp4] (which also
# picks play over download due to play's higher preference score).
#
# Priority order:
#   1. Clean video-only + separate audio (ideal, merges via ffmpeg)
#   2. Clean combined mp4 (audio+video â€” used when no separate audio stream)
#   3. Any clean combined format (non-mp4 fallback)
#   4. Best mp4 (no explicit filter â€” play still wins via preference score)
#   5. Absolute fallback
# EVERY fallback requires vcodec!=none. Without that, a TikTok photo/slideshow
# post (which has only an audio track, and is sometimes served under a /video/
# URL so the /photo/ filter misses it) falls through to the audio-only format:
# yt-dlp then "succeeds" writing a .mp3 and the caller finds no video file.
# Requiring a video stream makes such posts fail cleanly so the candidate loop
# can skip to the next video.
_WATERMARK_FREE_FORMAT = (
    "bestvideo[format_id^=play][ext=mp4]+bestaudio"
    "/best[format_id^=play][ext=mp4][vcodec!=none]"
    "/best[format_id^=play][vcodec!=none]"
    # TikTok's bytevc1/h265 renditions advertise acodec=aac but download VIDEO-ONLY,
    # which silently produced muted uploads. The h264 variants do carry audio and are
    # also the higher-bitrate rendition, so prefer them before the generic best.
    "/best[format_id^=h264][ext=mp4][vcodec!=none]"
    "/best[ext=mp4][vcodec!=none]"
    "/best[vcodec!=none]"
)

# Used to re-download when the first attempt lands a silent (video-only) file.
_AUDIO_SAFE_FORMAT = (
    "best[format_id^=h264][ext=mp4][vcodec!=none]"
    "/bestvideo[ext=mp4]+bestaudio"
    "/best[vcodec!=none][acodec!=none]"
)


_FETCH_RETRIES = 3
_DOWNLOAD_ATTEMPTS = 3       # per video — TikTok rejects requests at random
_DOWNLOAD_RETRY_WAIT = 4     # seconds, grows with each attempt
_FETCH_RETRY_BASE_WAIT = 2   # seconds, doubles each attempt
_PROFILE_BATCH = 150         # default fetch limit — covers a whole profile, so the
                             # unbounded fallback (which TikTok blocks on CI runners)
                             # is rarely needed


def get_profile_videos(tiktok_username: str,
                       end: Optional[int] = _PROFILE_BATCH,
                       secuid: Optional[str] = None) -> Optional[List[Dict[str, Any]]]:
    """
    Fetch video metadata from a public TikTok profile.
    Returns:
      - List of video dicts sorted newest-first on success (may be empty if no videos)
      - None if the profile could not be fetched after all retries (network/TikTok error)
        â€” callers must treat None as an alert-worthy failure, not just "no content"
    Does NOT download â€” just lists metadata.

    Args:
      end: Stop after this many videos (newest-first). Pass None to fetch all.
           Defaults to _PROFILE_BATCH (50) â€” callers fall back to None when needed.
    """
    # A profile with embedding disabled cannot be listed by handle ("Unable to extract
    # secondary user ID"); yt-dlp lists it by its secUid instead (channels.yaml tiktok_secuid).
    url = f"tiktokuser:{secuid}" if secuid else f"https://www.tiktok.com/@{tiktok_username}"
    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",   # list without downloading
        "ignoreerrors": True,
        "skip_download": True,
    }
    if end is not None:
        ydl_opts["playlistend"] = end
    _inject_cookies(ydl_opts)
    _inject_impersonate(ydl_opts)

    logger.info("Fetching video list from TikTok: @%s", tiktok_username)
    info = None
    for attempt in range(1, _FETCH_RETRIES + 1):
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if info and info.get("entries"):
                break   # success — exit retry loop
            # ignoreerrors=True turns TikTok's random rejections into an empty result
            # rather than an exception; treat it as a failed attempt, not an empty profile
            if attempt < _FETCH_RETRIES:
                wait = _FETCH_RETRY_BASE_WAIT ** attempt
                logger.warning("TikTok returned no entries for @%s (attempt %d/%d) — "
                               "retrying in %ds", tiktok_username, attempt, _FETCH_RETRIES, wait)
                time.sleep(wait)
                continue
            break
        except Exception as exc:
            # Safety net: if impersonation itself is the problem, disable it and
            # retry immediately â€” impersonation must never be the cause of a miss.
            if _is_impersonate_error(exc) and ydl_opts.pop("impersonate", None) is not None:
                logger.warning("Impersonation failed for @%s â€” retrying without it",
                               tiktok_username)
                continue
            if attempt < _FETCH_RETRIES:
                wait = _FETCH_RETRY_BASE_WAIT ** attempt
                logger.warning(
                    "TikTok fetch attempt %d/%d failed for @%s, retrying in %ds: %s",
                    attempt, _FETCH_RETRIES, tiktok_username, wait, exc,
                )
                time.sleep(wait)
            else:
                logger.error(
                    "TikTok fetch failed for @%s after %d attempts â€” profile may be "
                    "blocked or unreachable: %s",
                    tiktok_username, _FETCH_RETRIES, exc,
                )
                return None   # â† distinct from empty profile

    if not info or "entries" not in info:
        logger.warning("No entries returned for @%s â€” profile is empty or private", tiktok_username)
        return []   # â† accessible but empty

    videos = []
    photo_skipped = 0
    for entry in info.get("entries") or []:
        if not entry:
            continue
        url = entry.get("url") or entry.get("webpage_url") or ""
        # TikTok photo/slideshow posts use a /photo/ URL and have NO downloadable video
        # stream â€” yt-dlp errors on them ("Unexpected response from webpage request").
        # Drop them at the source so they never get selected, jam a slot, or burn
        # retries. Applies to every channel automatically.
        if "/photo/" in url:
            photo_skipped += 1
            continue
        videos.append({
            "id": entry.get("id"),
            "url": url,
            "title": _clean_title(entry.get("title") or ""),
            "description": entry.get("description") or "",
            "timestamp": entry.get("timestamp"),        # Unix epoch
            "duration": entry.get("duration"),          # seconds
            "view_count": entry.get("view_count"),      # TikTok play count (popularity)
            "width": entry.get("width"),
            "height": entry.get("height"),
        })

    # Newest first â€” this is the posting priority order
    videos.sort(key=lambda v: v.get("timestamp") or 0, reverse=True)
    if photo_skipped:
        logger.info("Skipped %d photo/slideshow post(s) on @%s (not downloadable as video)",
                    photo_skipped, tiktok_username)
    logger.info("Found %d video(s) on @%s profile", len(videos), tiktok_username)
    return videos


def _has_audio_stream(file_path: Path) -> Optional[bool]:
    """
    True/False when ffprobe could inspect the file, None if ffprobe is unavailable.
    TikTok metadata cannot be trusted: bytevc1 formats report acodec=aac yet download
    with no audio track at all, which silently produces muted uploads.
    """
    probe = shutil.which("ffprobe")
    if not probe:
        return None
    try:
        out = subprocess.run(
            [probe, "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=index", "-of", "csv=p=0", str(file_path)],
            capture_output=True, text=True, timeout=60,
        )
    except Exception as exc:  # noqa: BLE001 - never block a download on probing
        logger.warning("ffprobe failed on %s (%s) - skipping audio check",
                       file_path.name, exc)
        return None
    return bool(out.stdout.strip())


def _redownload_with_audio(video_url: str, video_id: str, output_dir: Path,
                           base_opts: dict, silent_file: Path) -> Optional[Path]:
    """Second attempt with a format known to carry audio. Returns the new file, or
    None if the retry also produced a silent/missing file."""
    silent_file.unlink(missing_ok=True)
    opts = dict(base_opts)
    opts["format"] = _AUDIO_SAFE_FORMAT
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(video_url, download=True)
    except Exception as exc:  # noqa: BLE001
        logger.error("[%s] Audio-safe re-download failed: %s", video_id, exc)
        return None
    for ext in ("mp4", "webm", "mkv"):
        candidate = output_dir / f"{video_id}.{ext}"
        if candidate.exists() and candidate.stat().st_size > 0:
            if _has_audio_stream(candidate) is False:
                logger.error("[%s] Re-download still has no audio", video_id)
                return None
            logger.info("[%s] Re-downloaded WITH audio: %s (%.1f MB)", video_id,
                        candidate.name, candidate.stat().st_size / 1_048_576)
            return candidate
    return None


def download_video(video_url: str, video_id: str, output_dir: Path) -> Optional[Path]:
    """
    Download one TikTok video without watermark.
    Returns the local file path on success, None on failure.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    output_template = str(output_dir / f"{video_id}.%(ext)s")

    ydl_opts = {
        "format": _WATERMARK_FREE_FORMAT,
        "outtmpl": output_template,
        "merge_output_format": "mp4",
        "quiet": False,
        "no_warnings": False,
        "retries": 3,
        "fragment_retries": 5,
        "socket_timeout": 30,
        "ignoreerrors": False,
        # Needed for some TikTok region restrictions
        "geo_bypass": True,
    }
    _inject_cookies(ydl_opts)
    _inject_impersonate(ydl_opts)

    logger.info("Downloading TikTok video %s", video_id)
    # TikTok rejects a share of requests at random since 2026-08-14 — the same video
    # fails once and extracts fine seconds later — so one shot per video threw away
    # videos that were perfectly downloadable. Try a few times before giving up; the
    # impersonation fallback is folded into the same loop.
    last_exc = None
    for attempt in range(1, _DOWNLOAD_ATTEMPTS + 1):
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(video_url, download=True)
                if not info:
                    logger.error("yt-dlp returned no info for %s", video_id)
                    return None
            break
        except yt_dlp.utils.DownloadError as exc:
            last_exc = exc
            if _is_impersonate_error(exc) and ydl_opts.pop("impersonate", None) is not None:
                logger.warning("Impersonation failed for %s — retrying without it", video_id)
                continue
            if attempt < _DOWNLOAD_ATTEMPTS and "Unexpected response" in str(exc):
                wait = _DOWNLOAD_RETRY_WAIT * attempt
                logger.warning("TikTok rejected %s (attempt %d/%d) — retrying in %ds",
                               video_id, attempt, _DOWNLOAD_ATTEMPTS, wait)
                time.sleep(wait)
                continue
            logger.error("Download failed for %s: %s", video_id, exc)
            return None
        except Exception as exc:
            logger.error("Unexpected error downloading %s: %s", video_id, exc)
            return None
    else:
        logger.error("Download failed for %s after %d attempts: %s",
                     video_id, _DOWNLOAD_ATTEMPTS, last_exc)
        return None

    # Locate the output file (ext could be mp4 or webm)
    for ext in ("mp4", "webm", "mkv"):
        candidate = output_dir / f"{video_id}.{ext}"
        if candidate.exists() and candidate.stat().st_size > 0:
            logger.info("Downloaded: %s (%.1f MB)", candidate.name,
                        candidate.stat().st_size / 1_048_576)
            if _has_audio_stream(candidate) is False:
                logger.warning("[%s] Downloaded file has NO audio track - retrying "
                               "with an audio-safe format", video_id)
                recovered = _redownload_with_audio(video_url, video_id, output_dir,
                                                   ydl_opts, candidate)
                if recovered is not None:
                    return recovered
                logger.error("[%s] Could not obtain a version with audio - refusing "
                             "to upload a silent video", video_id)
                return None
            return candidate

    logger.error("Download reported success but no output file found for %s", video_id)
    return None


def is_watermarked(file_path: Path) -> bool:
    """
    Heuristic: if the filename contains 'watermark' the downloader picked the wrong format.
    yt-dlp shouldn't produce such files with our format selector, but we check anyway.
    """
    return "watermark" in file_path.name.lower()


def is_short_video(duration: Optional[float], width: Optional[int],
                   height: Optional[int], max_seconds: int = 180) -> bool:
    """True if video qualifies as a YouTube Short (vertical + under max_seconds)."""
    vertical = (height or 0) > (width or 0)
    short_enough = (duration or 999) <= max_seconds
    return vertical and short_enough


def cleanup_download(file_path: Path) -> None:
    """Delete a downloaded video file. Safe to call even if file is gone."""
    try:
        if file_path.exists():
            file_path.unlink()
            logger.debug("Deleted local file: %s", file_path)
    except Exception as exc:
        logger.warning("Could not delete %s: %s", file_path, exc)


def cleanup_stale_downloads(output_dir: Path, max_age_days: int = 7) -> None:
    """Remove any video files older than max_age_days to prevent disk bloat."""
    from datetime import datetime, timedelta
    cutoff = datetime.utcnow() - timedelta(days=max_age_days)
    if not output_dir.exists():
        return
    for f in output_dir.iterdir():
        if f.suffix in (".mp4", ".webm", ".mkv"):
            modified = datetime.utcfromtimestamp(f.stat().st_mtime)
            if modified < cutoff:
                f.unlink()
                logger.info("Purged stale download: %s", f.name)


def _inject_cookies(ydl_opts: dict) -> None:
    """Add cookiefile to yt-dlp opts if TIKTOK_COOKIES_FILE env var is set."""
    cookies_file = os.environ.get("TIKTOK_COOKIES_FILE")
    if cookies_file and Path(cookies_file).exists():
        ydl_opts["cookiefile"] = cookies_file
        logger.debug("Using TikTok cookies from %s", cookies_file)
    # Since 2026-08-14 TikTok answers requests with no Referer with a bot-challenge
    # page, and yt-dlp fails with "Unexpected response from webpage request" on every
    # video (yt-dlp issue #17403). A Referer is what the fix in PR #17437 adds; sending
    # it here restores extraction on the stable release we already run.
    ydl_opts.setdefault("http_headers", {})["Referer"] = "https://www.tiktok.com/"


# Module-level cache for the resolved impersonate target.
# Sentinel "unset" = not computed yet; None = no backend/target available.
_IMPERSONATE_TARGET = "unset"


def _resolve_impersonate_target():
    """
    Return a concrete, AVAILABLE ImpersonateTarget (prefer Chrome), or None.

    We enumerate the targets yt-dlp actually has registered for the installed
    curl_cffi backend instead of guessing a name like "chrome" â€” guessing fails
    hard at request time with 'Impersonate target X is not available' when the
    backend exposes only versioned names (e.g. chrome136). If curl_cffi is the
    wrong version (yt-dlp only supports 0.5.10 / 0.10.xâ€“0.14.x) the registered
    list is empty and we return None so callers run without impersonation rather
    than crashing. Result is cached â€” enumeration builds a throwaway YoutubeDL.
    """
    global _IMPERSONATE_TARGET
    if _IMPERSONATE_TARGET != "unset":
        return _IMPERSONATE_TARGET
    target = None
    try:
        import curl_cffi  # noqa: F401 â€” presence check for the impersonation backend
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
            available = [t for (t, _rh) in ydl._get_available_impersonate_targets()]
        if available:
            chrome = [t for t in available
                      if (getattr(t, "client", "") or "").lower().startswith("chrome")]
            target = (chrome or available)[0]
    except Exception as exc:
        logger.debug("Could not resolve impersonate target: %s", exc)
        target = None
    _IMPERSONATE_TARGET = target
    logger.info("TikTok impersonation: %s",
                target if target is not None else "disabled (no compatible backend)")
    return target


def _inject_impersonate(ydl_opts: dict) -> None:
    """
    Add an available browser-impersonation target to yt-dlp opts.

    Fixes 'Unable to extract universal data for rehydration' / 'no impersonate
    target available' that TikTok triggers for non-browser clients. Safe no-op if
    no compatible target exists.
    """
    target = _resolve_impersonate_target()
    if target is not None:
        ydl_opts["impersonate"] = target


def _is_impersonate_error(exc: Exception) -> bool:
    """True if an exception looks like an impersonation-target failure."""
    return "impersonate" in str(exc).lower()


def _clean_title(title: str) -> str:
    """Strip common TikTok junk from titles before storing."""
    # TikTok sometimes sets title to the username or a hashtag dump; keep as-is.
    return title.strip()


# ── 1080p download (AYA, owner rule 13 Nov 2026: best quality, original 9:16) ────────────
# TikTok offers 1080p only as bytevc1 (HEVC) VIDEO-ONLY; the h264 720p rendition carries the
# audio. Download both and mux them without re-encoding (-c copy, hvc1 tag) -> 1080x1920 file.
_HQ_VIDEO_FORMAT = "bestvideo[format_id^=bytevc1_1080p]/best[format_id^=bytevc1_1080p]"
_HQ_AUDIO_FORMAT = ("best[format_id^=h264_720p][vcodec!=none]/best[format_id^=h264][vcodec!=none]"
                    "/best[format_id^=play][vcodec!=none]")


def _ydl_get(video_url: str, fmt: str, outtmpl: str) -> Optional[Path]:
    opts = {"format": fmt, "outtmpl": outtmpl, "quiet": True, "no_warnings": True,
            "retries": 3, "fragment_retries": 5, "socket_timeout": 30, "geo_bypass": True}
    _inject_cookies(opts)
    _inject_impersonate(opts)
    last = None
    for attempt in range(1, _DOWNLOAD_ATTEMPTS + 1):
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(video_url, download=True)
            if info:
                path = Path(ydl.prepare_filename(info))
                if path.exists() and path.stat().st_size > 0:
                    return path
                for p in Path(outtmpl).parent.glob(Path(outtmpl).name.replace("%(ext)s", "*")):
                    if p.stat().st_size > 0:
                        return p
            return None
        except yt_dlp.utils.DownloadError as exc:
            last = exc
            if "Requested format is not available" in str(exc):
                raise
            if _is_impersonate_error(exc) and opts.pop("impersonate", None) is not None:
                continue
            time.sleep(_DOWNLOAD_RETRY_WAIT * attempt)
    logger.warning("download failed after %d attempts: %s", _DOWNLOAD_ATTEMPTS, last)
    return None


def download_video_hq(video_url: str, video_id: str, output_dir: Path):
    """Return (path, note). note = "1080" on success, "no_1080" when TikTok has no 1080p
    rendition (yet), "failed" when the HQ path broke (caller falls back to download_video)."""
    import subprocess
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        v = _ydl_get(video_url, _HQ_VIDEO_FORMAT, str(output_dir / f"{video_id}_v.%(ext)s"))
    except yt_dlp.utils.DownloadError:
        return None, "no_1080"
    except Exception as exc:  # noqa: BLE001
        logger.warning("[%s] 1080p video track failed: %s", video_id, exc)
        return None, "failed"
    if v is None:
        return None, "failed"
    try:
        a = _ydl_get(video_url, _HQ_AUDIO_FORMAT, str(output_dir / f"{video_id}_a.%(ext)s"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[%s] audio track failed: %s", video_id, exc)
        a = None
    if a is None:
        v.unlink(missing_ok=True)
        return None, "failed"
    out = output_dir / f"{video_id}.mp4"
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(v), "-i", str(a), "-map", "0:v:0",
                        "-map", "1:a:0", "-c", "copy", "-tag:v", "hvc1", "-movflags", "+faststart",
                        str(out)], capture_output=True, text=True)
    v.unlink(missing_ok=True)
    a.unlink(missing_ok=True)
    if r.returncode != 0 or not out.exists() or _has_audio_stream(out) is False:
        logger.warning("[%s] 1080p mux failed: %s", video_id, (r.stderr or "")[-300:])
        out.unlink(missing_ok=True)
        return None, "failed"
    logger.info("[%s] Downloaded 1080p (HEVC + AAC mux): %.1f MB", video_id, out.stat().st_size / 1_048_576)
    return out, "1080"
