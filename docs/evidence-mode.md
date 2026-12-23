# Dropframe Evidence Mode

Evidence Mode captures online media for OSINT and forensic study into self-contained, hash-sealed, SSH-signed case folders under `~/Dropframe-Cases/<generated-id>/`. Normal Dropframe downloads and playback remain unchanged.

---

## Case Layout

```text
~/Dropframe-Cases/<YYYYMMDDTHHMMSSZ-8hex>/
├── media/              # Raw downloaded streams (capture.<format_id>.<ext>)
├── metadata/           # Sidecar .info.json and thumbnail files
├── capture.json        # Redacted URL, UTC start/end, tool versions, yt-dlp args, status
├── report.html         # Static CSP-locked HTML summary (generated BEFORE hashing)
├── manifest.json       # SHA-256 + byte size of every file except itself and .sig
└── manifest.json.sig   # Detached OpenSSH signature (namespace: dropframe)
```

Signing keys and `allowed_signers` live **outside** all case folders at `~/.config/dropframe/evidence/` (`0700` dir, `0600` private key) and are never committed or exported.

---

## Threat Model

| Threat | Mitigation |
|---|---|
| Remote title / filename path traversal or shell option injection | Local generated case IDs; fixed basename `capture.%(format_id)s.%(ext)s`; `--restrict-filenames`; `--` placed before URL; symlink/escape audit (`assert_no_symlinks_or_escape`) |
| Symlink swap during hashing or verification | `os.walk(..., followlinks=False)` plus `O_NOFOLLOW` in `sha256_file()`; manifest relative path validation rejecting `..`, absolute paths, and symlinks |
| Post-capture tampering (edit, delete, or add file) | SHA-256 + byte-size manifest (`PASS` / `MODIFIED` / `MISSING` / `ADDED`); sealed files marked read-only (`0444`) |
| Attacker rewrites both a file and `manifest.json` | Detached OpenSSH signature (`ssh-keygen -Y sign/verify -n dropframe`); `verify_case()` returns `BAD SIGNATURE` when signature is invalid or missing |
| Stored XSS inside `report.html` via remote titles/metadata | Every dynamic value passed through `html.escape(..., quote=True)`; strict CSP (`default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; script-src 'none'`); zero remote resources |
| Secret leakage in `capture.json` | `sanitize_args_for_log()` and `redact_url_credentials()` strip cookies paths, proxy passwords, and URL `user:pass@` before writing `capture.json` |
| Sensitive metadata leakage when sharing a case | Export dialog warns that `.info.json` may hold headers, signed URLs, and your IP; **Redacted Copy** scrubs sensitive keys/query params/IPv4s, removes `manifest.json.sig`, writes `REDACTED_COPY.txt`, and banners `report.html` |
| Accidental deletion/conversion of evidence via Library | Cases live in `~/Dropframe-Cases/` outside `~/Downloads/Dropframe/`, and `LibraryPage._confirm_trash()` explicitly blocks paths inside `~/Dropframe-Cases/` |
| Incomplete/cancelled capture mistaken for sealed evidence | `capture.json` records `status: "incomplete"` and `sealed: false`; `build_manifest()` refuses to seal anything unless `status == "complete"` |

---

## Design Details

- **Raw capture flags (`dropframe/evidence.py`):**
  `--ignore-config --no-playlist --no-color --newline --restrict-filenames --fixup never --no-overwrites --no-mtime --write-info-json --write-thumbnail -f "bv*,ba" -- <url>`
  No merging, remuxing, transcoding, trimming, or metadata/tag embedding is performed.
- **Manifest order:**
  1. Capture completes (`status == "complete"`).
  2. `generate_report()` writes `report.html`.
  3. `build_manifest()` sets `sealed: true` in `capture.json`, hashes every file except `manifest.json` and `manifest.json.sig`, writes `manifest.json`, and sets sealed files to `0444`.
  4. `sign_manifest()` runs `ssh-keygen -Y sign -f <key> -n dropframe manifest.json` and marks `manifest.json.sig` `0444`.
- **Verification command equivalent:**
  ```bash
  ssh-keygen -Y verify -f ~/.config/dropframe/evidence/allowed_signers \
    -I dropframe-local -n dropframe -s manifest.json.sig < manifest.json
  ```
- **UI integration:**
  - **Fetch tab:** `Evidence Mode` toggle switches the primary action to **Capture Evidence**; capture, report generation, hashing, sealing, and signing all run off the GTK main thread.
  - **Cases tab:** Lists local cases with status pills and off-thread **Verify**, **Report**, **Export…**, and **Open Folder** buttons.

---

## Verification & Test Results (Executed)

| Phase | Commit | Checks Run | Result |
|---|---|---|---|
| **Phase 0** | `9b6c535` | Clean git baseline, `OpenSSH_10.6p1`, local HTTP E2E probe → download (`708,095 B`) → `LibVLC` `1920×1090` frame decode | **PASS** |
| **Phase 1** | `01acb3f` | Hostile `<title>../../../../tmp/df_ev_escape<script>alert(1)</script></title>` capture (`capture.0.mp4`, `capture.0.info.json`), exact flags & forbidden-flag check, failed/cancelled marked `incomplete`, credential redaction, symlink rejection | **PASS** |
| **Phase 2** | `a892ccc` | Incomplete capture refused sealing, `0444` read-only mode, untouched `PASS`, 1-byte flip `MODIFIED`, deleted file `MISSING`, planted file `ADDED`, escaping `../../etc/hostname` manifest entry rejected | **PASS** |
| **Phase 3** | `e6925ed` | Clean `verify_case()` `PASS`, forged manifest + modified media file detected as `BAD SIGNATURE`, missing `.sig` detected as `BAD SIGNATURE`, signing key inside case dir rejected | **PASS** |
| **Phase 4** | `c22a3b6` | GTK4/Libadwaita launch, `Evidence Mode` toggle switches CTA & hides normal UI, `Cases` tab renders case row, `LibraryPage._confirm_trash()` blocks case paths | **PASS** |
| **Phase 5** | `94eebb6` | `report.html` generated before hashing and included in `manifest.json`, `<script>` escaped as `&lt;script&gt;`, strict CSP, zero remote resources, limits notice present, redacted copy scrubs `Cookie`/signed query params/`203.0.113.42` while original case still verifies `PASS` | **PASS** |

---

## Known Limits

**Shows files match what was signed. Does not prove content is true or when it was captured. Not certified for court use.**

Additional practical limits:
- Auto-generated signing key (`~/.config/dropframe/evidence/evidence_ed25519`) has no passphrase for unattended signing; for stronger key protection, configure a passphrase-protected or hardware-backed SSH key externally.
- Capture timestamps come from the local system clock (`UTC`), not an external RFC 3161 trusted timestamp authority.
- Redaction scrubs common sensitive keys (`http_headers`, `cookies`, `authorization`, etc.), signed query parameters (`sig`, `token`, `expire`, `ip`, etc.), and IPv4 literals — always manually review redacted `.info.json` files before sharing (e.g., IPv6 addresses or site-specific custom fields).
- `yt-dlp`, `ffmpeg`, and `ffprobe` are not yet sandboxed inside `bwrap`; see [SECURITY_JOURNAL.md](../SECURITY_JOURNAL.md) for the separate hardening roadmap.
