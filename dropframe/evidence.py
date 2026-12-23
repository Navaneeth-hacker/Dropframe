"""Evidence Mode core engine for Dropframe (Phase 1: forensic-style capture).

Design principles:
- Generated local case IDs under ~/Dropframe-Cases/<case-id>/ (never built from remote titles).
- Raw untouched capture: --ignore-config, --fixup never, --no-overwrites, --no-mtime,
  --write-info-json, --write-thumbnail, -f "bv*,ba", "--" before URL.
- No merging, remuxing, transcoding, trimming, or metadata/tag embedding.
- No secrets (cookies / proxy passwords / URL userinfo) stored in capture.json.
- Failed or cancelled captures are recorded as status="incomplete" and never sealed.
- Symlinks and paths escaping the case directory are strictly rejected.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse, urlunparse

from .config import Settings

DEFAULT_CASES_ROOT = Path.home() / "Dropframe-Cases"
_SAFE_CASE_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_case_id() -> str:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{ts}-{secrets.token_hex(4)}"


def is_safe_case_id(case_id: str) -> bool:
    return bool(_SAFE_CASE_ID_RE.fullmatch(case_id or ""))


def is_path_inside_case_dir(path: Path, cases_root: Path = DEFAULT_CASES_ROOT) -> bool:
    """Return True if path resolves inside cases_root (used to protect case files from Library deletion)."""
    try:
        root = cases_root.expanduser().resolve()
        cand = path.expanduser().resolve()
        return cand == root or cand.is_relative_to(root)
    except Exception:
        return False


def validate_capture_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw or len(raw) > 2048:
        raise ValueError("URL must be non-empty and under 2048 characters.")
    if _CONTROL_CHARS_RE.search(raw):
        raise ValueError("URL contains disallowed control characters.")
    if raw.startswith("-"):
        raise ValueError("URL must not start with '-'.")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Evidence Mode only accepts http:// or https:// URLs.")
    return raw


def redact_url_credentials(url: str) -> str:
    """Strip any user:pass@ credentials from a URL before logging into capture.json."""
    try:
        p = urlparse(url)
        if p.username is not None or p.password is not None:
            host = p.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            netloc = f"***:***@{host}"
            if p.port is not None:
                netloc = f"{netloc}:{p.port}"
            return urlunparse((p.scheme, netloc, p.path, p.params, p.query, p.fragment))
    except Exception:
        pass
    return url


def sanitize_args_for_log(args: list[str]) -> list[str]:
    """Ensure cookies paths and proxy/URL passwords never appear in capture.json."""
    out: list[str] = []
    redact_next: str | None = None
    for tok in args:
        if redact_next == "cookies":
            out.append("<redacted-cookies-file>")
            redact_next = None
            continue
        if redact_next == "proxy":
            out.append(redact_url_credentials(tok))
            redact_next = None
            continue
        if tok == "--cookies":
            out.append(tok)
            redact_next = "cookies"
            continue
        if tok == "--proxy":
            out.append(tok)
            redact_next = "proxy"
            continue
        if tok.startswith("--cookies="):
            out.append("--cookies=<redacted-cookies-file>")
            continue
        if tok.startswith("--proxy="):
            out.append("--proxy=" + redact_url_credentials(tok.split("=", 1)[1]))
            continue
        if tok.startswith(("http://", "https://", "socks4://", "socks5://", "socks5h://")):
            out.append(redact_url_credentials(tok))
            continue
        out.append(tok)
    return out


def assert_no_symlinks_or_escape(case_dir: Path) -> list[Path]:
    """Walk case_dir without following symlinks; raise ValueError on any symlink or escape."""
    root = case_dir.resolve(strict=True)
    if case_dir.is_symlink():
        raise ValueError(f"Case directory itself is a symlink: {case_dir}")

    collected: list[Path] = []
    for cur, dirnames, filenames in os.walk(root, followlinks=False):
        cur_p = Path(cur)
        for d in dirnames:
            dp = cur_p / d
            if dp.is_symlink():
                raise ValueError(f"Refusing symlink directory inside case: {dp}")
            if not dp.resolve().is_relative_to(root):
                raise ValueError(f"Directory escapes case folder: {dp}")
        for fn in filenames:
            fp = cur_p / fn
            if fp.is_symlink():
                raise ValueError(f"Refusing symlink file inside case: {fp}")
            if not fp.resolve().is_relative_to(root):
                raise ValueError(f"File escapes case folder: {fp}")
            collected.append(fp)
    return sorted(collected)


def _probe_version(cmd: list[str]) -> str:
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True, timeout=6)
        first = out.splitlines()[0].strip() if out else ""
        return first[:160] or "unknown"
    except Exception:
        return "unavailable"


def collect_tool_versions(settings: Settings) -> dict[str, str]:
    return {
        "yt_dlp": _probe_version([settings.resolved_ytdlp(), "--version"]),
        "ffmpeg": _probe_version([settings.resolved_ffmpeg(), "-version"]),
        "ffprobe": _probe_version([settings.resolved_ffprobe(), "-version"]),
        "ssh_keygen": _probe_version(["ssh-keygen", "-V"]),
        "python": _probe_version(["python3", "--version"]),
    }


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


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def build_evidence_ytdlp_args(
    settings: Settings,
    case_dir: Path,
    url: str,
) -> list[str]:
    """Build strict forensic yt-dlp command with zero post-processing or remote filenames."""
    media_dir = case_dir / "media"
    meta_dir = case_dir / "metadata"

    args = [
        settings.resolved_ytdlp(),
        "--ignore-config",
        "--no-playlist",
        "--no-color",
        "--newline",
        "--restrict-filenames",
        "--fixup", "never",
        "--no-overwrites",
        "--no-mtime",
        "--write-info-json",
        "--write-thumbnail",
        "-f", "bv*,ba",
        "-P", f"home:{media_dir}",
        "-P", f"infojson:{meta_dir}",
        "-P", f"thumbnail:{meta_dir}",
        "-o", "capture.%(format_id)s.%(ext)s",
        "-o", "infojson:capture.%(format_id)s.%(ext)s",
        "-o", "thumbnail:capture.%(format_id)s.%(ext)s",
    ]
    if settings.proxy_url.strip():
        args.extend(["--proxy", settings.proxy_url.strip()])
    args.extend(["--", url])
    return args


def _relocate_metadata_files(case_dir: Path) -> None:
    """Safety net: move any sidecar .info.json or thumbnail accidentally written to media/ into metadata/."""
    media_dir = case_dir / "media"
    meta_dir = case_dir / "metadata"
    for p in list(media_dir.iterdir()):
        if p.is_symlink() or not p.is_file():
            continue
        name_l = p.name.lower()
        if name_l.endswith(".info.json") or name_l.endswith((".jpg", ".jpeg", ".png", ".webp")):
            dest = meta_dir / p.name
            if not dest.exists():
                p.replace(dest)


def capture_evidence(
    settings: Settings,
    url: str,
    *,
    cases_root: Path = DEFAULT_CASES_ROOT,
    cancel_event: threading.Event | None = None,
    on_status: Callable[[str], None] | None = None,
    timeout_sec: int = 300,
) -> dict[str, Any]:
    """Capture untrusted online media into an isolated case folder under cases_root.

    Returns capture metadata dict (also written to <case_dir>/capture.json).
    On failure or cancellation, marks status="incomplete" and never seals.
    """
    clean_url = validate_capture_url(url)
    root = Path(cases_root).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink():
        raise ValueError("Cases root must not be a symlink.")

    case_id = generate_case_id()
    case_dir = root / case_id
    media_dir = case_dir / "media"
    meta_dir = case_dir / "metadata"
    media_dir.mkdir(parents=True, exist_ok=False)
    meta_dir.mkdir(parents=True, exist_ok=False)

    started_utc = utc_now_iso()
    versions = collect_tool_versions(settings)
    cmd = build_evidence_ytdlp_args(settings, case_dir, clean_url)
    logged_args = sanitize_args_for_log(cmd)

    record: dict[str, Any] = {
        "schema_version": 1,
        "case_id": case_id,
        "case_dir": str(case_dir),
        "url": redact_url_credentials(clean_url),
        "status": "incomplete",
        "sealed": False,
        "started_utc": started_utc,
        "ended_utc": None,
        "tool_versions": versions,
        "ytdlp_args": logged_args,
        "exit_code": None,
        "error": "",
    }
    _write_json_atomic(case_dir / "capture.json", record)

    if on_status:
        on_status(f"Capturing into {case_id}…")

    proc: subprocess.Popen | None = None
    stderr_tail: list[str] = []
    cancelled = False
    timed_out = False

    try:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("Cancelled.")

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            text=True,
            bufsize=1,
        )

        def _watch():
            nonlocal cancelled, timed_out
            import time
            deadline = time.monotonic() + timeout_sec
            while proc and proc.poll() is None:
                if cancel_event and cancel_event.is_set():
                    cancelled = True
                    _kill_proc_group(proc)
                    return
                if time.monotonic() > deadline:
                    timed_out = True
                    _kill_proc_group(proc)
                    return
                time.sleep(0.15)

        wt = threading.Thread(target=_watch, daemon=True)
        wt.start()

        assert proc.stdout is not None
        for line in proc.stdout:
            s = line.strip()
            if not s:
                continue
            stderr_tail.append(s)
            if len(stderr_tail) > 15:
                stderr_tail.pop(0)

        rc = proc.wait()
        record["exit_code"] = rc

        if cancelled or (cancel_event and cancel_event.is_set()):
            raise RuntimeError("Capture cancelled by user.")
        if timed_out:
            raise RuntimeError(f"Capture timed out after {timeout_sec}s.")
        if rc != 0:
            raise RuntimeError("\n".join(stderr_tail[-4:]) or f"yt-dlp exited with code {rc}")

        _relocate_metadata_files(case_dir)
        files = assert_no_symlinks_or_escape(case_dir)
        media_files = [f for f in files if f.parent == media_dir and not f.name.endswith((".part", ".ytdl"))]
        if not media_files:
            raise RuntimeError("yt-dlp finished without writing any media file.")

        record["status"] = "complete"
        record["error"] = ""
    except Exception as exc:
        record["status"] = "incomplete"
        record["sealed"] = False
        record["error"] = str(exc)[:400]
    finally:
        if proc is not None and proc.poll() is None:
            _kill_proc_group(proc)
        record["ended_utc"] = utc_now_iso()
        _write_json_atomic(case_dir / "capture.json", record)

    return record


def list_cases(cases_root: Path = DEFAULT_CASES_ROOT) -> list[dict[str, Any]]:
    """List local Evidence cases safely without following symlinks."""
    root = Path(cases_root).expanduser()
    if not root.is_dir() or root.is_symlink():
        return []
    out: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir(), reverse=True):
        if entry.is_symlink() or not entry.is_dir():
            continue
        cap_file = entry / "capture.json"
        if cap_file.is_symlink() or not cap_file.is_file():
            continue
        try:
            cap = json.loads(cap_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(cap, dict):
            continue
        cap["case_dir"] = str(entry)
        cap["case_id"] = str(cap.get("case_id") or entry.name)
        cap["has_manifest"] = (entry / "manifest.json").is_file() and not (entry / "manifest.json").is_symlink()
        cap["has_signature"] = (entry / "manifest.json.sig").is_file() and not (entry / "manifest.json.sig").is_symlink()
        cap["has_report"] = (entry / "report.html").is_file() and not (entry / "report.html").is_symlink()
        out.append(cap)
    return out


# ── Phase 2: SHA-256 Manifest, Verification & Read-Only Sealing ────────────

_EXCLUDED_FROM_MANIFEST = frozenset({"manifest.json", "manifest.json.sig"})


def sha256_file(path: Path) -> tuple[int, str]:
    """Compute (size_bytes, sha256_hex) opening with O_NOFOLLOW to avoid symlink races."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    h = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(fd, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
                total += len(chunk)
    except Exception:
        raise
    return total, h.hexdigest()


