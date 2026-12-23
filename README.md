# Dropframe

A fast, native **Linux GUI media & audio downloader** built with **GTK4**, **Libadwaita**, **`yt-dlp`**, and **FFmpeg**.

## Features

- **Quality-First Probing (up to 4K / 2160p):** Paste a link to see instant oEmbed/OpenGraph title & cover art while `yt-dlp` inspects available resolutions (`2160p`, `1440p`, `1080p`, `720p`, `480p`, `360p`), FPS badges, codecs, and exact/estimated file sizes.
- **Smart Universal MP4 & Native 4K WEBM:** Prefers H.264/AAC MP4 with `+faststart` for universal playback (with optional automatic H.264 conversion if a site serves VP9-in-MP4), and native VP9/Opus WEBM for 2K/4K streams without slow re-encoding.
- **Audio Extraction & Thumbnails:** Extract **MP3** (`320/192/128 kbps`), **M4A**, **OPUS**, **FLAC**, or **WAV** with embedded metadata and cover art, or save the highest-resolution thumbnail as JPG.
- **Clip / Trim Segments:** Save only a section of a video or audio track using simple start/end timestamps (`90`, `1:30`, `1:02:03`).
- **Playlist Support:** Load playlists up to 200 items, pick specific entries, choose a unified quality preset, and save into a dedicated playlist subfolder with duplicate skipping.
- **Concurrent Transfer Queue:** Run 1–5 simultaneous downloads with live progress, speed, ETA, cancel, retry, and persistent history.
- **Built-in Library Browser:** Search, filter (`Video` / `Audio` / `Images`), sort, preview thumbnails/durations, play, reveal in file manager, copy path, or move to Trash.
- **Built-in VLC Player (`libvlc`):** Play any local video, audio file, or direct network stream right inside Dropframe via native Wayland `Gdk.MemoryTexture` rendering — with seek bar, volume/mute, speed control (`0.5×`–`2×`), audio & subtitle track switching, external `.srt/.ass/.vtt` loading, drag-and-drop, fullscreen (`F`), keyboard shortcuts, and one-click external VLC handoff.
- **Desktop Integration:** Adaptive Light/Dark/System theme, clipboard link hint banner, desktop notifications, and a Preferences dialog (including one-click `yt-dlp` updates).

## Requirements

- Linux with GTK 4, Libadwaita 1, PyGObject (`gi`), Python 3.10+
- `yt-dlp` and `ffmpeg` / `ffprobe`
- `vlc` / `libvlc` and `python3-vlc` (for the built-in VLC player)
- Python `requests`

## Run & Install

```bash
# Run directly
python3 main.py

# Install launcher, desktop entry, and icon
chmod +x install.sh && ./install.sh
dropframe
```

## License

**Free to Use — Proprietary (Not Open Source).**
Copyright © 2026 Navaneeth. All rights reserved.

Dropframe may be installed and used free of charge, but copying, modifying, redistributing, rebranding, or selling Dropframe or its source code without written permission is prohibited. See [LICENSE](LICENSE) for full terms and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for third-party runtime components (`yt-dlp`, `FFmpeg`, `LibVLC`, `GTK 4`, `Libadwaita`, `requests`, `OpenSSH`).
