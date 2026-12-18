"""AI title + description for long-form uploads (owner rule 2026-11-12: long videos only).

Claude looks at a few small frames of the clip and the TikTok caption, then writes a
YouTube-style title and description in the channel's language. Kept cheap: 8 frames at
384 px, Sonnet, medium effort, short output (~$0.01 per video). Any failure returns None and
the upload falls back to the TikTok caption, so an upload is never blocked.

Channel config: ai_longform_metadata: Japanese / English   (language; unset = off)
"""
import base64
import json
import logging
import os
import sqlite3
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

MODEL = "claude-sonnet-5-5"
N_FRAMES = 8

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["what_happens", "is_ad", "worth_uploading", "why", "title", "description"],
    "properties": {
        "what_happens": {"type": "string"},
        "is_ad": {"type": "boolean"},
        "worth_uploading": {"type": "boolean"},
        "why": {"type": "string"},
        "title": {"type": "string"},
        "description": {"type": "string"},
    },
}

SYSTEM = """You write YouTube titles and descriptions for long-form videos. Each video is a real
clip reposted from the creator's TikTok (any niche: family, food, crafts, pets, comedy, ...);
you see frames from it in order plus the creator's original caption.

First work out what actually happens in the clip (who, what, the funny / sweet / surprising /
satisfying moment). The caption is written by the creator and is the TRUTH about the story:
who made or did what, who is who, how they feel. Keep the caption's meaning (e.g. if the
caption says someone else drew the picture, never say the child drew it). Use a person's name
only if it is written in the caption; otherwise use plain roles (son, mom, the chef ...;
Japanese: 息子 / 娘 / パパ / ママ / 赤ちゃん). Strip @handles.
Then write, in the requested language, the way a good native YouTuber of this genre writes:

TITLE: natural and clickable, built on the real moment of THIS clip, makes people curious
without lying. Japanese: 20-45 characters, may use 【】 when natural. English and other
languages: 40-70 characters, normal sentence or title case. At most one fitting emoji. No
hashtags in the title, no clickbait that the clip does not deliver, no ALL CAPS. Never copy
the caption word for word. Must be clearly different from the channel's earlier titles.

DESCRIPTION: 2-4 short lines that describe the moment warmly in the same language (what
happens, the feeling), one gentle line inviting viewers to subscribe / comment, then a last
line with 3-5 relevant hashtags. No links, no timestamps, no made-up facts (names, ages,
places, prices) that the caption does not state - this also applies to the hashtags (no
#3歳 / #3yearsold etc. unless the caption says the age). Under 600 characters.

IS_AD: true only when the clip is mainly an advert - a paid partnership, a promo code, a
product, app or merch pitch, a giveaway or a "link in bio" plug. A normal review of food or a
place (even when it names the restaurant or vendor) is NOT an advert: false.

WORTH_UPLOADING (owner 2026-12-19: Claude supervises every pick): would this clip do well on this
channel with its audience? false ONLY when it would clearly do badly: boring filler with no story,
moment or payoff, mostly an advert, off-season (e.g. Halloween or Christmas content far from that
date), insults about people or groups, or it cannot be understood alone, or it breaks one of the
CHANNEL SKIP RULES when they are given. Children in a family channel's clips are normal and pass.
Popular, relatable, funny, sweet or satisfying clips pass. why = one short sentence.

When the request says the upload is a YouTube SHORT, write a Shorts title: 30-60 characters,
the hook first, at most one emoji; the description is 1-2 short lines plus 3-5 hashtags.
When a CHANNEL NICHE is given, follow its title style."""


def _frames(video: Path, outdir: Path, n: int = N_FRAMES, width: int = 384) -> List[Path]:
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                "-of", "csv=p=0", str(video)], capture_output=True, text=True).stdout)
    out = []
    for i in range(n):
        f = outdir / f"m{i:02d}.jpg"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{dur * (i + 0.5) / n:.2f}",
                        "-i", str(video), "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "4", str(f)],
                       check=True)
        out.append(f)
    return out


def _table(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path))
    con.execute("""CREATE TABLE IF NOT EXISTS ai_metadata (
        tiktok_video_id TEXT, channel_id TEXT, title TEXT, description TEXT, made_at TEXT,
        PRIMARY KEY (channel_id, tiktok_video_id))""")
    return con


def recent_titles(db_path: Path, channel_id: str, n: int = 40) -> List[str]:
    try:
        con = _table(db_path)
        rows = con.execute("SELECT title FROM ai_metadata WHERE channel_id=? ORDER BY made_at DESC LIMIT ?",
                           (channel_id, n)).fetchall()
        con.close()
        return [r[0] for r in rows if r[0]]
    except Exception:  # noqa: BLE001
        return []


def title_for(db_path: Path, channel_id: str, tiktok_video_id: str) -> Optional[str]:
    try:
        con = _table(db_path)
        r = con.execute("SELECT title FROM ai_metadata WHERE channel_id=? AND tiktok_video_id=?",
                        (channel_id, tiktok_video_id)).fetchone()
        con.close()
        return r[0] if r else None
    except Exception:  # noqa: BLE001
        return None


