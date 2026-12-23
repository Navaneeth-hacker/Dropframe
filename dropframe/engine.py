"""Core yt-dlp probing, playlist inspection, format selection, and concurrent download queue."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import (
    Settings,
    VIDEO_TIERS,
    format_clip_time,
    format_size,
    load_history,
    safe_format_id,
    sanitize_filename,
    save_history,
)
from .media_tools import convert_mp4_to_h264, probe_media_file

_CODEC_FILTERS = {
    "h264": "[vcodec~='^(h264|avc1?)']",
    "h265": "[vcodec~='^(h265|hevc|hev1|hvc1)']",
    "av1": "[vcodec~='^av0?1']",
    "vp9": "[vcodec~='^vp0?9']",
}

_RATE_LIMITED_RE = re.compile(
    r"HTTP Error 429|Too Many Requests|rate-?limit reached|Please wait a few minutes",
    re.IGNORECASE,
)
_CLOUDFLARE_RE = re.compile(
    r"Cloudflare anti-bot challenge|generic:impersonate",
    re.IGNORECASE,
)
_BOT_CHECK_RE = re.compile(
    r"confirm you'?re not a bot|Sign in to confirm",
    re.IGNORECASE,
)
_UNAVAIL_FMT_RE = re.compile(r"Requested format is not available", re.IGNORECASE)
_COOKIE_ERR_RE = re.compile(
    r"HTTP Error 410|410: Gone|HTTP Error 403|403: Forbidden",
    re.IGNORECASE,
)
_POSTPROC_RE = re.compile(
    r"^\[(Merger|ExtractAudio|VideoConvertor|VideoRemuxer|EmbedThumbnail|Metadata|Fixup)\]",
    re.IGNORECASE,
)
_FALLBACK_PCT_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
_DEST_RE = re.compile(r"^\[(?:download|Merger|ExtractAudio|VideoRemuxer|VideoConvertor)\]\s+(?:Destination:\s*|Merging formats into\s+\"?)(.+?)(?:\"$|$)")
_ALREADY_RE = re.compile(r"^\[download\]\s+(.+?)\s+has already been downloaded")


def _kill_proc_group(proc: subprocess.Popen | None) -> None:
    if not proc or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _parse_num(raw: str) -> float | None:
    if not raw or raw in ("NA", "None", "unknown"):
        return None
    try:
        val = float(raw)
        return val if val >= 0 else None
    except ValueError:
        return None


def _is_direct_protocol(fmt: dict[str, Any]) -> bool:
    proto = str(fmt.get("protocol") or "").lower()
    return "m3u8" not in proto and "hls" not in proto


def _fmt_size_bytes(fmt: dict[str, Any] | None, duration: float) -> int | None:
    if not fmt:
        return None
    fs = fmt.get("filesize")
    if fs and fs > 0:
        return int(fs)
    fsa = fmt.get("filesize_approx")
    if fsa and fsa > 0:
        return int(fsa)
    tbr = fmt.get("tbr") or ((fmt.get("vbr") or 0) + (fmt.get("abr") or 0))
    if tbr and tbr > 0 and duration > 0:
        return int(((float(tbr) * 1000.0) / 8.0) * duration)
    return None


def _effective_long_edge(fmt: dict[str, Any]) -> int:
    h = int(fmt.get("height") or 0)
    w = int(fmt.get("width") or 0)
    if w > 0 and h > 0:
        return max(w, h)
    if h > 0:
        return round((h * 16) / 9)
    return 0


def _score_video_fmt(fmt: dict[str, Any]) -> tuple[int, int, int, float]:
    direct = 1 if _is_direct_protocol(fmt) else 0
    exact = 1 if (fmt.get("filesize") and fmt["filesize"] > 0) else 0
    vcodec = str(fmt.get("vcodec") or "").lower()
    if re.match(r"^(avc1|h264)", vcodec):
        crank = 3
    elif re.match(r"^vp0?9", vcodec):
        crank = 2
    elif re.match(r"^av0?1", vcodec):
        crank = 1
    else:
        crank = 0
    return (direct, exact, crank, float(fmt.get("tbr") or 0.0))


def build_available_qualities(info: dict[str, Any]) -> dict[str, Any]:
    """Build normalized quality options (up to 4K/2160p + MP3) with exact selectors and sizes."""
    formats = info.get("formats") if isinstance(info.get("formats"), list) else []
    duration = float(info.get("duration") or 0.0)

    audio_only = [
        f for f in formats
        if f.get("vcodec") == "none" and f.get("acodec") and f.get("acodec") != "none"
    ]

    def rank_audio(prefer_webm: bool):
        def _key(f: dict[str, Any]):
            direct = 1 if _is_direct_protocol(f) else 0
            ext = str(f.get("ext") or "").lower()
            ac = str(f.get("acodec") or "").lower()
            if prefer_webm:
                match = 1 if (ext == "webm" or "opus" in ac) else 0
            else:
                match = 1 if (ext == "m4a" or re.match(r"^(mp4a|aac)", ac)) else 0
            br = float(f.get("abr") or f.get("tbr") or 0.0)
            return (direct, match, br)
        return _key

    mp4_audio_list = sorted(audio_only, key=rank_audio(False), reverse=True)
    webm_audio_list = sorted(audio_only, key=rank_audio(True), reverse=True)
    best_mp4_audio = mp4_audio_list[0] if mp4_audio_list else None
    best_webm_audio = webm_audio_list[0] if webm_audio_list else best_mp4_audio

    mp4_audio_bytes = _fmt_size_bytes(best_mp4_audio, duration)
    webm_audio_bytes = _fmt_size_bytes(best_webm_audio, duration) or mp4_audio_bytes
    fallback_audio_bytes = mp4_audio_bytes or webm_audio_bytes

    video_streams = [
        f for f in formats
        if f.get("vcodec") and f.get("vcodec") != "none" and (f.get("height") or f.get("width"))
    ]

    qualities: list[dict[str, Any]] = []
    available_heights: list[int] = []

    for tier in VIDEO_TIERS:
        if tier["id"] == "2160":
            pool = [f for f in video_streams if 3600 <= _effective_long_edge(f) <= 4200]
            if not pool:
                pool = [f for f in video_streams if _effective_long_edge(f) >= 3600]
        else:
            pool = [
                f for f in video_streams
                if tier["min_long"] <= _effective_long_edge(f) <= tier["max_long"]
            ]

        if not pool:
            continue

        best_f = sorted(pool, key=_score_video_fmt, reverse=True)[0]
        v_bytes = _fmt_size_bytes(best_f, duration)
        is_muxed = bool(best_f.get("acodec") and best_f.get("acodec") != "none")
        vcodec = str(best_f.get("vcodec") or "")
        ext = str(best_f.get("ext") or "").lower()
        is_h264 = bool(re.match(r"^(avc1|h264)", vcodec, re.I)) or (not vcodec and ext == "mp4")

        webm_audio_ok = bool(
            best_webm_audio and (
                str(best_webm_audio.get("ext") or "").lower() == "webm"
                or re.search(r"opus|vorbis", str(best_webm_audio.get("acodec") or ""), re.I)
            )
        )
        vp9_like = ext == "webm" or bool(re.match(r"^vp0?9", vcodec, re.I))
        is_webm = not is_h264 and vp9_like and (ext == "webm" if is_muxed else webm_audio_ok)
        tier_fmt = "mp4" if (is_h264 or (not is_webm and ext == "mp4")) else ("webm" if is_webm else "any")

        paired_audio = best_webm_audio if is_webm else best_mp4_audio
        paired_audio_bytes = webm_audio_bytes if is_webm else mp4_audio_bytes
        total_bytes = None
        if v_bytes:
            total_bytes = v_bytes if is_muxed else v_bytes + (paired_audio_bytes or 0)

        fid = None
        if best_f.get("format_id"):
            if is_muxed or not paired_audio or not paired_audio.get("format_id"):
                fid = safe_format_id(str(best_f["format_id"]))
            else:
                fid = safe_format_id(f"{best_f['format_id']}+{paired_audio['format_id']}")

        fps_val = best_f.get("fps")
        fps = round(float(fps_val)) if (fps_val and float(fps_val) >= 48) else None

        codec_label = (
            "H.264" if re.match(r"^(avc1|h264)", vcodec, re.I)
            else "VP9" if re.match(r"^vp0?9", vcodec, re.I)
            else "AV1" if re.match(r"^av0?1", vcodec, re.I)
            else "HEVC" if re.match(r"^(hvc1|hev1|h265|hevc)", vcodec, re.I)
            else ""
        )

        available_heights.append(int(tier["id"]))
        qualities.append({
            "id": tier["id"],
            "label": tier["label"],
            "tag": tier["tag"],
            "fps": fps,
            "codec": codec_label,
            "size": format_size(total_bytes) or "Est. auto",
            "size_bytes": total_bytes,
            "format_id": fid,
            "download_type": "video",
            "format": tier_fmt,
            "quality": tier["id"],
        })

    if not qualities:
        raw_bytes = (
            info.get("filesize")
            or info.get("filesize_approx")
            or (_fmt_size_bytes(formats[0], duration) if formats else None)
        )
        h = info.get("height")
        qualities.append({
            "id": "best",
            "label": "Original Video",
            "tag": f"{min(2160, int(h))}p" if h else "MP4",
            "fps": None,
            "codec": "",
            "size": format_size(raw_bytes) or "Est. auto",
            "size_bytes": raw_bytes,
            "format_id": safe_format_id(str(formats[0]["format_id"])) if formats and formats[0].get("format_id") else None,
            "download_type": "video",
            "format": "mp4",
            "quality": "best",
        })

    mp3_bytes = (int(((245 * 1000) / 8) * duration) + 150_000) if duration > 0 else fallback_audio_bytes
    qualities.append({
        "id": "audio_mp3",
        "label": "MP3 Audio",
        "tag": "320k",
        "fps": None,
        "codec": "MP3",
        "size": format_size(mp3_bytes) or "Est. auto",
        "size_bytes": mp3_bytes,
        "format_id": None,
        "download_type": "audio",
        "format": "mp3",
        "quality": "320",
    })

    return {
        "qualities": qualities,
        "available_heights": available_heights,
        "max_height": available_heights[0] if available_heights else (min(2160, int(info["height"])) if info.get("height") else None),
    }


def build_format_selector(
    download_type: str,
    fmt: str,
    quality: str,
    codec: str = "auto",
) -> str:
    if download_type == "thumbnail":
        return "bestaudio/best"
    if download_type == "audio":
        if fmt in ("m4a", "opus"):
            return f"bestaudio[ext={fmt}]/bestaudio/best"
        return "bestaudio/best"

    res = "" if quality in ("best", "worst", "") else f"[height<={quality}]"
    if quality == "worst":
        return (
            "worstvideo[ext=mp4]+worstaudio[ext=m4a]/worst[ext=mp4]/worst"
            if fmt == "mp4"
            else "worstvideo+worstaudio/worst"
        )

    cfilt = _CODEC_FILTERS.get(codec, "")
    if cfilt:
        efilt = "[ext=mp4]" if fmt == "mp4" else ""
        afilt = "[ext=m4a]" if fmt == "mp4" else ""
        return "/".join([
            f"bestvideo{cfilt}{res}{efilt}+bestaudio{afilt}",
            f"bestvideo{cfilt}{res}+bestaudio",
            f"bestvideo{res}{efilt}+bestaudio{afilt}",
            f"bestvideo{res}+bestaudio",
            f"best{res}",
            "best",
        ])

    if fmt == "mp4":
        return "/".join([
            f"bestvideo[vcodec~='^(h264|avc1?)']{res}[ext=mp4]+bestaudio[acodec~='^(mp4a|aac)']",
            f"bestvideo[vcodec~='^(h264|avc1?)']{res}+bestaudio[ext=m4a]",
            f"bestvideo[vcodec~='^(h264|avc1?)']{res}+bestaudio",
            f"best{res}[vcodec~='^(h264|avc1?)'][ext=mp4]",
            f"bestvideo{res}[ext=mp4]+bestaudio[ext=m4a]",
            f"bestvideo{res}+bestaudio[ext=m4a]",
            f"bestvideo{res}+bestaudio",
            f"best{res}[ext=mp4]",
            f"best{res}",
            "best",
        ])

    if fmt == "webm":
        return "/".join([
            f"bestvideo[ext=webm]{res}+bestaudio[ext=webm]",
            f"bestvideo{res}+bestaudio",
            f"best{res}[ext=webm]",
            f"best{res}",
            "best",
        ])

    return "/".join([f"bestvideo{res}+bestaudio", f"best{res}", "best"])


@dataclass
class DownloadJob:
    id: str
    url: str
    title: str
    uploader: str = ""
    thumbnail_url: str = ""
    thumbnail_path: str = ""
    download_type: str = "video"      # video | audio | thumbnail
    format: str = "mp4"               # mp4 | webm | any | mp3 | m4a | opus | flac | wav | jpg
    quality: str = "best"             # best | 2160 | 1440 | ... | 320 | 192 | 128
    codec: str = "auto"               # auto | h264 | h265 | av1 | vp9
    format_id: str | None = None
    audio_tags: str = "with_cover"
    output_dir: str = ""
    clip_start: int | None = None
    clip_end: int | None = None
    size_hint: str = ""
    playlist_name: str = ""
    status: str = "queued"            # queued | downloading | merging | converting | done | failed | cancelled
    percent: float = 0.0
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    speed_bps: float | None = None
    eta_sec: float | None = None
    output_path: str = ""
    error: str = ""
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None

    def quality_badge(self) -> str:
        if self.download_type == "thumbnail":
            return "THUMB JPG"
        if self.download_type == "audio":
            if self.quality and self.quality not in ("best", "0"):
                return f"{self.format.upper()} {self.quality}k"
            return self.format.upper()
        q = f"{self.quality}p" if self.quality.isdigit() else self.quality.upper()
        f = self.format.upper() if self.format != "any" else "ORIG"
        return f"{q} · {f}"

    def clip_badge(self) -> str:
        if self.clip_start is None and self.clip_end is None:
            return ""
        s = format_clip_time(self.clip_start or 0)
        e = format_clip_time(self.clip_end) if self.clip_end is not None else "end"
        return f"{s} → {e}"

    def to_history_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "title": self.title,
            "uploader": self.uploader,
            "thumbnail_path": self.thumbnail_path,
            "download_type": self.download_type,
            "format": self.format,
            "quality": self.quality,
            "codec": self.codec,
            "audio_tags": self.audio_tags,
            "output_dir": self.output_dir,
            "clip_start": self.clip_start,
            "clip_end": self.clip_end,
            "playlist_name": self.playlist_name,
            "status": self.status if self.status in ("done", "failed", "cancelled") else "cancelled",
            "percent": 100.0 if self.status == "done" else self.percent,
            "output_path": self.output_path,
            "error": self.error,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


class DropframeEngine:
    """Thread-safe yt-dlp engine with probing, playlists, smart fallbacks, and job queue."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self.jobs: list[DownloadJob] = []
        self._active_cancels: dict[str, threading.Event] = {}
        self._listeners: list[Callable[[DownloadJob | None], None]] = []
        self._completion_listeners: list[Callable[[DownloadJob], None]] = []
        self._load_initial_history()

    def _load_initial_history(self) -> None:
        for row in load_history():
            try:
                job = DownloadJob(
                    id=str(row.get("id") or uuid.uuid4().hex[:12]),
                    url=str(row.get("url") or ""),
                    title=str(row.get("title") or "Untitled"),
                    uploader=str(row.get("uploader") or ""),
                    thumbnail_path=str(row.get("thumbnail_path") or ""),
                    download_type=str(row.get("download_type") or "video"),
                    format=str(row.get("format") or "mp4"),
                    quality=str(row.get("quality") or "best"),
                    codec=str(row.get("codec") or "auto"),
                    audio_tags=str(row.get("audio_tags") or "with_cover"),
                    output_dir=str(row.get("output_dir") or self.settings.download_dir),
                    clip_start=row.get("clip_start"),
                    clip_end=row.get("clip_end"),
                    playlist_name=str(row.get("playlist_name") or ""),
                    status=str(row.get("status") or "cancelled"),
                    percent=float(row.get("percent") or 0.0),
                    output_path=str(row.get("output_path") or ""),
                    error=str(row.get("error") or ""),
                    created_at=float(row.get("created_at") or time.time()),
                    finished_at=row.get("finished_at"),
                )
                if job.url:
                    self.jobs.append(job)
            except Exception:
                continue

    def _persist_history(self) -> None:
        with self._lock:
            finished = [
                j.to_history_dict()
                for j in self.jobs
                if j.status in ("done", "failed", "cancelled")
            ]
        save_history(finished)

    def add_listener(self, cb: Callable[[DownloadJob | None], None]) -> None:
        self._listeners.append(cb)

    def add_completion_listener(self, cb: Callable[[DownloadJob], None]) -> None:
        self._completion_listeners.append(cb)

    def _emit(self, job: DownloadJob | None = None) -> None:
        for cb in list(self._listeners):
            try:
                cb(job)
            except Exception:
                pass

    def _emit_complete(self, job: DownloadJob) -> None:
        for cb in list(self._completion_listeners):
            try:
                cb(job)
            except Exception:
                pass

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for j in self.jobs if j.status in ("queued", "downloading", "merging", "converting"))

    # ── yt-dlp invocation helpers ──────────────────────────────────────────

    def _base_ytdlp_args(self, *, allow_playlist: bool = False, cookies_override: str | None = None) -> list[str]:
        s = self.settings
        args = [
            s.resolved_ytdlp(),
            "--no-color",
            "--newline",
            "--no-mtime",
            "--concurrent-fragments", "12",
            "--buffer-size", "64K",
            "--http-chunk-size", "10M",
            "--socket-timeout", "20",
            "--retries", "8",
            "--fragment-retries", "12",
            "--file-access-retries", "5",
            "--retry-sleep", "linear=1::2",
            "--ffmpeg-location", str(Path(s.resolved_ffmpeg()).parent) if "/" in s.resolved_ffmpeg() else s.resolved_ffmpeg(),
        ]
        if not allow_playlist:
            args.append("--no-playlist")
        cookies = s.cookies_file if cookies_override is None else cookies_override
        if cookies and Path(cookies).expanduser().is_file():
            args.extend(["--cookies", str(Path(cookies).expanduser())])
        if s.proxy_url.strip():
            args.extend(["--proxy", s.proxy_url.strip()])
        if s.extra_ytdlp_args.strip():
            args.extend(s.extra_ytdlp_args.strip().split())
        return args

    def _run_ytdlp_capture(
        self,
        cmd_tail: list[str],
        *,
        allow_playlist: bool = False,
        timeout: int = 50,
        extra_flags: list[str] | None = None,
        cookies_override: str | None = None,
    ) -> str:
        cmd = self._base_ytdlp_args(allow_playlist=allow_playlist, cookies_override=cookies_override)
        cmd.append("--no-warnings")
        if extra_flags:
            cmd.extend(extra_flags)
        cmd.extend(cmd_tail)

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            text=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_proc_group(proc)
            raise RuntimeError("Request timed out while analyzing link.")

        if proc.returncode != 0:
            lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
            msg = "\n".join(lines[-4:]) or f"yt-dlp exited with code {proc.returncode}"
            raise RuntimeError(msg)
        return stdout

    def _run_with_fallbacks(self, runner: Callable[[list[str], str | None], Any]) -> Any:
        try:
            return runner([], None)
        except RuntimeError as err:
            msg = str(err)
            if "Cancelled." in msg:
                raise
            if _CLOUDFLARE_RE.search(msg):
                return runner(["--extractor-args", "generic:impersonate"], None)
            if _RATE_LIMITED_RE.search(msg):
                time.sleep(2.2)
                return runner(["--impersonate", "chrome", "--sleep-requests", "1"], None)
            if self.settings.cookies_file and _COOKIE_ERR_RE.search(msg):
                return runner([], "")
            if _UNAVAIL_FMT_RE.search(msg):
                try:
                    return runner(
                        ["--extractor-args", "youtube:player_client=web_safari,mweb,tv,web"],
                        None,
                    )
                except RuntimeError:
                    if self.settings.cookies_file:
                        return runner([], "")
                    raise
            if _BOT_CHECK_RE.search(msg):
                return runner(
                    ["--extractor-args", "youtube:player_client=mweb,tv,android_vr,web_embedded"],
                    None,
                )
            raise

    # ── Probe APIs ─────────────────────────────────────────────────────────

    def probe_url(self, url: str) -> dict[str, Any]:
        """Probe a single media URL and return title, metadata, and exact quality catalog."""
        raw = self._run_with_fallbacks(
            lambda extra, ck: self._run_ytdlp_capture(
                ["--dump-single-json", "--skip-download", "--", url],
                allow_playlist=False,
                timeout=45,
                extra_flags=extra,
                cookies_override=ck,
            )
        )
        info = json.loads(raw)
        if info.get("is_live"):
            raise RuntimeError("Live streams are not supported yet.")

        qsum = build_available_qualities(info)
        return {
            "kind": "single",
            "id": str(info.get("id") or ""),
            "title": str(info.get("title") or info.get("fulltitle") or "Untitled")[:200],
            "uploader": str(info.get("uploader") or info.get("channel") or "")[:120],
            "duration": info.get("duration"),
            "thumbnail": str(info.get("thumbnail") or ""),
            "extractor": str(info.get("extractor_key") or info.get("extractor") or "Web"),
            "webpage_url": str(info.get("webpage_url") or url),
            "width": info.get("width"),
            "height": info.get("height"),
            "max_height": qsum["max_height"],
            "qualities": qsum["qualities"],
        }

    def probe_playlist(self, url: str, limit: int = 200) -> dict[str, Any]:
        """Probe a playlist quickly in flat mode (up to 200 entries)."""
        raw = self._run_with_fallbacks(
            lambda extra, ck: self._run_ytdlp_capture(
                [
                    "--flat-playlist",
                    "--dump-single-json",
                    "--playlist-end", str(limit),
                    "--", url,
                ],
                allow_playlist=True,
                timeout=45,
                extra_flags=extra,
                cookies_override=ck,
            )
        )
        info = json.loads(raw)
        entries_raw = info.get("entries") or []
        entries: list[dict[str, Any]] = []
        for idx, item in enumerate(entries_raw, start=1):
            if not isinstance(item, dict):
                continue
            item_url = item.get("url") or item.get("webpage_url") or ""
            item_id = str(item.get("id") or "")
            if item_url and not item_url.startswith("http"):
                if item_id:
                    item_url = f"https://www.youtube.com/watch?v={item_id}"
            if not item_url:
                continue
            title = str(item.get("title") or f"Track {idx}").strip()
            if title in ("[Deleted video]", "[Private video]"):
                continue
            entries.append({
                "index": idx,
                "id": item_id,
                "title": title[:180],
                "uploader": str(item.get("uploader") or item.get("channel") or "")[:100],
                "duration": item.get("duration"),
                "url": item_url,
            })

        return {
            "kind": "playlist",
            "id": str(info.get("id") or ""),
            "title": str(info.get("title") or "Playlist")[:160],
            "uploader": str(info.get("uploader") or info.get("channel") or "")[:120],
            "extractor": str(info.get("extractor_key") or info.get("extractor") or "Playlist"),
            "entries": entries,
            "total": len(entries),
        }

    # ── Queue Management ───────────────────────────────────────────────────

    def enqueue(self, job: DownloadJob) -> DownloadJob:
        with self._lock:
            self.jobs.insert(0, job)
        self._emit(job)
        self._pump_queue()
        return job

    def enqueue_many(self, new_jobs: list[DownloadJob]) -> None:
        if not new_jobs:
            return
        with self._lock:
            for j in reversed(new_jobs):
                self.jobs.insert(0, j)
        self._emit(None)
        self._pump_queue()

    def retry_job(self, job_id: str) -> None:
        with self._lock:
            target = next((j for j in self.jobs if j.id == job_id), None)
            if not target or target.status in ("queued", "downloading", "merging", "converting"):
                return
            target.status = "queued"
            target.percent = 0.0
            target.downloaded_bytes = None
            target.total_bytes = None
            target.speed_bps = None
            target.eta_sec = None
            target.error = ""
            target.finished_at = None
        self._emit(target)
        self._pump_queue()

    def cancel_job(self, job_id: str) -> None:
        with self._lock:
            target = next((j for j in self.jobs if j.id == job_id), None)
            if not target:
                return
            if target.status == "queued":
                target.status = "cancelled"
                target.finished_at = time.time()
                ev = None
            elif target.status in ("downloading", "merging", "converting"):
                ev = self._active_cancels.get(job_id)
            else:
                return
        if ev:
            ev.set()
        else:
            self._emit(target)
            self._persist_history()

    def cancel_all(self) -> None:
        events: list[threading.Event] = []
        changed = False
        with self._lock:
            for j in self.jobs:
                if j.status == "queued":
                    j.status = "cancelled"
                    j.finished_at = time.time()
                    changed = True
                elif j.status in ("downloading", "merging", "converting"):
                    ev = self._active_cancels.get(j.id)
                    if ev:
                        events.append(ev)
        for ev in events:
            ev.set()
        if changed:
            self._emit(None)
            self._persist_history()

    def remove_job(self, job_id: str) -> None:
        with self._lock:
            target = next((j for j in self.jobs if j.id == job_id), None)
            if not target:
                return
            if target.status in ("downloading", "merging", "converting"):
                ev = self._active_cancels.get(job_id)
                if ev:
                    ev.set()
            self.jobs = [j for j in self.jobs if j.id != job_id]
        self._emit(None)
        self._persist_history()

    def clear_finished(self) -> None:
        with self._lock:
            self.jobs = [
                j for j in self.jobs
                if j.status in ("queued", "downloading", "merging", "converting")
            ]
        self._emit(None)
        self._persist_history()

    def _pump_queue(self) -> None:
        to_start: list[tuple[DownloadJob, threading.Event]] = []
        with self._lock:
            running = sum(
                1 for j in self.jobs
                if j.status in ("downloading", "merging", "converting")
            )
            limit = max(1, min(5, int(self.settings.max_concurrent)))
            if running < limit:
                # Start oldest queued job first
                queued = [j for j in self.jobs if j.status == "queued"]
                queued.reverse()
                for job in queued[: limit - running]:
                    job.status = "downloading"
                    ev = threading.Event()
                    self._active_cancels[job.id] = ev
                    to_start.append((job, ev))

        for job, ev in to_start:
            self._emit(job)
            t = threading.Thread(target=self._run_job, args=(job, ev), daemon=True)
            t.start()

    def _build_job_args(self, job: DownloadJob, out_template: str) -> list[str]:
        args: list[str] = []

        if job.download_type == "thumbnail":
            args.extend([
                "--skip-download",
                "--write-thumbnail",
                "--convert-thumbnails", "jpg",
                "-o", out_template,
                "--", job.url,
            ])
            return args

        if job.download_type == "audio":
            aq = "0" if job.quality in ("best", "0", "") else job.quality
            args.extend([
                "-f", build_format_selector("audio", job.format, job.quality, job.codec),
                "-x",
                "--audio-format", job.format,
                "--audio-quality", aq,
            ])
            if job.format != "wav" and job.audio_tags != "none":
                args.append("--add-metadata")
                if job.audio_tags == "with_cover":
                    args.extend(["--embed-thumbnail", "--convert-thumbnails", "jpg"])
        else:
            fallback_sel = build_format_selector("video", job.format, job.quality, job.codec)
            selector = f"{job.format_id}/{fallback_sel}" if (job.format_id and job.codec == "auto") else fallback_sel
            is_mp4 = job.format == "mp4"
            sort_spec = (
                "vcodec:h264,lang,quality,res,fps,hdr:12,acodec:aac" if is_mp4
                else "vcodec:vp9,lang,quality,res,fps,acodec:opus" if job.format == "webm"
                else "res,tbr"
            )
            args.extend(["-f", selector, "-S", sort_spec])
            if is_mp4:
                args.extend([
                    "--merge-output-format", "mp4",
                    "--remux-video", "mp4",
                    "--ppa", "Merger+ffmpeg:-movflags +faststart",
                    "--ppa", "VideoRemuxer+ffmpeg:-movflags +faststart",
                ])
            elif job.format == "webm":
                args.extend(["--merge-output-format", "webm", "--remux-video", "webm"])

        if job.clip_start is not None or job.clip_end is not None:
            start_str = str(job.clip_start) if job.clip_start is not None else "0"
            end_str = str(job.clip_end) if job.clip_end is not None else "inf"
            args.extend([
                "--download-sections", f"*{start_str}-{end_str}",
                "--force-keyframes-at-cuts",
            ])

        args.extend(["-o", out_template, "--", job.url])
        return args

    def _run_job(self, job: DownloadJob, cancel_ev: threading.Event) -> None:
        out_dir = Path(job.output_dir or self.settings.download_dir).expanduser()
        if job.playlist_name:
            out_dir = out_dir / sanitize_filename(job.playlist_name, "Playlist", max_len=64)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._finish_job(job, "failed", error=f"Cannot create folder: {exc}")
            return

        clip_suffix = ""
        if job.clip_start is not None or job.clip_end is not None:
            cs = job.clip_start or 0
            ce = job.clip_end if job.clip_end is not None else "end"
            clip_suffix = f" [{cs}-{ce}]"

        out_template = str(out_dir / f"%(title).90s{clip_suffix}.%(ext)s")
        job_args = self._build_job_args(job, out_template)

        snapshot_before = set(p.name for p in out_dir.iterdir() if p.is_file())
        detected_path: list[str] = []

        def execute(extra_flags: list[str], cookies_override: str | None) -> None:
            if cancel_ev.is_set():
                raise RuntimeError("Cancelled.")
            cmd = self._base_ytdlp_args(allow_playlist=False, cookies_override=cookies_override)
            cmd.extend([
                "--progress",
                "--progress-template",
                "download:DF_PROG|%(progress.status)s|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s",
            ])
            cmd.extend(extra_flags)
            cmd.extend(job_args)

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                text=True,
                bufsize=1,
            )
            tail_lines: list[str] = []
            last_emit = 0.0
            last_pct = -1.0

            def watcher():
                while proc.poll() is None:
                    if cancel_ev.is_set():
                        _kill_proc_group(proc)
                        return
                    time.sleep(0.2)

            wt = threading.Thread(target=watcher, daemon=True)
            wt.start()

            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    if line.startswith("DF_PROG|"):
                        parts = line.split("|")
                        if len(parts) >= 7:
                            status_s = parts[1]
                            dl = _parse_num(parts[2])
                            tot = _parse_num(parts[3]) or _parse_num(parts[4])
                            spd = _parse_num(parts[5])
                            eta = _parse_num(parts[6])
                            pct = job.percent
                            if dl is not None and tot and tot > 0:
                                pct = min(100.0, max(0.0, (dl / tot) * 100.0))
                            elif status_s == "finished":
                                pct = 99.0
                            job.downloaded_bytes = int(dl) if dl is not None else job.downloaded_bytes
                            job.total_bytes = int(tot) if tot is not None else job.total_bytes
                            job.speed_bps = spd
                            job.eta_sec = eta
                            job.percent = pct
                            if status_s == "finished":
                                job.status = "merging"
                            now = time.monotonic()
                            if status_s == "finished" or abs(pct - last_pct) >= 1.0 or now - last_emit >= 0.25:
                                last_emit = now
                                last_pct = pct
                                self._emit(job)
                        continue

                    tail_lines.append(line)
                    if len(tail_lines) > 12:
                        tail_lines.pop(0)

                    m_already = _ALREADY_RE.match(line)
                    if m_already:
                        detected_path.append(m_already.group(1).strip())
                    else:
                        m_dest = _DEST_RE.match(line)
                        if m_dest:
                            detected_path.append(m_dest.group(1).strip().strip('"'))

                    m_pct = _FALLBACK_PCT_RE.search(line)
                    if m_pct:
                        job.percent = float(m_pct.group(1))
                        now = time.monotonic()
                        if now - last_emit >= 0.25:
                            last_emit = now
                            self._emit(job)
                    elif _POSTPROC_RE.match(line):
                        job.status = "merging"
                        job.percent = 99.0
                        self._emit(job)
                    elif line.startswith("After video:") or "Deleting original file" in line:
                        continue
                    elif "[ExtractAudio] Destination:" in line:
                        detected_path.append(line.split("Destination:", 1)[1].strip())
                    elif "[EmbedThumbnail]" in line or "[Metadata]" in line:
                        job.status = "merging"
                        job.percent = 99.0
                        self._emit(job)
                proc.wait()
            finally:
                if proc.poll() is None:
                    _kill_proc_group(proc)

            if cancel_ev.is_set():
                raise RuntimeError("Cancelled.")
            if proc.returncode != 0:
                err_lines = [ln for ln in tail_lines if not ln.startswith("[download]")]
                raise RuntimeError("\n".join(err_lines[-4:]) or f"yt-dlp exited with code {proc.returncode}")

        try:
            self._run_with_fallbacks(execute)

            # Locate final file
            final_file: Path | None = None
            for p_str in reversed(detected_path):
                cand = Path(p_str)
                if cand.is_file() and cand.stat().st_size > 0 and not cand.name.endswith((".part", ".ytdl")):
                    final_file = cand
                    break

            if final_file is None:
                new_files = [
                    p for p in out_dir.iterdir()
                    if p.is_file()
                    and p.name not in snapshot_before
                    and not p.name.endswith((".part", ".ytdl", ".temp"))
                ]
                if job.download_type != "thumbnail":
                    media_only = [p for p in new_files if p.suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp")]
                    new_files = media_only or new_files
                if new_files:
                    new_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                    final_file = new_files[0]

            # Ensure universal H.264 playback for MP4 when enabled
            if (
                final_file is not None
                and self.settings.auto_convert_h264
                and job.download_type == "video"
                and job.format == "mp4"
                and final_file.suffix.lower() == ".mp4"
                and job.codec in ("auto", "h264")
            ):
                pinfo = probe_media_file(self.settings.resolved_ffprobe(), final_file)
                vcodec = pinfo.get("vcodec", "")
                if vcodec and vcodec != "h264":
                    job.status = "converting"
                    job.percent = 99.0
                    job.speed_bps = None
                    job.eta_sec = None
                    self._emit(job)
                    try:
                        convert_mp4_to_h264(self.settings.resolved_ffmpeg(), final_file, cancel_ev)
                    except RuntimeError as conv_err:
                        if "Cancelled." in str(conv_err):
                            raise
                        # Keep original file if optional H.264 conversion fails

            if cancel_ev.is_set():
                raise RuntimeError("Cancelled.")

            job.output_path = str(final_file) if final_file else str(out_dir)
            job.percent = 100.0
            if final_file and final_file.is_file():
                job.total_bytes = final_file.stat().st_size
                job.downloaded_bytes = job.total_bytes
            self._finish_job(job, "done")
        except RuntimeError as err:
            if cancel_ev.is_set() or "Cancelled." in str(err):
                self._finish_job(job, "cancelled", error="")
            else:
                self._finish_job(job, "failed", error=str(err)[:350])
        except Exception as exc:
            self._finish_job(job, "failed", error=str(exc)[:350])

    def _finish_job(self, job: DownloadJob, status: str, error: str = "") -> None:
        with self._lock:
            job.status = status
            job.error = error
            job.speed_bps = None
            job.eta_sec = None
            job.finished_at = time.time()
            self._active_cancels.pop(job.id, None)
        self._emit(job)
        self._emit_complete(job)
        self._persist_history()
        self._pump_queue()
