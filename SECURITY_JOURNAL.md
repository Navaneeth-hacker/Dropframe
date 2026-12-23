# Dropframe Security Research Journal (A + C)

- **Target:** Dropframe (`io.github.dropframe.App`, baseline commit `ebbdd5a`)
- **Environment:** HP EliteBook 845 G7, Fedora Linux 45 (Workstation Edition), Python 3.15, GTK 4.24, `yt-dlp`, `FFmpeg 9.0.3`, `LibVLC 3.0.24`, `bwrap` (bubblewrap)
- **Goal:** Threat-model, validate with harmless local PoCs, harden one bug at a time with regression tests, and fuzz Dropframe's own parsers (`hypothesis`).
- **Format per finding:** Threat → Proof of Concept → Root Cause → Fix → Retest

---

## 1. Baseline Verification (Before Code Changes)

1. **Git baseline commit:** `ebbdd5a` (`chore: baseline Dropframe before security audit (A+C)`)
2. **Real E2E probe → download → VLC playback:**
   - Local HTTP server served a real MP4 (`2026-12-11 19-41-39.mp4`, 708,095 bytes).
   - `DropframeEngine.probe_url()` succeeded (`extractor: Generic`).
   - `DropframeEngine.enqueue()` downloaded the file (`status: done`, 708,095 bytes).
   - `VlcBackend` opened and decoded a real `1920x1090` `RV32` frame (`length_ms: 1000`, `VLC 3.0.24 Vetinari`).
   - *Observation:* Both `probe_url()` and `enqueue()` succeeded against `127.0.0.1` loopback.

---

## 2. Explicit Pre-Fix Audit Checks

### Check A: Is `"--"` placed before the URL/path in every subprocess call?
| File & Line | Binary | `"--"` before target? | Notes |
|---|---|---|---|
| `dropframe/engine.py:591` | `yt-dlp` (`probe_url`) | **Yes** | `["--dump-single-json", "--skip-download", "--", url]` |
| `dropframe/engine.py:626` | `yt-dlp` (`probe_playlist`) | **Yes** | `[..., "--", url]` |
| `dropframe/engine.py:795` | `yt-dlp` (thumbnail) | **Yes** | `[..., "-o", out_template, "--", job.url]` |
| `dropframe/engine.py:839` | `yt-dlp` (video/audio) | **Yes** | `[..., "-o", out_template, "--", job.url]` |
| `dropframe/ui/player_view.py:617` | `vlc` (external launch) | **No** | `["vlc", self._current_target]` — **confirmed option injection** |
| `dropframe/ui/queue_page.py:48` | `xdg-open` | **No** | `["xdg-open", str(target)]` (usually absolute `/...`, still add `--`) |
| `dropframe/media_tools.py:63` | `ffprobe` | **No** | Final arg `str(file_path)` has no `--` separator |
| `dropframe/media_tools.py:127,188` | `ffmpeg` | Uses `-i` | Safe against leading `-` option injection |

### Check B: Can a remote title or playlist name escape the download folder?
- **Remote `<title>` PoC:** Served HTML with `<title>../../../../tmp/df_escape_poc</title>`.
  - Result: `yt-dlp` wrote `..⧸..⧸..⧸..⧸tmp⧸df_escape_poc (1).mp4` **inside** `dl_dir` (replaced `/` with Unicode `⧸`). `/tmp/df_escape_poc.mp4` did **not** exist.
- **Playlist name sanitization (`dropframe/config.py:299`):**
  - `sanitize_filename("..")` → `"media"`
  - `sanitize_filename("../etc/passwd")` → `"etc_passwd"`
  - `sanitize_filename(" . . ")` → `"media"`
  - `sanitize_filename("\x00evil")` → `"evil"`
  - `sanitize_filename("-rf")` → `"-rf"` *(leading hyphen preserved — worth stripping)*
- **Defense-in-depth gap:** `engine.py:845` does not assert `out_dir.resolve().is_relative_to(base_dir.resolve())` (only matters if a pre-existing symlink sits inside `download_dir`).

### Check C: Pango markup injection?
- Grepped `dropframe/` for `set_markup` and `use_markup`: **0 hits.** Not vulnerable.

---

## 3. Findings Table (Ranked by Real Risk)

