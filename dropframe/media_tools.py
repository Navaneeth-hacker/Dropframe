"""FFprobe / FFmpeg media inspection, compatibility conversion, and thumbnail cache."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import threading
from pathlib import Path
from typing import Any

from .config import THUMB_CACHE_DIR, VIDEO_EXTS, AUDIO_EXTS

_PROBE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()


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


def probe_media_file(ffprobe_path: str, file_path: Path) -> dict[str, Any]:
    """Probe codec, resolution, duration, and audio presence using ffprobe (cached by mtime)."""
    key = str(file_path)
    try:
        mtime = file_path.stat().st_mtime
    except OSError:
        return {}

    with _CACHE_LOCK:
        cached = _PROBE_CACHE.get(key)
        if cached and cached[0] == mtime:
            return cached[1]

    cmd = [
        ffprobe_path,
        "-v", "error",
        "-show_entries", "format=duration",
        "-show_entries", "stream=codec_type,codec_name,pix_fmt,width,height,sample_aspect_ratio,display_aspect_ratio,side_data_list",
        "-show_entries", "stream_tags=rotate",
        "-of", "json",
        "--",
        str(file_path),
    ]
    info: dict[str, Any] = {
        "vcodec": "",
        "acodec": "",
        "pix_fmt": "",
        "width": 0,
        "height": 0,
        "sar": 1.0,
        "dar": 0.0,
        "duration": None,
    }
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=12, text=True)
        data = json.loads(out)
        fmt = data.get("format") or {}
        if fmt.get("duration") is not None:
            info["duration"] = float(fmt["duration"])

        for s in data.get("streams") or []:
            stype = s.get("codec_type")
            if stype == "video" and not info["vcodec"]:
                info["vcodec"] = str(s.get("codec_name") or "").lower()
                info["pix_fmt"] = str(s.get("pix_fmt") or "").lower()
                w = int(s.get("width") or 0)
                h = int(s.get("height") or 0)
                rot = 0
                tags = s.get("tags") or {}
                if "rotate" in tags:
                    try:
                        rot = abs(int(tags["rotate"])) % 180
                    except Exception:
                        rot = 0
                for sd in s.get("side_data_list") or []:
                    if sd.get("rotation") is not None:
                        try:
                            rot = abs(int(sd["rotation"])) % 180
                        except Exception:
                            pass
                if rot == 90:
                    w, h = h, w
                info["width"] = w
                info["height"] = h
                sar = 1.0
                raw_sar = str(s.get("sample_aspect_ratio") or "")
                if ":" in raw_sar:
                    try:
                        sn, sd = raw_sar.split(":", 1)
                        sn_f, sd_f = float(sn), float(sd)
                        if sn_f > 0 and sd_f > 0:
                            sar = sn_f / sd_f
                    except Exception:
                        sar = 1.0
                if rot == 90 and sar > 0:
                    sar = 1.0 / sar
                info["sar"] = sar
                info["dar"] = (w * sar) / h if (w > 0 and h > 0) else 0.0
            elif stype == "audio" and not info["acodec"]:
                info["acodec"] = str(s.get("codec_name") or "").lower()
    except Exception:
        return info

    with _CACHE_LOCK:
        _PROBE_CACHE[key] = (mtime, info)
    return info


def convert_mp4_to_h264(
    ffmpeg_path: str,
    input_path: Path,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Transcode non-H.264 MP4 (e.g. VP9-in-MP4 from social sites) to universal H.264/AAC."""
    threads = str(max(1, min(os.cpu_count() or 4, 6)))
    tmp_out = input_path.with_name(f".{input_path.stem}.h264tmp.mp4")

    cmd = [
        ffmpeg_path,
        "-y",
        "-i", str(input_path),
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "20",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "192k",
        "-movflags", "+faststart",
        "-threads", threads,
        str(tmp_out),
    ]

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
        text=True,
    )
    try:
        while proc.poll() is None:
            if cancel_event and cancel_event.is_set():
                _kill_proc_group(proc)
                tmp_out.unlink(missing_ok=True)
                raise RuntimeError("Cancelled.")
            try:
                proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                continue

        if proc.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            tmp_out.unlink(missing_ok=True)
            err = (proc.stderr.read() if proc.stderr else "")[-300:]
            raise RuntimeError(err.strip() or f"ffmpeg failed with exit code {proc.returncode}")

        tmp_out.replace(input_path)
        return input_path
    finally:
        if proc.poll() is None:
            _kill_proc_group(proc)
        if tmp_out.exists() and tmp_out != input_path:
            tmp_out.unlink(missing_ok=True)


def get_local_media_thumbnail(ffmpeg_path: str, file_path: Path) -> Path | None:
    """Extract or retrieve a cached JPEG thumbnail for a local video or audio file."""
    ext = file_path.suffix.lower()
    if ext not in VIDEO_EXTS and ext not in AUDIO_EXTS:
        return None
    try:
        st = file_path.stat()
    except OSError:
        return None

    THUMB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    sig = f"{file_path}|{st.st_size}|{int(st.st_mtime)}"
    digest = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:20]
    out = THUMB_CACHE_DIR / f"local_{digest}.jpg"
    if out.is_file() and out.stat().st_size > 0:
        return out

    tmp = out.with_suffix(".tmp.jpg")
    if ext in VIDEO_EXTS:
        cmd = [
            ffmpeg_path, "-y", "-ss", "00:00:02", "-i", str(file_path),
            "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "4", str(tmp),
        ]
    else:
        cmd = [
            ffmpeg_path, "-y", "-i", str(file_path),
            "-an", "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "4", str(tmp),
        ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
        if res.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
            # Retry at frame 0 for very short videos
            if ext in VIDEO_EXTS:
                cmd[3] = "00:00:00"
                res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
        if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            tmp.replace(out)
            return out
    except Exception:
        pass
    finally:
        tmp.unlink(missing_ok=True)
    return None