def _validate_manifest_relpath(rel: str, root: Path) -> Path:
    if not isinstance(rel, str) or not rel or rel.startswith(("/", "\\")) or "\x00" in rel:
        raise ValueError(f"Invalid manifest path: {rel!r}")
    parts = Path(rel).parts
    if any(p in ("..", "") for p in parts):
        raise ValueError(f"Escaping manifest path: {rel!r}")
    target = (root / rel)
    if target.is_symlink():
        raise ValueError(f"Symlink at manifest path: {rel!r}")
    if not target.resolve().is_relative_to(root):
        raise ValueError(f"Manifest path escapes case folder: {rel!r}")
    return target


def set_files_readonly(case_dir: Path) -> None:
    """Set all files inside case_dir read-only (0444)."""
    files = assert_no_symlinks_or_escape(case_dir)
    for fp in files:
        os.chmod(fp, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)


def build_manifest(case_dir: Path, *, seal_readonly: bool = True) -> dict[str, Any]:
    """Hash every file in case_dir except manifest.json and manifest.json.sig.

    Refuses to seal incomplete captures.
    """
    root = case_dir.resolve(strict=True)
    cap_path = root / "capture.json"
    if cap_path.is_symlink() or not cap_path.is_file():
        raise ValueError("Missing capture.json; cannot build manifest.")
    cap = json.loads(cap_path.read_text(encoding="utf-8"))
    if cap.get("status") != "complete":
        raise ValueError("Refusing to seal an incomplete capture.")

    # Mark sealed in capture.json before hashing it so the hash covers final state
    if not cap.get("sealed"):
        cap["sealed"] = True
        cap["sealed_utc"] = utc_now_iso()
        if cap_path.exists():
            try:
                os.chmod(cap_path, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
        _write_json_atomic(cap_path, cap)

    all_files = assert_no_symlinks_or_escape(root)
    entries: list[dict[str, Any]] = []
    for fp in all_files:
        rel = fp.relative_to(root).as_posix()
        if rel in _EXCLUDED_FROM_MANIFEST:
            continue
        size, digest = sha256_file(fp)
        entries.append({"path": rel, "size": size, "sha256": digest})

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "case_id": str(cap.get("case_id") or root.name),
        "created_utc": utc_now_iso(),
        "algorithm": "sha256",
        "files": entries,
    }
    manifest_path = root / "manifest.json"
    if manifest_path.exists() and not manifest_path.is_symlink():
        try:
            os.chmod(manifest_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
    _write_json_atomic(manifest_path, manifest)

    if seal_readonly:
        set_files_readonly(root)
    return manifest


def verify_manifest(case_dir: Path) -> dict[str, Any]:
    """Verify every file in case_dir against manifest.json.

    Returns dict with:
      overall: "PASS" | "FAIL"
      counts: {"PASS": n, "MODIFIED": n, "MISSING": n, "ADDED": n}
      results: [{"path": str, "status": str, "detail": str}, ...]
      error: str
    """
    counts = {"PASS": 0, "MODIFIED": 0, "MISSING": 0, "ADDED": 0}
    results: list[dict[str, str]] = []

    try:
        root = case_dir.resolve(strict=True)
        actual_files = assert_no_symlinks_or_escape(root)
    except Exception as exc:
        return {
            "overall": "FAIL",
            "counts": counts,
            "results": results,
            "error": str(exc),
        }

    manifest_path = root / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return {
            "overall": "FAIL",
            "counts": counts,
            "results": results,
            "error": "Missing or invalid manifest.json.",
        }

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        entries = manifest.get("files")
        if not isinstance(entries, list):
            raise ValueError("manifest.json 'files' must be a list.")
    except Exception as exc:
        return {
            "overall": "FAIL",
            "counts": counts,
            "results": results,
            "error": f"Corrupt manifest.json: {exc}",
        }

    expected_paths: set[str] = set()
    for item in entries:
        if not isinstance(item, dict):
            continue
        rel = item.get("path", "")
        exp_size = item.get("size")
        exp_hash = str(item.get("sha256") or "").lower()
        try:
            fp = _validate_manifest_relpath(rel, root)
        except ValueError as exc:
            counts["MODIFIED"] += 1
            results.append({"path": str(rel), "status": "MODIFIED", "detail": str(exc)})
            continue

        expected_paths.add(rel)
        if not fp.is_file():
            counts["MISSING"] += 1
            results.append({"path": rel, "status": "MISSING", "detail": "File removed from case."})
            continue
        try:
            act_size, act_hash = sha256_file(fp)
        except Exception as exc:
            counts["MODIFIED"] += 1
            results.append({"path": rel, "status": "MODIFIED", "detail": f"Unreadable: {exc}"})
            continue

        if act_size == exp_size and act_hash == exp_hash:
            counts["PASS"] += 1
            results.append({"path": rel, "status": "PASS", "detail": f"{act_size} B"})
        else:
            counts["MODIFIED"] += 1
            results.append({
                "path": rel,
                "status": "MODIFIED",
                "detail": f"Expected {exp_hash[:12]}… ({exp_size} B), got {act_hash[:12]}… ({act_size} B)",
            })

    for fp in actual_files:
        rel = fp.relative_to(root).as_posix()
        if rel in _EXCLUDED_FROM_MANIFEST or rel in expected_paths:
            continue
        counts["ADDED"] += 1
        results.append({"path": rel, "status": "ADDED", "detail": "Unexpected extra file in case."})

    overall = "PASS" if (counts["MODIFIED"] == 0 and counts["MISSING"] == 0 and counts["ADDED"] == 0) else "FAIL"
    return {
        "overall": overall,
        "counts": counts,
        "results": results,
        "error": "",
    }


# ── Phase 3: SSH Signing & Verification (ssh-keygen -Y) ───────────────────

DEFAULT_KEY_DIR = Path.home() / ".config" / "dropframe" / "evidence"
SIGN_NAMESPACE = "dropframe"
DEFAULT_SIGNER_ID = "dropframe-local"


def _assert_outside_case(path: Path, case_dir: Path, label: str) -> Path:
    resolved = path.expanduser().resolve()
    croot = case_dir.resolve()
    if resolved == croot or resolved.is_relative_to(croot):
        raise ValueError(f"{label} must stay outside the case folder: {path}")
    return resolved


def ensure_signing_key(
    key_dir: Path = DEFAULT_KEY_DIR,
    signer_id: str = DEFAULT_SIGNER_ID,
) -> tuple[Path, Path, str]:
    """Ensure an ed25519 signing key and allowed_signers file exist outside case folders."""
    kdir = Path(key_dir).expanduser()
    kdir.mkdir(parents=True, exist_ok=True)
    os.chmod(kdir, 0o700)

    priv = kdir / "evidence_ed25519"
    pub = kdir / "evidence_ed25519.pub"
    allowed = kdir / "allowed_signers"

    if not priv.is_file():
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", signer_id, "-f", str(priv)],
            check=True,
            timeout=15,
        )
        os.chmod(priv, 0o600)
        os.chmod(pub, 0o644)

    if not allowed.is_file():
        pub_line = pub.read_text(encoding="utf-8").strip()
        allowed.write_text(f"{signer_id} namespaces=\"{SIGN_NAMESPACE}\" {pub_line}\n", encoding="utf-8")
        os.chmod(allowed, 0o644)

    return priv, allowed, signer_id