| ID | Severity | Finding | Status | Who is the attacker / What they control |
|---|---|---|---|---|
| **DF-01** | **High** | Unsandboxed `ffmpeg`, `ffprobe`, and `yt-dlp` parsers | Confirmed (code) | Attacker controls remote media bytes/headers/playlists; parsers run with full user permissions while `bwrap` is available on the host. |
| **DF-02** | **Medium** | `LibVLC` in-process parsing + uncapped video height allocation (`vlc_backend.py:107`) | Confirmed (code) | Attacker controls media file/stream headers. `width` is capped at `1920`, `height` is uncapped (`1920 × 32000 × 4` ≈ 245 MB per frame buffer). |
| **DF-03** | **Low–Medium** | SSRF + redirect following + unvalidated/unbounded thumbnail cache write (`preview.py:74,115`) | **Confirmed (PoC)** | Anyone controlling a public page or URL pasted by the user. PoC proved both `302` redirect and `og:image` hit `127.0.0.1` and wrote arbitrary non-image bytes (`CANARY_INTERNAL_RESPONSE_NOT_AN_IMAGE`) to `~/.cache/dropframe/thumbnails/`. |
| **DF-04** | **Low** | External VLC option injection (`player_view.py:617`) + unvalidated Open URL dialog (`player_view.py:596`) | **Confirmed (PoC)** | Anyone convincing a user to paste a `--flag` string into **Open URL…** and click **Open in External VLC** (no scheme check, no `--`). |
| **DF-05** | **Low** | Permissive `is_valid_url()` (`config.py:186`) accepts `\n`, userinfo, and loopback/link-local hosts | **Confirmed (PoC)** | Remote URLs with embedded newlines (`http://example.com\n@evil`), `user:pass@`, or internal hosts. |
| **DF-06** | **Info** | `sanitize_filename()` preserves leading hyphens (`-rf`) and Windows reserved names; no `is_relative_to` check on `out_dir` | **Confirmed (PoC)** | Minor hygiene / defense-in-depth hardening. |

### Rejected / Downgraded Findings (Documented for Portfolio)
- **Remote title path traversal (`../../../../tmp/...`)** — **Rejected:** `yt-dlp` neutralizes `/` into Unicode `⧸` before writing; PoC confirmed no file escaped `dl_dir`.
- **`extra_ytdlp_args` forwarding (`engine.py:517`)** — **Not a bug:** User types these directly into their own local settings (`~/.config/dropframe/settings.json`). Anyone who can edit that file already has code execution as the user.
- **No SHA-256 media hashing** — **Not a bug (missing feature):** Hashes prove post-download integrity (Track D), not that a file is safe to parse.
- **Pango markup injection** — **Not present:** Zero `set_markup` / `use_markup` calls in the UI.

---

## 4. Planned Hardening Sequence (One Bug + Regression Test Each)

1. **DF-03:** Harden `preview.py` — custom IP-pinning/redirect validation blocking loopback/private/link-local/multicast IPs, strict `Content-Type` + image magic-byte check, and streaming byte cap (e.g. 5 MB) on `download_thumbnail_cached()`.
2. **DF-04 + DF-05:** Add `--` to `vlc`, `xdg-open`, and `ffprobe`; validate scheme in `open_url_dialog()`; tighten `is_valid_url()` against control characters/newlines.
3. **DF-02:** Cap `LibVLC` framebuffer `height` and total pixel/byte budget (`max_w * max_h * 4`) in `vlc_backend.py` (plus document the architectural boundary of in-process LibVLC vs helper-process sandboxing).
4. **DF-01:** Wrap `ffmpeg` and `ffprobe` (and optionally `yt-dlp`) in **`bwrap` (bubblewrap)** — `--unshare-all`, no network for `ffmpeg`/`ffprobe`, read-only `/usr` & `/lib*`, minimal writable mount strictly scoped to the target file/output directory.
5. **DF-06 + Track C fuzzing:** Harden `sanitize_filename()` + `is_relative_to()` check, then install `hypothesis` (in a local venv) to property-fuzz `is_valid_url()`, `parse_clip_seconds()`, `sanitize_filename()`, and `safe_format_id()`.

---

## 5. Individual Bug Write-ups

*(To be filled in after each fix: Threat → PoC → Root Cause → Fix → Retest)*
