"""Thread-safe LibVLC playback engine rendering RV32 frames for GTK4 / Wayland."""

from __future__ import annotations

import ctypes
import threading
from pathlib import Path
from typing import Callable

try:
    import vlc

    VLC_AVAILABLE = True
    VLC_ERROR = ""
except Exception as exc:  # pragma: no cover
    vlc = None  # type: ignore[assignment]
    VLC_AVAILABLE = False
    VLC_ERROR = str(exc)


def format_ms(ms: int | float | None) -> str:
    if ms is None or ms < 0:
        return "0:00"
    total = int(ms // 1000)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


class VlcBackend:
    """Wraps a LibVLC MediaPlayer and delivers BGRA/BGRX frames via memory callbacks.

    Works natively on both Wayland and X11 because no XID window handle is required.
    """

    def __init__(
        self,
        on_frame: Callable[[bytes, int, int, int], None],
        on_end: Callable[[], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        if not VLC_AVAILABLE:
            raise RuntimeError(f"LibVLC is not available: {VLC_ERROR}")

        self._on_frame = on_frame
        self._on_end = on_end
        self._on_error = on_error

        self._lock = threading.Lock()
        self._frame_dirty = False
        self._pending_frame: tuple[bytes, int, int, int] | None = None

        self._width = 0
        self._height = 0
        self._pitch = 0
        self._vis_width = 0
        self._vis_height = 0
        self._buf: ctypes.Array | None = None
        self._buf_addr: int = 0
        self._has_video_track = False
        self._current_target: str = ""

        # Initialize LibVLC with no X11 windowing, clean quiet output
        self._instance = vlc.Instance(
            "--no-video-title-show",
            "--quiet",
            "--no-xlib",
            "--no-stats",
            "--no-snapshot-preview",
            "--avcodec-hw=none",  # software decode guarantees clean RV32 callbacks on all GPUs
        )
        if self._instance is None:
            raise RuntimeError("Failed to create LibVLC instance.")

        self._player = self._instance.media_player_new()
        if self._player is None:
            raise RuntimeError("Failed to create LibVLC media player.")

        self._media = None

        # Keep strong references to all ctypes callbacks so Python GC never frees them!
        # Note: python3-vlc's VideoFormatCb mistakenly types `chroma` as c_char_p (immutable
        # bytes copy), so memmove(chroma_ptr, b"RV32", 4) never writes back to LibVLC and
        # causes I420 planar grayscale squeezed into the left 1/4 of the frame. Bind the
        # raw C signature with c_void_p so LibVLC genuinely receives RV32 (BGRX).
        self._VideoFormatCbRaw = ctypes.CFUNCTYPE(
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
        )
        self._VideoCleanupCbRaw = ctypes.CFUNCTYPE(None, ctypes.c_void_p)

        self._cb_format = self._VideoFormatCbRaw(self._video_format_cb)
        self._cb_cleanup = self._VideoCleanupCbRaw(self._video_cleanup_cb)
        self._cb_lock = vlc.CallbackDecorators.VideoLockCb(self._video_lock_cb)
        self._cb_unlock = vlc.CallbackDecorators.VideoUnlockCb(self._video_unlock_cb)
        self._cb_display = vlc.CallbackDecorators.VideoDisplayCb(self._video_display_cb)

        set_fmt_cb = vlc.dll.libvlc_video_set_format_callbacks
        set_fmt_cb.argtypes = [vlc.MediaPlayer, self._VideoFormatCbRaw, self._VideoCleanupCbRaw]
        set_fmt_cb.restype = None
        set_fmt_cb(self._player, self._cb_format, self._cb_cleanup)
        self._player.video_set_callbacks(self._cb_lock, self._cb_unlock, self._cb_display, None)

        ev = self._player.event_manager()
        ev.event_attach(vlc.EventType.MediaPlayerEndReached, self._ev_end)
        ev.event_attach(vlc.EventType.MediaPlayerEncounteredError, self._ev_error)

    # ── LibVLC video callbacks (called from VLC decode threads) ───────────

    def _video_format_cb(self, _opaque, chroma_ptr, width_ptr, height_ptr, pitches_ptr, lines_ptr) -> int:
        # Request 32-bit BGRX ('RV32') matching Gdk.MemoryFormat.B8G8R8X8
        chroma = b"RV32"
        ctypes.memmove(chroma_ptr, chroma, 4)

        w = max(1, int(width_ptr.contents.value))
        h = max(1, int(height_ptr.contents.value))

        # Fit within a 1920x1920 bounding box while strictly preserving aspect ratio
        # (fixes portrait 4K / ultrawide / absurd hostile height allocations too)
        max_dim = 1920
        if w > max_dim or h > max_dim:
            scale = min(max_dim / float(w), max_dim / float(h))
            w = max(2, int(round(w * scale)))
            h = max(2, int(round(h * scale)))

        # Keep even dimensions and cap total single-frame buffer to 16 MB
        w = max(2, (w // 2) * 2)
        h = max(2, (h // 2) * 2)
        pitch = w * 4
        if pitch * h > 16 * 1024 * 1024:
            scale = ((16 * 1024 * 1024) / float(pitch * h)) ** 0.5
            w = max(2, (int(w * scale) // 2) * 2)
            h = max(2, (int(h * scale) // 2) * 2)
            pitch = w * 4

        with self._lock:
            self._width = w
            self._height = h
            self._pitch = pitch
            self._vis_width = 0
            self._vis_height = 0
            self._buf = ctypes.create_string_buffer(pitch * h)
            self._buf_addr = ctypes.addressof(self._buf)
            self._has_video_track = True

        width_ptr.contents.value = w
        height_ptr.contents.value = h
        pitches_ptr.contents.value = pitch
        lines_ptr.contents.value = h
        return 1

    def _resolve_visible_size(self, buf_w: int, buf_h: int) -> tuple[int, int]:
        """Determine true visible (cropped) dimensions, stripping LibVLC macroblock padding."""
        try:
            vw, vh = self._player.video_get_size(0)
        except Exception:
            return (buf_w, buf_h)
        if not vw or not vh:
            return (buf_w, buf_h)
        # Map visible size proportionally if callback scaled the buffer down
        if vw <= buf_w and vh <= buf_h:
            # Typical case: buffer only has small decoder alignment padding (e.g. 1920x1090 -> 1920x1080)
            if (buf_w - vw) <= 64 and (buf_h - vh) <= 64:
                return (vw, vh)
        scale = min(buf_w / float(vw), buf_h / float(vh))
        cw = max(2, min(buf_w, int(round(vw * scale))))
        ch = max(2, min(buf_h, int(round(vh * scale))))
        return (cw, ch)

    def _crop_frame_if_padded(self, raw: bytes, buf_w: int, buf_h: int, pitch: int) -> tuple[bytes, int, int, int]:
        vis_w, vis_h = self._resolve_visible_size(buf_w, buf_h)
        with self._lock:
            self._vis_width = vis_w
            self._vis_height = vis_h
        if vis_w == buf_w and vis_h == buf_h:
            return raw, buf_w, buf_h, pitch
        if vis_w == buf_w and vis_h < buf_h:
            # Fast path: trim padded bottom rows only (zero per-row copy)
            return raw[: vis_h * pitch], vis_w, vis_h, pitch
        row_bytes = vis_w * 4
        cropped = bytearray(row_bytes * vis_h)
        for y in range(vis_h):
            src_off = y * pitch
            dst_off = y * row_bytes
            cropped[dst_off : dst_off + row_bytes] = raw[src_off : src_off + row_bytes]
        return bytes(cropped), vis_w, vis_h, row_bytes

    def _video_cleanup_cb(self, _opaque) -> None:
        with self._lock:
            self._buf = None
            self._buf_addr = 0

    def _video_lock_cb(self, _opaque, planes_ptr):
        with self._lock:
            addr = self._buf_addr
        planes_ptr[0] = addr
        return None

    def _video_unlock_cb(self, _opaque, _picture, _planes_ptr) -> None:
        return None

    def _video_display_cb(self, _opaque, _picture) -> None:
        with self._lock:
            if not self._buf or self._width <= 0 or self._height <= 0:
                return
            frame_bytes = self._buf.raw
            w, h, pitch = self._width, self._height, self._pitch
            if self._frame_dirty:
                # Store latest uncropped buffer reference; cropped when consumed
                self._pending_frame = (frame_bytes, w, h, pitch)
                return
            self._frame_dirty = True
            self._pending_frame = (frame_bytes, w, h, pitch)
        self._on_frame(frame_bytes, w, h, pitch)

    def consume_pending_frame(self) -> tuple[bytes, int, int, int] | None:
        """Called on the GTK main thread to pull and crop the freshest decoded frame."""
        with self._lock:
            self._frame_dirty = False
            frame = self._pending_frame
            self._pending_frame = None
        if frame is None:
            return None
        raw, buf_w, buf_h, pitch = frame
        return self._crop_frame_if_padded(raw, buf_w, buf_h, pitch)

    # ── VLC Events ─────────────────────────────────────────────────────────

    def _ev_end(self, _event) -> None:
        if self._on_end:
            self._on_end()

    def _ev_error(self, _event) -> None:
        if self._on_error:
            self._on_error("VLC could not play this file or stream.")

    # ── Public controls ────────────────────────────────────────────────────

    def open_and_play(self, target: str) -> None:
        """Open a local file path or stream URL and begin playback."""
        self.stop()
        with self._lock:
            self._has_video_track = False
            self._width = 0
            self._height = 0
            self._current_target = target

        if target.startswith(("http://", "https://", "rtsp://", "rtmp://", "file://")):
            media = self._instance.media_new(target)
        else:
            media = self._instance.media_new_path(str(Path(target).expanduser()))

        if media is None:
            raise RuntimeError(f"Could not create media for: {target}")

        self._media = media
        self._player.set_media(media)
        rc = self._player.play()
        if rc != 0:
            raise RuntimeError("LibVLC failed to start playback.")

    def has_video_output(self) -> bool:
        with self._lock:
            return self._has_video_track

    def video_dimensions(self) -> tuple[int, int]:
        with self._lock:
            if self._vis_width > 0 and self._vis_height > 0:
                return (self._vis_width, self._vis_height)
            return (self._width, self._height)

    def toggle_play_pause(self) -> None:
        st = self._player.get_state()
        if st == vlc.State.Ended:
            self._player.stop()
            self._player.play()
        elif st == vlc.State.Playing:
            self._player.set_pause(1)
        elif st in (vlc.State.Paused, vlc.State.Stopped, vlc.State.NothingSpecial):
            self._player.play()

    def pause(self) -> None:
        if self._player.is_playing():
            self._player.set_pause(1)

    def stop(self) -> None:
        try:
            self._player.stop()
        except Exception:
            pass
        if self._media is not None:
            try:
                self._media.release()
            except Exception:
                pass
            self._media = None
        with self._lock:
            self._frame_dirty = False
            self._pending_frame = None

    def is_playing(self) -> bool:
        try:
            return bool(self._player.is_playing())
        except Exception:
            return False

    def get_state_name(self) -> str:
        try:
            st = self._player.get_state()
            return {
                vlc.State.Playing: "playing",
                vlc.State.Paused: "paused",
                vlc.State.Buffering: "buffering",
                vlc.State.Opening: "opening",
                vlc.State.Ended: "ended",
                vlc.State.Error: "error",
            }.get(st, "stopped")
        except Exception:
            return "stopped"

    def get_time_ms(self) -> int:
        try:
            return max(0, int(self._player.get_time()))
        except Exception:
            return 0

    def get_length_ms(self) -> int:
        try:
            return max(0, int(self._player.get_length()))
        except Exception:
            return 0

    def seek_ms(self, ms: int) -> None:
        length = self.get_length_ms()
        target = max(0, int(ms))
        if length > 0:
            target = min(length, target)
        try:
            self._player.set_time(target)
        except Exception:
            pass

    def skip_ms(self, delta_ms: int) -> None:
        self.seek_ms(self.get_time_ms() + delta_ms)

    def get_volume(self) -> int:
        try:
            return max(0, min(100, int(self._player.audio_get_volume())))
        except Exception:
            return 100

    def set_volume(self, vol: int) -> None:
        try:
            self._player.audio_set_volume(max(0, min(100, int(vol))))
        except Exception:
            pass

    def is_muted(self) -> bool:
        try:
            return bool(self._player.audio_get_mute())
        except Exception:
            return False

    def set_mute(self, muted: bool) -> None:
        try:
            self._player.audio_set_mute(1 if muted else 0)
        except Exception:
            pass

    def set_rate(self, rate: float) -> None:
        try:
            self._player.set_rate(max(0.25, min(4.0, float(rate))))
        except Exception:
            pass

    def get_audio_tracks(self) -> list[tuple[int, str]]:
        try:
            descs = self._player.audio_get_track_description() or []
            out = []
            for tid, name in descs:
                label = name.decode("utf-8", errors="ignore") if isinstance(name, bytes) else str(name)
                out.append((int(tid), label))
            return out
        except Exception:
            return []

    def set_audio_track(self, track_id: int) -> None:
        try:
            self._player.audio_set_track(int(track_id))
        except Exception:
            pass

    def get_subtitle_tracks(self) -> list[tuple[int, str]]:
        try:
            descs = self._player.video_get_spu_description() or []
            out = []
            for sid, name in descs:
                label = name.decode("utf-8", errors="ignore") if isinstance(name, bytes) else str(name)
                out.append((int(sid), label))
            return out
        except Exception:
            return []

    def set_subtitle_track(self, spu_id: int) -> None:
        try:
            self._player.video_set_spu(int(spu_id))
        except Exception:
            pass

    def add_subtitle_file(self, path: str) -> bool:
        try:
            p = Path(path).expanduser()
            if not p.is_file():
                return False
            return bool(self._player.add_slave(vlc.MediaSlaveType.subtitle, p.as_uri(), True))
        except Exception:
            return False

    def get_version(self) -> str:
        try:
            return vlc.libvlc_get_version().decode("utf-8", errors="ignore")
        except Exception:
            return "LibVLC"

    def close(self) -> None:
        self.stop()
        try:
            self._player.release()
        except Exception:
            pass
        try:
            self._instance.release()
        except Exception:
            pass