def sign_manifest(case_dir: Path, key_path: Path) -> Path:
    """Sign <case_dir>/manifest.json using ssh-keygen -Y sign -f <key> -n dropframe manifest.json."""
    root = case_dir.resolve(strict=True)
    manifest_path = root / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("manifest.json is missing or invalid; cannot sign.")
    kpath = _assert_outside_case(Path(key_path), root, "Signing key")
    if not kpath.is_file():
        raise ValueError(f"Signing key not found: {kpath}")

    sig_path = root / "manifest.json.sig"
    if sig_path.exists() and not sig_path.is_symlink():
        try:
            os.chmod(sig_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        sig_path.unlink(missing_ok=True)

    # ssh-keygen -Y sign writes <file>.sig next to <file> when invoked with the filename
    res = subprocess.run(
        ["ssh-keygen", "-Y", "sign", "-f", str(kpath), "-n", SIGN_NAMESPACE, "manifest.json"],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=20,
    )
    if res.returncode != 0 or not sig_path.is_file():
        msg = (res.stderr or res.stdout or "").strip()[:300]
        raise RuntimeError(f"ssh-keygen signing failed: {msg or f'exit {res.returncode}'}")

    os.chmod(sig_path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    return sig_path


def verify_manifest_signature(
    case_dir: Path,
    allowed_signers: Path,
    signer_id: str = DEFAULT_SIGNER_ID,
) -> dict[str, Any]:
    """Verify manifest.json.sig via ssh-keygen -Y verify. Returns status PASS or BAD SIGNATURE."""
    try:
        root = case_dir.resolve(strict=True)
        allowed_path = _assert_outside_case(Path(allowed_signers), root, "allowed_signers")
    except Exception as exc:
        return {"status": "BAD SIGNATURE", "detail": str(exc)}

    manifest_path = root / "manifest.json"
    sig_path = root / "manifest.json.sig"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return {"status": "BAD SIGNATURE", "detail": "Missing or invalid manifest.json."}
    if sig_path.is_symlink() or not sig_path.is_file():
        return {"status": "BAD SIGNATURE", "detail": "Missing manifest.json.sig."}
    if not allowed_path.is_file():
        return {"status": "BAD SIGNATURE", "detail": f"Missing allowed_signers file: {allowed_path}"}

    try:
        manifest_bytes = manifest_path.read_bytes()
        res = subprocess.run(
            [
                "ssh-keygen", "-Y", "verify",
                "-f", str(allowed_path),
                "-I", signer_id,
                "-n", SIGN_NAMESPACE,
                "-s", str(sig_path),
            ],
            input=manifest_bytes,
            capture_output=True,
            timeout=15,
        )
        out = ((res.stdout or b"") + (res.stderr or b"")).decode("utf-8", errors="ignore").strip()
        if res.returncode == 0:
            return {"status": "PASS", "detail": out or "Good signature."}
        return {"status": "BAD SIGNATURE", "detail": out or f"ssh-keygen verify exited {res.returncode}"}
    except Exception as exc:
        return {"status": "BAD SIGNATURE", "detail": str(exc)}


def verify_case(
    case_dir: Path,
    allowed_signers: Path | None = None,
    signer_id: str = DEFAULT_SIGNER_ID,
) -> dict[str, Any]:
    """Run full integrity + SSH signature verification on a case directory."""
    mres = verify_manifest(case_dir)
    if allowed_signers is None:
        allowed_signers = DEFAULT_KEY_DIR / "allowed_signers"
    sres = verify_manifest_signature(case_dir, allowed_signers, signer_id)
    overall = "PASS" if (mres["overall"] == "PASS" and sres["status"] == "PASS") else (
        "BAD SIGNATURE" if sres["status"] != "PASS" else "FAIL"
    )
    return {
        "overall": overall,
        "manifest": mres,
        "signature": sres,
    }


# ── Phase 5: Static HTML Report & Redacted Export ─────────────────────────

EVIDENCE_LIMITS_TEXT = (
    "Shows files match what was signed. Does not prove content is true or when "
    "it was captured. Not certified for court use."
)

_SENSITIVE_JSON_KEYS = frozenset({
    "http_headers",
    "cookies",
    "cookie",
    "authorization",
    "set-cookie",
    "x-forwarded-for",
    "x-real-ip",
})
_IPV4_RE = re.compile(r"\b(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b")
_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:sig|signature|token|expire|expires|ip|key|policy|lsig|lmt|sparams|id|ei|api_key|access_token)=)[^&#\"'\s]+",
    re.IGNORECASE,
)


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""), quote=True)


