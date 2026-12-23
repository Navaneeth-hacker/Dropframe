"""Configuration, paths, validation helpers, and format catalog for Dropframe."""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

APP_CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "dropframe"
APP_DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "dropframe"
APP_CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "dropframe"
THUMB_CACHE_DIR = APP_CACHE_DIR / "thumbnails"
SETTINGS_PATH = APP_CONFIG_DIR / "settings.json"
HISTORY_PATH = APP_DATA_DIR / "history.json"


def _default_download_dir() -> str:
    xdg_dl = os.environ.get("XDG_DOWNLOAD_DIR")
    base = Path(xdg_dl) if xdg_dl else (Path.home() / "Downloads")
    return str(base / "Dropframe")


def find_binary(name: str, extra_paths: tuple[str, ...] = ()) -> str:
    found = shutil.which(name)
    if found:
        return found
    for candidate in extra_paths:
        p = Path(candidate).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return name


@dataclass
class Settings:
    download_dir: str = field(default_factory=_default_download_dir)
    max_concurrent: int = 3
    default_format: str = "mp4"       # mp4 | webm | any
    default_codec: str = "auto"       # auto | h264 | h265 | av1 | vp9
    default_audio_format: str = "mp3" # mp3 | m4a | opus | flac | wav
    default_audio_tags: str = "with_cover"  # with_cover | no_cover | none
    auto_convert_h264: bool = True
    theme: str = "system"             # system | dark | light
    notifications: bool = True
    clipboard_hint: bool = True
    use_builtin_player: bool = True
    skip_existing_playlist: bool = True
    cookies_file: str = ""
    proxy_url: str = ""
    extra_ytdlp_args: str = ""
    ytdlp_path: str = ""
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    window_width: int = 1040
    window_height: int = 740

    def resolved_ytdlp(self) -> str:
        if self.ytdlp_path and Path(self.ytdlp_path).is_file():
            return self.ytdlp_path
        return find_binary("yt-dlp", ("~/.local/bin/yt-dlp", "/usr/local/bin/yt-dlp", "/usr/bin/yt-dlp"))

    def resolved_ffmpeg(self) -> str:
        if self.ffmpeg_path and Path(self.ffmpeg_path).is_file():
            return self.ffmpeg_path
        return find_binary("ffmpeg", ("/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg"))

    def resolved_ffprobe(self) -> str:
        if self.ffprobe_path and Path(self.ffprobe_path).is_file():
            return self.ffprobe_path
        return find_binary("ffprobe", ("/usr/local/bin/ffprobe", "/usr/bin/ffprobe"))

    def ensure_dirs(self) -> Path:
        APP_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
        THUMB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        dl = Path(self.download_dir).expanduser()
        dl.mkdir(parents=True, exist_ok=True)
        return dl


_SETTINGS_LOCK = threading.Lock()


def load_settings() -> Settings:
    with _SETTINGS_LOCK:
        try:
            if SETTINGS_PATH.is_file():
                raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
                valid_keys = {f for f in Settings.__dataclass_fields__}
                filtered = {k: v for k, v in raw.items() if k in valid_keys}
                s = Settings(**filtered)
                s.max_concurrent = max(1, min(5, int(s.max_concurrent)))
                return s
        except Exception:
            pass
        return Settings()


def save_settings(settings: Settings) -> None:
    with _SETTINGS_LOCK:
        APP_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        settings.max_concurrent = max(1, min(5, int(settings.max_concurrent)))
        tmp = SETTINGS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_PATH)


def load_history() -> list[dict[str, Any]]:
    try:
        if HISTORY_PATH.is_file():
            data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data[:200]
    except Exception:
        pass
    return []


def save_history(items: list[dict[str, Any]]) -> None:
    try:
        APP_DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = HISTORY_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(items[:200], indent=2), encoding="utf-8")
        tmp.replace(HISTORY_PATH)
    except Exception:
        pass


# ── Formatting & Parsing Helpers ───────────────────────────────────────────

VIDEO_TIERS = [
    {"id": "2160", "label": "4K Ultra HD", "tag": "2160p", "min_long": 3600, "max_long": 99999},
    {"id": "1440", "label": "2K QHD", "tag": "1440p", "min_long": 2400, "max_long": 3599},
    {"id": "1080", "label": "Full HD", "tag": "1080p", "min_long": 1800, "max_long": 2399},
    {"id": "720", "label": "HD", "tag": "720p", "min_long": 1200, "max_long": 1799},
    {"id": "480", "label": "SD", "tag": "480p", "min_long": 800, "max_long": 1199},
    {"id": "360", "label": "Compact", "tag": "360p", "min_long": 580, "max_long": 799},
]

