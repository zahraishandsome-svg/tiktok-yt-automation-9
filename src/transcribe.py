"""Word timestamps of a video with faster-whisper (CPU, small.en), cached in data/words/w_<id>.json.

The long upload transcribes its video for the AI title (her own words tell the story); the same file
is then reused by shorts_from_long.py, which cuts Shorts on word edges.
words(video, tiktok_id) -> [[start, end, word], ...]     text(words) -> plain transcript with [mm:ss] marks
"""
import json
import logging
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent.parent
WORDS_DIR = ROOT / "data" / "words"
_MODEL = None


def _model():
    global _MODEL
    if _MODEL is None:
        from faster_whisper import WhisperModel
        _MODEL = WhisperModel("small.en", device="cpu", compute_type="int8")
    return _MODEL


def words(video, tiktok_id: str, force: bool = False):
    WORDS_DIR.mkdir(parents=True, exist_ok=True)
    out = WORDS_DIR / f"w_{tiktok_id}.json"
    if out.exists() and not force:
        return json.loads(out.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="tr_") as tmp:
        wav = Path(tmp) / "a.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(wav)],
                       check=True)
        segs, _ = _model().transcribe(str(wav), vad_filter=True, beam_size=5, word_timestamps=True)
        W = [[round(w.start, 2), round(w.end, 2), w.word.strip()] for s in segs for w in (s.words or [])]
    out.write_text(json.dumps(W), encoding="utf-8")
    log.info("transcribe: %s -> %d words", tiktok_id, len(W))
    return W


def text(W, every: float = 8.0) -> str:
    """Plain transcript with a [m:ss] mark at least every `every` seconds."""
    parts, last = [], -999.0
    for s, e, w in W:
        if s - last >= every:
            parts.append(f"\n[{int(s // 60)}:{int(s % 60):02d}]")
            last = s
        parts.append(w)
    return " ".join(parts).strip()