def generate_report(case_dir: Path, *, redacted_banner: bool = False) -> Path:
    """Create a self-contained static report.html (zero scripts, zero remote resources).

    Must be called BEFORE build_manifest() so report.html is hashed and signed.
    """
    root = case_dir.resolve(strict=True)
    cap_path = root / "capture.json"
    if cap_path.is_symlink() or not cap_path.is_file():
        raise ValueError("Missing capture.json; cannot generate report.")
    cap = json.loads(cap_path.read_text(encoding="utf-8"))

    # Gather file inventory (excluding report.html itself, manifest.json, manifest.json.sig)
    all_files = assert_no_symlinks_or_escape(root)
    rows_html: list[str] = []
    for fp in all_files:
        rel = fp.relative_to(root).as_posix()
        if rel in ("report.html", "manifest.json", "manifest.json.sig"):
            continue
        size, digest = sha256_file(fp)
        rows_html.append(
            f"<tr><td class='mono'>{_esc(rel)}</td>"
            f"<td class='num mono'>{_esc(size)}</td>"
            f"<td class='mono hash'>{_esc(digest)}</td></tr>"
        )

    # Read optional title from first .info.json safely as escaped text only
    remote_title = ""
    meta_dir = root / "metadata"
    if meta_dir.is_dir() and not meta_dir.is_symlink():
        for mf in sorted(meta_dir.iterdir()):
            if mf.is_symlink() or not mf.is_file() or not mf.name.lower().endswith(".info.json"):
                continue
            try:
                info_obj = json.loads(mf.read_text(encoding="utf-8"))
                if isinstance(info_obj, dict) and info_obj.get("title"):
                    remote_title = str(info_obj["title"])[:300]
                    break
            except Exception:
                continue

    vers = cap.get("tool_versions") if isinstance(cap.get("tool_versions"), dict) else {}
    ver_rows = "".join(
        f"<tr><th>{_esc(k)}</th><td class='mono'>{_esc(v)}</td></tr>"
        for k, v in vers.items()
    )
    args_text = " ".join(str(a) for a in (cap.get("ytdlp_args") or []))

    banner_html = (
        "<div class='warn'><strong>REDACTED COPY:</strong> This export has redacted metadata "
        "(headers, signed URL parameters, and IPv4 addresses removed) and is "
        "<strong>NOT the signed original</strong>.</div>"
        if redacted_banner else ""
    )

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; script-src 'none';">
<title>Dropframe Evidence Report — {_esc(cap.get("case_id"))}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #0d1117; color: #e6edf3; margin: 0; padding: 28px; line-height: 1.5; }}
  .wrap {{ max-width: 980px; margin: 0 auto; }}
  h1 {{ margin: 0 0 6px; font-size: 22px; }}
  h2 {{ margin: 26px 0 10px; font-size: 14px; text-transform: uppercase; letter-spacing: 0.08em; color: #8b949e; }}
  .card {{ background: #161b22; border: 1px solid #30363d; border-radius: 10px; padding: 16px; }}
  .warn {{ background: #3b1d1d; border: 1px solid #b91c1c; color: #fecaca; border-radius: 10px; padding: 12px 16px; margin-bottom: 16px; }}
  .limits {{ background: #1c2433; border: 1px solid #14b8a6; color: #ccfbf1; border-radius: 10px; padding: 12px 16px; margin-top: 20px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #21262d; vertical-align: top; }}
  th {{ color: #8b949e; width: 180px; font-weight: 600; }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }}
  .num {{ text-align: right; white-space: nowrap; }}
  .hash {{ word-break: break-all; color: #7ee787; }}
  pre {{ background: #0d1117; border: 1px solid #30363d; border-radius: 8px; padding: 12px; overflow-x: auto; white-space: pre-wrap; word-break: break-all; }}
</style>
</head>
<body>
<div class="wrap">
  {banner_html}
  <h1>Dropframe Evidence Report</h1>
  <div class="mono" style="color:#8b949e">Case ID: {_esc(cap.get("case_id"))} · Status: {_esc(cap.get("status"))}</div>

  <h2>Capture Summary</h2>
  <div class="card">
    <table>
      <tr><th>Source URL</th><td class="mono">{_esc(cap.get("url"))}</td></tr>
      <tr><th>Remote Title (untrusted)</th><td>{_esc(remote_title or "(none)")}</td></tr>
      <tr><th>Started (UTC)</th><td class="mono">{_esc(cap.get("started_utc"))}</td></tr>
      <tr><th>Ended (UTC)</th><td class="mono">{_esc(cap.get("ended_utc"))}</td></tr>
      <tr><th>Exit Code</th><td class="mono">{_esc(cap.get("exit_code"))}</td></tr>
      <tr><th>Error</th><td>{_esc(cap.get("error") or "None")}</td></tr>
    </table>
  </div>

  <h2>Tool Versions</h2>
  <div class="card"><table>{ver_rows}</table></div>

  <h2>yt-dlp Command</h2>
  <pre class="mono">{_esc(args_text)}</pre>

  <h2>Captured Files (SHA-256)</h2>
  <div class="card">
    <table>
      <tr><th>Path</th><th class="num">Size (B)</th><th>SHA-256</th></tr>
      {"".join(rows_html)}
    </table>
  </div>

  <div class="limits">
    <strong>Known Limits:</strong> {_esc(EVIDENCE_LIMITS_TEXT)}
  </div>
</div>
</body>
</html>
"""
    report_path = root / "report.html"
    if report_path.exists() and not report_path.is_symlink():
        try:
            os.chmod(report_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
    tmp = report_path.with_suffix(".html.tmp")
    tmp.write_text(doc, encoding="utf-8")
    tmp.replace(report_path)
    return report_path


def _redact_json_value(val: Any) -> Any:
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for k, v in val.items():
            if str(k).lower() in _SENSITIVE_JSON_KEYS:
                out[k] = "<REDACTED>"
            else:
                out[k] = _redact_json_value(v)
        return out
    if isinstance(val, list):
        return [_redact_json_value(x) for x in val]
    if isinstance(val, str):
        s = redact_url_credentials(val)
        s = _SENSITIVE_QUERY_RE.sub(r"\1<REDACTED>", s)
        s = _IPV4_RE.sub("<REDACTED-IP>", s)
        return s
    return val


def export_case_copy(
    case_dir: Path,
    dest_parent: Path,
    *,
    redact: bool = True,
) -> Path:
    """Export a copy of case_dir into dest_parent (never modifies the original case).

    When redact=True:
    - Redacts HTTP headers, cookies, signed URL query params, and IPv4 addresses inside metadata/*.info.json.
    - Removes manifest.json.sig and writes REDACTED_COPY.txt so it cannot be mistaken for the signed original.
    - Regenerates report.html with a prominent REDACTED COPY banner.
    """
    src = case_dir.resolve(strict=True)
    src_files = assert_no_symlinks_or_escape(src)
    suffix = "-redacted" if redact else "-copy"
    dest_root = Path(dest_parent).expanduser().resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    dest = dest_root / f"{src.name}{suffix}"
    if dest.exists():
        dest = dest_root / f"{src.name}{suffix}-{secrets.token_hex(2)}"
    dest.mkdir(parents=True, exist_ok=False)

    for fp in src_files:
        rel = fp.relative_to(src)
        if redact and rel.as_posix() == "manifest.json.sig":
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if redact and rel.as_posix().endswith(".info.json"):
            try:
                obj = json.loads(fp.read_text(encoding="utf-8"))
                cleaned = _redact_json_value(obj)
                target.write_text(json.dumps(cleaned, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            except Exception:
                # Fallback to line-level redaction if JSON is malformed
                txt = fp.read_text(encoding="utf-8", errors="ignore")
                txt = _SENSITIVE_QUERY_RE.sub(r"\1<REDACTED>", txt)
                txt = _IPV4_RE.sub("<REDACTED-IP>", txt)
                target.write_text(txt, encoding="utf-8")
        elif redact and rel.as_posix() == "capture.json":
            obj = json.loads(fp.read_text(encoding="utf-8"))
            obj["exported_as"] = "redacted_copy_not_signed_original"
            obj["sealed"] = False
            obj["url"] = _redact_json_value(obj.get("url", ""))
            obj["ytdlp_args"] = _redact_json_value(obj.get("ytdlp_args", []))
            target.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        else:
            shutil.copy2(fp, target)
        # Ensure copy is writable so user/receiver can inspect it
        os.chmod(target, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)

    if redact:
        (dest / "REDACTED_COPY.txt").write_text(
            "REDACTED COPY — NOT THE SIGNED ORIGINAL\n"
            "HTTP headers, cookies, signed URL parameters, and IPv4 addresses in metadata JSON\n"
            "have been redacted for safer sharing. The original sealed manifest and signature\n"
            "remain in the original Dropframe case folder.\n\n"
            f"Limits: {EVIDENCE_LIMITS_TEXT}\n",
            encoding="utf-8",
        )
        generate_report(dest, redacted_banner=True)

    return dest