def write(video_path: Path, caption: str, lang: str, channel_id: str, tiktok_video_id: str,
          db_path: Path, niche: Optional[str] = None, kind: str = "long",
          model: Optional[str] = None, n_frames: Optional[int] = None,
          width: Optional[int] = None, transcript: Optional[str] = None,
          skip_rules: Optional[str] = None) -> Optional[dict]:
    """Return {"title", "description", "is_ad", "worth_uploading", "why"}.
    Owner 2026-12-19: no upload without Claude - raises ClaudeUnavailable when neither the API key
    nor the subscription works (the caller then uploads nothing this run)."""
    from . import claude_call
    try:
        with tempfile.TemporaryDirectory(prefix="meta_") as tmp:
            content = []
            for i, f in enumerate(_frames(Path(video_path), Path(tmp), n_frames or N_FRAMES, width or 384)):
                content.append({"type": "text", "text": f"frame {i + 1}"})
                content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                            "data": base64.b64encode(f.read_bytes()).decode()}})
        content.append({"type": "text", "text": f"Original caption: {caption or '(none)'}\nLanguage: {lang}\n"
                        f"Upload type: {'YouTube SHORT' if kind == 'short' else 'LONG YouTube video'}"})
        if skip_rules:
            content.append({"type": "text", "text": "CHANNEL SKIP RULES (worth_uploading false when broken): " + skip_rules})
        if transcript:
            content.append({"type": "text", "text": "TRANSCRIPT of what the creator says (automatic, may have "
                            "small errors; the truth about the story):\n" + transcript[:14000]})
        if niche:
            content.append({"type": "text", "text": "CHANNEL NICHE: " + niche})
        used = recent_titles(db_path, channel_id)
        if used:
            content.append({"type": "text", "text": "Titles this channel already used (write a clearly "
                            "different one): " + " / ".join(used)})
        try:
            d = claude_call.structured(SYSTEM, content, SCHEMA, model=model or MODEL, max_tokens=4000)
        except Exception as exc:  # noqa: BLE001
            raise ClaudeUnavailable(str(exc)[:300]) from exc
        title, desc = d["title"].strip(), d["description"].strip()
        if len(title) < 5:
            raise ClaudeUnavailable("title too short")
        logger.info("[%s] ai_metadata: '%s' | worth=%s ad=%s (%s)", channel_id, title,
                    d.get("worth_uploading"), d.get("is_ad"), (d.get("why") or "")[:120])
        if d.get("worth_uploading", True) and not d.get("is_ad"):
            con = _table(db_path)
            with con:
                con.execute("INSERT OR REPLACE INTO ai_metadata VALUES (?,?,?,?,?)",
                            (tiktok_video_id, channel_id, title, desc, datetime.utcnow().isoformat()))
            con.close()
        return {"title": title, "description": desc, "is_ad": bool(d.get("is_ad")),
                "worth_uploading": bool(d.get("worth_uploading", True)), "why": d.get("why") or ""}
    except ClaudeUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - frames etc. failed: still no upload without Claude
        raise ClaudeUnavailable(f"ai_metadata failed: {str(exc)[:250]}") from exc


JUDGE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["what_happens", "is_ad", "worth_uploading", "why"],
    "properties": {
        "what_happens": {"type": "string"},
        "is_ad": {"type": "boolean"},
        "worth_uploading": {"type": "boolean"},
        "why": {"type": "string"},
    },
}

JUDGE_SYSTEM = """You check a clip before it is reposted from the creator's TikTok to their YouTube
channel. You see frames from it in order plus the creator's original caption. First work out what
actually happens, then answer IS_AD and WORTH_UPLOADING exactly as defined below.
""" + SYSTEM[SYSTEM.index("IS_AD:"):SYSTEM.index("When the request says")]


def judge(video_path: Path, caption: str, channel_id: str, niche: Optional[str] = None,
          skip_rules: Optional[str] = None, kind: str = "short", model: Optional[str] = None,
          n_frames: Optional[int] = None, width: Optional[int] = None) -> dict:
    """Claude's pick check for uploads that keep the creator's own caption as the title.
    Returns {"is_ad", "worth_uploading", "why", "what_happens"}; raises ClaudeUnavailable."""
    from . import claude_call
    try:
        with tempfile.TemporaryDirectory(prefix="judge_") as tmp:
            content = []
            for i, f in enumerate(_frames(Path(video_path), Path(tmp), n_frames or N_FRAMES, width or 384)):
                content.append({"type": "text", "text": f"frame {i + 1}"})
                content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                            "data": base64.b64encode(f.read_bytes()).decode()}})
        content.append({"type": "text", "text": f"Original caption: {caption or '(none)'}\n"
                        f"Upload type: {'YouTube SHORT' if kind == 'short' else 'LONG YouTube video'}"})
        if niche:
            content.append({"type": "text", "text": "CHANNEL NICHE: " + niche})
        if skip_rules:
            content.append({"type": "text", "text": "CHANNEL SKIP RULES (worth_uploading false when broken): " + skip_rules})
        try:
            d = claude_call.structured(JUDGE_SYSTEM, content, JUDGE_SCHEMA, model=model or MODEL, max_tokens=1500)
        except Exception as exc:  # noqa: BLE001
            raise ClaudeUnavailable(str(exc)[:300]) from exc
        logger.info("[%s] Claude check: worth=%s ad=%s (%s)", channel_id, d.get("worth_uploading"),
                    d.get("is_ad"), (d.get("why") or "")[:150])
        return {"is_ad": bool(d.get("is_ad")), "worth_uploading": bool(d.get("worth_uploading", True)),
                "why": d.get("why") or "", "what_happens": d.get("what_happens") or ""}
    except ClaudeUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ClaudeUnavailable(f"judge failed: {str(exc)[:250]}") from exc


class ClaudeUnavailable(RuntimeError):
    """Neither the API key nor the subscription answered - nothing is uploaded this run."""