AUDIO_PRESETS = [
    {"id": "mp3", "label": "MP3", "bitrates": ["320", "192", "128"], "tags": True},
    {"id": "m4a", "label": "M4A (AAC)", "bitrates": ["256", "192", "128"], "tags": True},
    {"id": "opus", "label": "OPUS", "bitrates": ["160", "128"], "tags": True},
    {"id": "flac", "label": "FLAC (Lossless)", "bitrates": [], "tags": True},
    {"id": "wav", "label": "WAV (PCM)", "bitrates": [], "tags": False},
]

VIDEO_CONTAINERS = [
    ("mp4", "MP4 (Universal H.264 / AAC)"),
    ("webm", "WEBM (Native VP9 / Opus)"),
    ("any", "Original Container (Zero Re-encode)"),
]

VIDEO_CODECS = [
    ("auto", "Auto (Fastest)"),
    ("h264", "H.264 (AVC)"),
    ("h265", "H.265 (HEVC)"),
    ("av1", "AV1"),
    ("vp9", "VP9"),
]

AUDIO_TAG_MODES = [
    ("with_cover", "Embed cover art + tags"),
    ("no_cover", "Tags only"),
    ("none", "No metadata"),
]

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv"}
AUDIO_EXTS = {".mp3", ".m4a", ".opus", ".ogg", ".flac", ".wav", ".aac"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
ALL_MEDIA_EXTS = VIDEO_EXTS | AUDIO_EXTS | IMAGE_EXTS

SUPPORTED_SITES = [
    "YouTube", "Vimeo", "TikTok", "Instagram", "X / Twitter",
    "Reddit", "SoundCloud", "Twitch", "Facebook", "Bluesky",
    "Dailymotion", "Pinterest", "LinkedIn", "Tumblr",
]


def is_valid_url(raw: str) -> bool:
    text = (raw or "").strip()
    if not text or len(text) > 2048:
        return False
    try:
        parsed = urlparse(text)
    except Exception:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc) and "." in parsed.netloc


def is_playlist_url(raw: str) -> bool:
    text = (raw or "").strip().lower()
    if not text:
        return False
    if "youtube.com/playlist?" in text or "music.youtube.com/playlist?" in text:
        return True
    if "list=" in text and ("youtube.com" in text or "youtu.be" in text):
        # Single video watch URLs with radio/mix list still offer playlist probe if user clicks,
        # but pure playlist URLs are always playlists.
        if "/watch?" not in text:
            return True
    if "soundcloud.com/" in text and "/sets/" in text:
        return True
    return False


def has_list_param(raw: str) -> bool:
    text = (raw or "").strip().lower()
    return ("list=" in text and ("youtube.com" in text or "youtu.be" in text)) or (
        "soundcloud.com/" in text and "/sets/" in text
    )


def format_duration(sec: float | int | None) -> str:
    if sec is None:
        return "--:--"
    try:
        s = max(0, int(round(float(sec))))
    except Exception:
        return "--:--"
    h, rem = divmod(s, 3600)
    m, r = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{r:02d}"
    return f"{m}:{r:02d}"


def format_size(num_bytes: float | int | None) -> str:
    if not num_bytes:
        return ""
    try:
        b = float(num_bytes)
    except Exception:
        return ""
    if b <= 0:
        return ""
    if b < 1024:
        return f"{int(b)} B"
    if b < 1024 * 1024:
        return f"{max(1, round(b / 1024))} KB"
    if b < 1024 * 1024 * 1024:
        return f"{b / (1024 * 1024):.1f} MB"
    return f"{b / (1024 * 1024 * 1024):.2f} GB"


def format_speed(bps: float | None) -> str:
    if not bps or bps <= 0:
        return ""
    return f"{format_size(bps)}/s"


def format_eta(sec: float | int | None) -> str:
    if sec is None:
        return ""
    try:
        s = max(0, int(round(float(sec))))
    except Exception:
        return ""
    if s < 60:
        return f"{s}s left"
    m, r = divmod(s, 60)
    if m < 60:
        return f"{m}m {r:02d}s left"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m left"


def parse_clip_seconds(text: str) -> int | None:
    """Parse '90', '1:30', '1.30', or '1:02:03' into integer seconds."""
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    parts = re.split(r"[:.]", cleaned)
    if not parts or len(parts) > 3:
        return None
    if any(not p or len(p) > 5 or not p.isdigit() for p in parts):
        return None
    total = 0
    for p in parts:
        total = total * 60 + int(p)
    return total


def format_clip_time(seconds: int) -> str:
    s = max(0, int(seconds))
    h, rem = divmod(s, 3600)
    m, r = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{r:02d}"
    return f"{m}:{r:02d}"


def sanitize_filename(name: str, fallback: str = "media", max_len: int = 96) -> str:
    clean = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(name or fallback))
    clean = re.sub(r"\s+", " ", clean).strip(" ._")
    if not clean:
        clean = fallback
    return clean[:max_len]


def safe_format_id(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = str(raw).strip()
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,47}", cleaned):
        return cleaned
    return None
