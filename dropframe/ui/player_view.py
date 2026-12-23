"""Embedded LibVLC Player view for Dropframe (native GTK4 / Wayland)."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from ..config import AUDIO_EXTS, Settings
from ..media_tools import get_local_media_thumbnail, probe_media_file
from ..vlc_backend import VLC_AVAILABLE, VLC_ERROR, VlcBackend, format_ms
from .styles import load_picture_from_file, make_thumbnail_widget

_SPEEDS = [0.5, 0.75, 1.0, 1.25, 1.5, 2.0]
_ASPECT_MODES: list[tuple[str, float | None, str]] = [
    ("Auto (Fit)", None, "contain"),
    ("Fill (Crop)", None, "cover"),
    ("16:9", 16.0 / 9.0, "fill"),
    ("4:3", 4.0 / 3.0, "fill"),
    ("21:9", 21.0 / 9.0, "fill"),
    ("9:16", 9.0 / 16.0, "fill"),
    ("1:1", 1.0, "fill"),
    ("Stretch", None, "stretch"),
]


def _format_ratio_label(dar: float) -> str:
    if dar <= 0:
        return ""
    known = [
        (16 / 9, "16:9"),
        (9 / 16, "9:16"),
        (4 / 3, "4:3"),
        (3 / 4, "3:4"),
        (21 / 9, "21:9"),
        (1.0, "1:1"),
        (2.39, "2.39:1"),
        (16 / 10, "16:10"),
    ]
    best = min(known, key=lambda kv: abs(dar - kv[0]))
    if abs(dar - best[0]) < 0.08:
        return best[1]
    return f"{dar:.2f}:1"


class PlayerPage(Gtk.Box):
    def __init__(
        self,
        settings: Settings,
        on_toast: Callable[[str], None],
        on_toggle_fullscreen: Callable[[bool], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.settings = settings
        self.on_toast = on_toast
        self._on_toggle_fullscreen = on_toggle_fullscreen

        self._backend: VlcBackend | None = None
        self._current_target = ""
        self._current_title = ""
        self._is_audio_only = False
        self._is_fullscreen = False
        self._user_seeking = False
        self._last_vol_before_mute = 80
        self._poll_source_id: int | None = None
        self._native_dar: float = 16.0 / 9.0
        self._has_probed_dar = False

        # Top now-playing bar
        self._top_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._top_bar.add_css_class("df-player-topbar")

        self._now_title = Gtk.Label(label="No file loaded", xalign=0, hexpand=True)
        self._now_title.set_ellipsize(Pango.EllipsizeMode.END)
        self._now_title.add_css_class("heading")
        self._top_bar.append(self._now_title)

        self._codec_pill = Gtk.Label(label="VLC")
        self._codec_pill.add_css_class("df-pill-accent")
        self._codec_pill.set_visible(False)
        self._top_bar.append(self._codec_pill)

        open_file_btn = Gtk.Button(label="Open File…")
        open_file_btn.add_css_class("flat")
        open_file_btn.connect("clicked", lambda _: self._open_file_dialog())
        self._top_bar.append(open_file_btn)

        open_url_btn = Gtk.Button(label="Open URL…")
        open_url_btn.add_css_class("flat")
        open_url_btn.connect("clicked", lambda _: self._open_url_dialog())
        self._top_bar.append(open_url_btn)

        self._ext_vlc_btn = Gtk.Button(icon_name="vlc", tooltip_text="Open in External VLC")
        self._ext_vlc_btn.add_css_class("flat")
        self._ext_vlc_btn.set_child(Gtk.Image.new_from_icon_name("external-link-symbolic"))
        self._ext_vlc_btn.set_sensitive(False)
        self._ext_vlc_btn.connect("clicked", lambda _: self._open_external_vlc())
        self._top_bar.append(self._ext_vlc_btn)

        self.append(self._top_bar)

        # Video stage stack
        self._stage = Gtk.Stack()
        self._stage.set_vexpand(True)
        self._stage.set_hexpand(True)
        self._stage.add_css_class("df-player-stage")
        self._stage.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        # 1) Empty drop target page
        empty_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        empty_box.set_valign(Gtk.Align.CENTER)
        empty_box.set_halign(Gtk.Align.CENTER)
        empty_icon = Gtk.Image.new_from_icon_name("multimedia-player-symbolic")
        empty_icon.set_pixel_size(64)
        empty_icon.set_opacity(0.6)
        empty_title = Gtk.Label(label="Built-in VLC Player")
        empty_title.add_css_class("title-2")
        empty_desc = Gtk.Label(
            label=(
                "Play any local video, audio file, or direct stream inside Dropframe.\n"
                "Drop a file here, pick one from Library, or click Open File."
                if VLC_AVAILABLE
                else f"LibVLC is unavailable: {VLC_ERROR}"
            ),
            justify=Gtk.Justification.CENTER,
            wrap=True,
        )
        empty_desc.add_css_class("df-meta")
        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, halign=Gtk.Align.CENTER)
        pick_cta = Gtk.Button(label="Open Media File")
        pick_cta.add_css_class("df-cta")
        pick_cta.set_sensitive(VLC_AVAILABLE)
        pick_cta.connect("clicked", lambda _: self._open_file_dialog())
        url_cta = Gtk.Button(label="Stream URL")
        url_cta.set_sensitive(VLC_AVAILABLE)
        url_cta.connect("clicked", lambda _: self._open_url_dialog())
        btn_row.append(pick_cta)
        btn_row.append(url_cta)
        empty_box.append(empty_icon)
        empty_box.append(empty_title)
        empty_box.append(empty_desc)
        empty_box.append(btn_row)
        self._stage.add_named(empty_box, "empty")

        # 2) Video canvas (native Gdk.MemoryTexture inside ratio-locked AspectFrame)
        self._video_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._video_box.set_hexpand(True)
        self._video_box.set_vexpand(True)
        self._video_box.set_overflow(Gtk.Overflow.HIDDEN)

        self._aspect_frame = Gtk.AspectFrame(xalign=0.5, yalign=0.5, ratio=16.0 / 9.0, obey_child=False)
        self._aspect_frame.set_hexpand(True)
        self._aspect_frame.set_vexpand(True)

        self._video_pic = Gtk.Picture()
        self._video_pic.set_content_fit(Gtk.ContentFit.CONTAIN)
        self._video_pic.set_can_shrink(True)
        self._video_pic.set_hexpand(True)
        self._video_pic.set_vexpand(True)
        self._aspect_frame.set_child(self._video_pic)
        self._video_box.append(self._aspect_frame)

        # Double-click for fullscreen, single-click play/pause
        click = Gtk.GestureClick.new()
        click.connect("pressed", self._on_stage_click)
        self._video_box.add_controller(click)
        self._stage.add_named(self._video_box, "video")

        # 3) Audio-only studio card
        audio_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        audio_box.set_valign(Gtk.Align.CENTER)
        audio_box.set_halign(Gtk.Align.CENTER)
        art_ov, self._art_pic, self._art_fallback = make_thumbnail_widget(220, 220, "df-thumb-frame")
        self._art_fallback.set_from_icon_name("audio-x-generic-symbolic")
        self._art_fallback.set_pixel_size(72)
        audio_box.append(art_ov)
        self._audio_title_lbl = Gtk.Label(label="", wrap=True, justify=Gtk.Justification.CENTER)
        self._audio_title_lbl.add_css_class("title-3")
        self._audio_title_lbl.set_max_width_chars(44)
        self._audio_meta_lbl = Gtk.Label(label="Playing via LibVLC")
        self._audio_meta_lbl.add_css_class("df-meta")
        audio_box.append(self._audio_title_lbl)
        audio_box.append(self._audio_meta_lbl)
        self._stage.add_named(audio_box, "audio")

        self._stage.set_visible_child_name("empty")
        self.append(self._stage)

        # Drag-and-drop local files onto the player
        drop_target = Gtk.DropTarget.new(Gio.File, Gdk.DragAction.COPY)
        drop_target.connect("drop", self._on_file_drop)
        self._stage.add_controller(drop_target)

        # Controls Deck
        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        controls.add_css_class("df-player-controls")

        # Seek row
        seek_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._elapsed_lbl = Gtk.Label(label="0:00")
        self._elapsed_lbl.add_css_class("df-mono")
        self._elapsed_lbl.add_css_class("df-meta")
        self._elapsed_lbl.set_width_chars(6)

        self._seek_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1000, 1)
        self._seek_scale.set_draw_value(False)
        self._seek_scale.set_hexpand(True)
        self._seek_scale.add_css_class("df-seek")
        drag_ctrl = Gtk.GestureClick.new()
        drag_ctrl.connect("pressed", lambda *_: self._set_seeking(True))
        drag_ctrl.connect("released", self._on_seek_released)
        self._seek_scale.add_controller(drag_ctrl)
        self._seek_scale.connect("change-value", self._on_seek_change)

        self._total_lbl = Gtk.Label(label="0:00")
        self._total_lbl.add_css_class("df-mono")
        self._total_lbl.add_css_class("df-meta")
        self._total_lbl.set_width_chars(6)

        seek_row.append(self._elapsed_lbl)
        seek_row.append(self._seek_scale)
        seek_row.append(self._total_lbl)
        controls.append(seek_row)

        # Transport buttons row
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        # Left: playback
        left = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._back_btn = Gtk.Button(icon_name="media-seek-backward-symbolic", tooltip_text="Back 10s (←)")
        self._back_btn.add_css_class("flat")
        self._back_btn.add_css_class("circular")
        self._back_btn.connect("clicked", lambda _: self._skip(-10_000))

        self._play_btn = Gtk.Button(icon_name="media-playback-start-symbolic", tooltip_text="Play / Pause (Space)")
        self._play_btn.add_css_class("df-cta")
        self._play_btn.add_css_class("circular")
        self._play_btn.set_size_request(42, 42)
        self._play_btn.connect("clicked", lambda _: self.toggle_play_pause())

        self._fwd_btn = Gtk.Button(icon_name="media-seek-forward-symbolic", tooltip_text="Forward 10s (→)")
        self._fwd_btn.add_css_class("flat")
        self._fwd_btn.add_css_class("circular")
        self._fwd_btn.connect("clicked", lambda _: self._skip(10_000))

        self._stop_btn = Gtk.Button(icon_name="media-playback-stop-symbolic", tooltip_text="Stop")
        self._stop_btn.add_css_class("flat")
        self._stop_btn.add_css_class("circular")
        self._stop_btn.connect("clicked", lambda _: self.stop())

        for b in (self._back_btn, self._play_btn, self._fwd_btn, self._stop_btn):
            left.append(b)
        bar.append(left)

        # Middle spacer
        spacer = Gtk.Box(hexpand=True)
        bar.append(spacer)

        # Right: ratio, speed, tracks, volume, fullscreen
        self._aspect_dd = Gtk.DropDown.new_from_strings([lbl for lbl, _, _ in _ASPECT_MODES])
        self._aspect_dd.set_selected(0)
        self._aspect_dd.set_tooltip_text("Aspect ratio & fit")
        self._aspect_dd.connect("notify::selected", self._on_aspect_changed)
        bar.append(self._aspect_dd)

        self._speed_dd = Gtk.DropDown.new_from_strings([f"{s:g}×" for s in _SPEEDS])
        self._speed_dd.set_selected(_SPEEDS.index(1.0))
        self._speed_dd.set_tooltip_text("Playback speed")
        self._speed_dd.connect("notify::selected", self._on_speed_changed)
        bar.append(self._speed_dd)

        self._tracks_btn = Gtk.MenuButton(icon_name="media-view-subtitles-symbolic", tooltip_text="Audio & Subtitles")
        self._tracks_btn.add_css_class("flat")
        self._tracks_btn.add_css_class("circular")
        self._tracks_popover = Gtk.Popover()
        self._tracks_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._tracks_box.set_margin_start(10)
        self._tracks_box.set_margin_end(10)
        self._tracks_box.set_margin_top(10)
        self._tracks_box.set_margin_bottom(10)
        self._tracks_popover.set_child(self._tracks_box)
        self._tracks_btn.set_popover(self._tracks_popover)
        self._tracks_popover.connect("show", lambda _: self._populate_tracks_menu())
        bar.append(self._tracks_btn)

        self._mute_btn = Gtk.Button(icon_name="audio-volume-high-symbolic", tooltip_text="Mute (M)")
        self._mute_btn.add_css_class("flat")
        self._mute_btn.add_css_class("circular")
        self._mute_btn.connect("clicked", lambda _: self.toggle_mute())
        bar.append(self._mute_btn)

        self._vol_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self._vol_scale.set_draw_value(False)
        self._vol_scale.set_size_request(96, -1)
        self._vol_scale.set_value(85)
        self._vol_scale.connect("value-changed", self._on_volume_changed)
        bar.append(self._vol_scale)

        self._fs_btn = Gtk.Button(icon_name="view-fullscreen-symbolic", tooltip_text="Fullscreen (F)")
        self._fs_btn.add_css_class("flat")
        self._fs_btn.add_css_class("circular")
        self._fs_btn.connect("clicked", lambda _: self.toggle_fullscreen())
        bar.append(self._fs_btn)

        controls.append(bar)
        self.append(controls)

    # ── Lazy Backend Initialization ────────────────────────────────────────

    def _ensure_backend(self) -> VlcBackend | None:
        if self._backend is not None:
            return self._backend
        if not VLC_AVAILABLE:
            self.on_toast("LibVLC is not installed.")
            return None
        try:
            self._backend = VlcBackend(
                on_frame=self._on_vlc_frame,
                on_end=self._on_vlc_end,
                on_error=self._on_vlc_error,
            )
            self._backend.set_volume(int(self._vol_scale.get_value()))
            return self._backend
        except Exception as exc:
            self.on_toast(f"VLC init failed: {exc}")
            return None

    # ── Frame rendering (thread-safe → GTK main thread) ────────────────────

    def _on_vlc_frame(self, _frame_bytes: bytes, _w: int, _h: int, _pitch: int) -> None:
        GLib.idle_add(self._present_latest_frame, priority=GLib.PRIORITY_HIGH_IDLE)

    def _present_latest_frame(self) -> bool:
        if self._backend is None:
            return False
        frame = self._backend.consume_pending_frame()
        if frame is None:
            return False
        data, w, h, pitch = frame
        try:
            gbytes = GLib.Bytes.new(data)
            texture = Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.B8G8R8X8, gbytes, pitch)
            self._video_pic.set_paintable(texture)
            if not self._has_probed_dar and w > 0 and h > 0:
                new_dar = w / float(h)
                if abs(new_dar - self._native_dar) > 0.01:
                    self._native_dar = new_dar
                    self._apply_aspect_mode()
            if self._stage.get_visible_child_name() != "video" and not self._is_audio_only:
                self._stage.set_visible_child_name("video")
        except Exception:
            pass
        return False

    def _on_vlc_end(self) -> None:
        GLib.idle_add(lambda: (self._play_btn.set_icon_name("media-playback-start-symbolic"), False)[1])

    def _on_vlc_error(self, msg: str) -> None:
        GLib.idle_add(lambda: (self.on_toast(msg), False)[1])

    # ── Public Playback API ────────────────────────────────────────────────

    def play_target(self, target: str, title: str | None = None) -> None:
        backend = self._ensure_backend()
        if backend is None:
            return
        self._current_target = target
        p = Path(target)
        is_local = not target.startswith(("http://", "https://", "rtsp://", "rtmp://", "file://"))
        self._current_title = title or (p.name if is_local else target)
        self._is_audio_only = is_local and p.suffix.lower() in AUDIO_EXTS

        self._now_title.set_label(self._current_title)
        self._ext_vlc_btn.set_sensitive(True)
        self._codec_pill.set_label("VLC")
        self._codec_pill.set_visible(True)
        self._video_pic.set_paintable(None)
        self._has_probed_dar = False
        self._native_dar = 16.0 / 9.0
        self._apply_aspect_mode()

        if self._is_audio_only:
            self._audio_title_lbl.set_label(p.stem)
            self._audio_meta_lbl.set_label("Playing via LibVLC")
            self._art_pic.set_visible(False)
            self._art_fallback.set_visible(True)
            self._stage.set_visible_child_name("audio")
            if is_local and p.is_file():
                threading.Thread(target=self._load_audio_art, args=(p,), daemon=True).start()
        else:
            self._stage.set_visible_child_name("video")

        try:
            backend.open_and_play(target)
            backend.set_rate(_SPEEDS[self._speed_dd.get_selected()])
            self._play_btn.set_icon_name("media-playback-pause-symbolic")
            self._start_polling()
            if is_local and p.is_file():
                threading.Thread(target=self._probe_badge, args=(p,), daemon=True).start()
        except Exception as exc:
            self.on_toast(f"Playback failed: {exc}")

    def _load_audio_art(self, p: Path) -> None:
        thumb = get_local_media_thumbnail(self.settings.resolved_ffmpeg(), p)
        if thumb:
            def apply():
                if self._current_target == str(p) and load_picture_from_file(self._art_pic, thumb, max_width=400):
                    self._art_pic.set_visible(True)
                    self._art_fallback.set_visible(False)
                return False
            GLib.idle_add(apply)

    def _probe_badge(self, p: Path) -> None:
        info = probe_media_file(self.settings.resolved_ffprobe(), p)
        bits = []
        w = int(info.get("width") or 0)
        h = int(info.get("height") or 0)
        dar = float(info.get("dar") or 0.0)
        if w > 0 and h > 0:
            bits.append(f"{w}×{h}")
        if dar > 0:
            ratio_lbl = _format_ratio_label(dar)
            if ratio_lbl:
                bits.append(ratio_lbl)
        if info.get("vcodec"):
            bits.append(info["vcodec"].upper())
        elif info.get("acodec"):
            bits.append(info["acodec"].upper())

        def apply():
            if self._current_target != str(p):
                return False
            if dar > 0:
                self._native_dar = dar
                self._has_probed_dar = True
                self._apply_aspect_mode()
            if bits:
                label = " · ".join(bits)
                self._codec_pill.set_label(label)
                if self._is_audio_only:
                    self._audio_meta_lbl.set_label(f"{label} · LibVLC")
            return False

        GLib.idle_add(apply)

    def _on_aspect_changed(self, _dd: Gtk.DropDown, _param) -> None:
        self._apply_aspect_mode()

    def _apply_aspect_mode(self) -> None:
        idx = self._aspect_dd.get_selected()
        if idx >= len(_ASPECT_MODES):
            return
        _lbl, fixed_ratio, fit_mode = _ASPECT_MODES[idx]
        if fit_mode == "cover":
            # Fill entire stage cleanly while keeping aspect ratio (crop edges)
            self._aspect_frame.set_hexpand(True)
            self._aspect_frame.set_vexpand(True)
            self._aspect_frame.set_ratio(max(0.1, self._native_dar))
            self._aspect_frame.set_obey_child(False)
            self._video_pic.set_content_fit(Gtk.ContentFit.COVER)
            # Detach aspect ratio lock visually by matching stage width/height via FILL
            w = self._video_box.get_width()
            h = self._video_box.get_height()
            if w > 0 and h > 0:
                self._aspect_frame.set_ratio(w / float(h))
        elif fit_mode == "stretch":
            w = self._video_box.get_width()
            h = self._video_box.get_height()
            if w > 0 and h > 0:
                self._aspect_frame.set_ratio(w / float(h))
            self._video_pic.set_content_fit(Gtk.ContentFit.FILL)
        elif fit_mode == "fill" and fixed_ratio is not None:
            self._aspect_frame.set_ratio(fixed_ratio)
            self._video_pic.set_content_fit(Gtk.ContentFit.FILL)
        else:
            # Auto (Fit): exact true display aspect ratio, clean letterbox/pillarbox
            self._aspect_frame.set_ratio(max(0.1, min(10.0, self._native_dar)))
            self._video_pic.set_content_fit(Gtk.ContentFit.CONTAIN)

    def _start_polling(self) -> None:
        if self._poll_source_id is not None:
            GLib.source_remove(self._poll_source_id)
        self._poll_source_id = GLib.timeout_add(250, self._poll_tick)

    def _poll_tick(self) -> bool:
        if self._backend is None or not self._current_target:
            self._poll_source_id = None
            return False
        st = self._backend.get_state_name()
        if st == "playing":
            self._play_btn.set_icon_name("media-playback-pause-symbolic")
        elif st in ("paused", "ended", "stopped"):
            self._play_btn.set_icon_name("media-playback-start-symbolic")

        length = self._backend.get_length_ms()
        cur = self._backend.get_time_ms()
        self._elapsed_lbl.set_label(format_ms(cur))
        self._total_lbl.set_label(format_ms(length))
        if not self._user_seeking and length > 0:
            self._seek_scale.set_value((cur / length) * 1000.0)
        return True

    # ── Controls ───────────────────────────────────────────────────────────

    def toggle_play_pause(self) -> None:
        if self._backend and self._current_target:
            self._backend.toggle_play_pause()

    def pause(self) -> None:
        if self._backend:
            self._backend.pause()

    def stop(self) -> None:
        if self._poll_source_id is not None:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = None
        if self._backend:
            self._backend.stop()
        self._play_btn.set_icon_name("media-playback-start-symbolic")
        self._seek_scale.set_value(0)
        self._elapsed_lbl.set_label("0:00")
        self._total_lbl.set_label("0:00")
        self._video_pic.set_paintable(None)
        if self._current_target:
            self._stage.set_visible_child_name("empty")
            self._current_target = ""
            self._now_title.set_label("No file loaded")
            self._codec_pill.set_visible(False)
            self._ext_vlc_btn.set_sensitive(False)

    def _skip(self, delta_ms: int) -> None:
        if self._backend and self._current_target:
            self._backend.skip_ms(delta_ms)

    def _set_seeking(self, val: bool) -> None:
        self._user_seeking = val

    def _on_seek_change(self, _scale: Gtk.Range, _scroll, value: float) -> bool:
        if self._backend and self._current_target:
            length = self._backend.get_length_ms()
            if length > 0:
                target_ms = int(max(0.0, min(1000.0, value)) / 1000.0 * length)
                self._backend.seek_ms(target_ms)
                self._elapsed_lbl.set_label(format_ms(target_ms))
        return False

    def _on_seek_released(self, *_args) -> None:
        self._user_seeking = False

    def _on_speed_changed(self, dd: Gtk.DropDown, _param) -> None:
        if self._backend:
            self._backend.set_rate(_SPEEDS[dd.get_selected()])

    def _on_volume_changed(self, scale: Gtk.Scale) -> None:
        vol = int(scale.get_value())
        if self._backend:
            self._backend.set_volume(vol)
            if vol > 0 and self._backend.is_muted():
                self._backend.set_mute(False)
        self._update_vol_icon(vol == 0)

    def adjust_volume(self, delta: int) -> None:
        self._vol_scale.set_value(max(0, min(100, self._vol_scale.get_value() + delta)))

    def toggle_mute(self) -> None:
        if not self._backend:
            return
        if self._backend.is_muted() or self._vol_scale.get_value() == 0:
            self._backend.set_mute(False)
            self._vol_scale.set_value(max(10, self._last_vol_before_mute))
            self._update_vol_icon(False)
        else:
            self._last_vol_before_mute = int(self._vol_scale.get_value())
            self._backend.set_mute(True)
            self._update_vol_icon(True)

    def _update_vol_icon(self, muted: bool) -> None:
        if muted:
            self._mute_btn.set_icon_name("audio-volume-muted-symbolic")
        elif self._vol_scale.get_value() < 40:
            self._mute_btn.set_icon_name("audio-volume-low-symbolic")
        elif self._vol_scale.get_value() < 75:
            self._mute_btn.set_icon_name("audio-volume-medium-symbolic")
        else:
            self._mute_btn.set_icon_name("audio-volume-high-symbolic")

    def toggle_fullscreen(self) -> None:
        self._is_fullscreen = not self._is_fullscreen
        self._fs_btn.set_icon_name("view-restore-symbolic" if self._is_fullscreen else "view-fullscreen-symbolic")
        self._top_bar.set_visible(not self._is_fullscreen)
        if self._on_toggle_fullscreen:
            self._on_toggle_fullscreen(self._is_fullscreen)
        GLib.timeout_add(80, lambda: (self._apply_aspect_mode(), False)[1])

    def exit_fullscreen_if_active(self) -> bool:
        if self._is_fullscreen:
            self.toggle_fullscreen()
            return True
        return False

    def _on_stage_click(self, _gesture: Gtk.GestureClick, n_press: int, _x: float, _y: float) -> None:
        if n_press == 2:
            self.toggle_fullscreen()
        elif n_press == 1:
            self.toggle_play_pause()

    # ── Tracks & Subtitles menu ────────────────────────────────────────────

    def _populate_tracks_menu(self) -> None:
        while child := self._tracks_box.get_first_child():
            self._tracks_box.remove(child)
        if not self._backend:
            self._tracks_box.append(Gtk.Label(label="Nothing playing"))
            return

        a_lbl = Gtk.Label(label="AUDIO TRACK", xalign=0)
        a_lbl.add_css_class("df-section-label")
        self._tracks_box.append(a_lbl)
        atracks = self._backend.get_audio_tracks()
        if atracks:
            for tid, name in atracks:
                b = Gtk.Button(label=name)
                b.add_css_class("flat")
                b.connect("clicked", lambda _, t=tid: (self._backend.set_audio_track(t), self._tracks_popover.popdown()))
                self._tracks_box.append(b)
        else:
            self._tracks_box.append(Gtk.Label(label="Default", xalign=0, css_classes=["dim-label", "caption"]))

        s_lbl = Gtk.Label(label="SUBTITLES", xalign=0)
        s_lbl.add_css_class("df-section-label")
        s_lbl.set_margin_top(6)
        self._tracks_box.append(s_lbl)
        stracks = self._backend.get_subtitle_tracks()
        for sid, name in stracks:
            b = Gtk.Button(label=name)
            b.add_css_class("flat")
            b.connect("clicked", lambda _, s=sid: (self._backend.set_subtitle_track(s), self._tracks_popover.popdown()))
            self._tracks_box.append(b)

        add_sub = Gtk.Button(label="Load Subtitle File…")
        add_sub.connect("clicked", self._on_load_sub_dialog)
        self._tracks_box.append(add_sub)

    def _on_load_sub_dialog(self, _btn: Gtk.Button) -> None:
        self._tracks_popover.popdown()
        dlg = Gtk.FileDialog(title="Select Subtitle File")
        flt = Gtk.FileFilter()
        flt.set_name("Subtitles")
        for pat in ("*.srt", "*.ass", "*.ssa", "*.vtt", "*.sub"):
            flt.add_pattern(pat)
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dlg.set_filters(filters)

        def on_done(d: Gtk.FileDialog, res: Gio.AsyncResult):
            try:
                f = d.open_finish(res)
                if f and f.get_path() and self._backend:
                    ok = self._backend.add_subtitle_file(f.get_path())
                    self.on_toast("Subtitle loaded" if ok else "Failed to load subtitle")
            except Exception:
                pass

        dlg.open(self.get_root(), None, on_done)

    # ── Open File / URL / Drop / External VLC ──────────────────────────────

    def _on_file_drop(self, _target, value, _x: float, _y: float) -> bool:
        if isinstance(value, Gio.File) and value.get_path():
            self.play_target(value.get_path())
            return True
        return False

    def _open_file_dialog(self) -> None:
        dlg = Gtk.FileDialog(title="Open Media File")
        cur = Path(self.settings.download_dir).expanduser()
        if cur.is_dir():
            dlg.set_initial_folder(Gio.File.new_for_path(str(cur)))

        def on_done(d: Gtk.FileDialog, res: Gio.AsyncResult):
            try:
                f = d.open_finish(res)
                if f and f.get_path():
                    self.play_target(f.get_path())
            except Exception:
                pass

        dlg.open(self.get_root(), None, on_done)

    def _open_url_dialog(self) -> None:
        dlg = Adw.AlertDialog(heading="Open Stream URL", body="Enter any direct video, audio, or network stream URL playable by VLC.")
        entry = Gtk.Entry(placeholder_text="https://… or rtsp://…")
        entry.set_margin_top(6)
        dlg.set_extra_child(entry)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("play", "Play")
        dlg.set_response_appearance("play", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("play")

        def on_resp(d: Adw.AlertDialog, res: Gio.AsyncResult):
            try:
                choice = d.choose_finish(res)
            except Exception:
                return
            if choice == "play":
                url = entry.get_text().strip()
                if url:
                    self.play_target(url)

        dlg.choose(self.get_root(), None, on_resp)

    def _open_external_vlc(self) -> None:
        if not self._current_target:
            return
        self.pause()
        try:
            subprocess.Popen(["vlc", self._current_target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as exc:
            self.on_toast(f"Could not launch external VLC: {exc}")

    # ── Keyboard handling & Cleanup ────────────────────────────────────────

    def handle_key(self, keyval: int) -> bool:
        if keyval == Gdk.KEY_space:
            self.toggle_play_pause()
            return True
        if keyval == Gdk.KEY_Left:
            self._skip(-10_000)
            return True
        if keyval == Gdk.KEY_Right:
            self._skip(10_000)
            return True
        if keyval == Gdk.KEY_Up:
            self.adjust_volume(5)
            return True
        if keyval == Gdk.KEY_Down:
            self.adjust_volume(-5)
            return True
        if keyval in (Gdk.KEY_m, Gdk.KEY_M):
            self.toggle_mute()
            return True
        if keyval in (Gdk.KEY_f, Gdk.KEY_F):
            self.toggle_fullscreen()
            return True
        if keyval == Gdk.KEY_Escape:
            return self.exit_fullscreen_if_active()
        return False

    def shutdown(self) -> None:
        if self._poll_source_id is not None:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = None
        if self._backend is not None:
            self._backend.close()
            self._backend = None
