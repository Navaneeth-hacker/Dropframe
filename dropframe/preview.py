"""Instant oEmbed & OpenGraph link preview fetcher and thumbnail downloader."""

from __future__ import annotations

import hashlib
import html
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import requests

from .config import THUMB_CACHE_DIR

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

_OEMBED_ENDPOINTS: list[tuple[tuple[str, ...], str]] = [
    (("youtube.com", "youtu.be", "music.youtube.com"), "https://www.youtube.com/oembed?format=json&url="),
    (("vimeo.com",), "https://vimeo.com/api/oembed.json?url="),
    (("tiktok.com",), "https://www.tiktok.com/oembed?url="),
    (("soundcloud.com",), "https://soundcloud.com/oembed?format=json&url="),
    (("dailymotion.com", "dai.ly"), "https://www.dailymotion.com/services/oembed?url="),
]


def _extract_meta(page: str, name: str) -> str:
    tag_match = re.search(
        rf"<meta[^>]+(?:property|name)=[\"']{re.escape(name)}[\"'][^>]*>",
        page,
        flags=re.IGNORECASE,
    )
    if not tag_match:
        return ""
    val_match = re.search(r"content=([\"'])(.*?)\1", tag_match.group(0), flags=re.IGNORECASE)
    if not val_match:
        return ""
    return html.unescape(val_match.group(2)).strip()


def fetch_instant_preview(url: str) -> dict[str, Any] | None:
    """Quickly fetch title, author, and thumbnail while yt-dlp performs a deep probe."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return None
    if not host:
        return None

    for domains, endpoint in _OEMBED_ENDPOINTS:
        if any(host == d or host.endswith(f".{d}") for d in domains):
            try:
                resp = requests.get(endpoint + quote(url, safe=""), headers=_HEADERS, timeout=4.5)
                if resp.ok:
                    data = resp.json()
                    title = str(data.get("title") or "").strip()[:200]
                    thumb = str(data.get("thumbnail_url") or "").strip()
                    author = str(data.get("author_name") or "").strip()[:120]
                    if title or thumb:
                        return {
                            "title": title,
                            "thumbnail": thumb if thumb.startswith(("https://", "http://")) else "",
                            "uploader": author,
                        }
            except Exception:
                pass
            break

    # Fallback: OpenGraph tags from head of page
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=4.5, stream=True)
        try:
            ctype = (resp.headers.get("content-type") or "").lower()
            if not resp.ok or ("html" not in ctype and "text" not in ctype):
                return None
            chunks = []
            total = 0
            for chunk in resp.iter_content(chunk_size=16384):
                chunks.append(chunk)
                total += len(chunk)
                if total >= 512 * 1024:
                    break
            page = b"".join(chunks).decode("utf-8", errors="ignore")
            title = _extract_meta(page, "og:title") or _extract_meta(page, "twitter:title")
            thumb = _extract_meta(page, "og:image") or _extract_meta(page, "twitter:image")
            author = _extract_meta(page, "og:site_name")
            if title or thumb:
                return {
                    "title": title[:200],
                    "thumbnail": thumb if thumb.startswith(("https://", "http://")) else "",
                    "uploader": author[:120],
                }
        finally:
            resp.close()
    except Exception:
        return None
    return None


def download_thumbnail_cached(url: str) -> Path | None:
    """Download a remote thumbnail into cache directory and return local path."""
    if not url or not url.startswith(("https://", "http://")):
        return None
    THUMB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]
    for ext in (".jpg", ".webp", ".png"):
        existing = THUMB_CACHE_DIR / f"web_{digest}{ext}"
        if existing.is_file() and existing.stat().st_size > 0:
            return existing

    try:
        resp = requests.get(url, headers=_HEADERS, timeout=8)
        if not resp.ok or not resp.content:
            return None
        ctype = (resp.headers.get("content-type") or "").lower()
        if "webp" in ctype:
            ext = ".webp"
        elif "png" in ctype:
            ext = ".png"
        else:
            ext = ".jpg"
        out = THUMB_CACHE_DIR / f"web_{digest}{ext}"
        tmp = out.with_suffix(".tmp")
        tmp.write_bytes(resp.content)
        tmp.replace(out)
        return out
    except Exception:
        return None
