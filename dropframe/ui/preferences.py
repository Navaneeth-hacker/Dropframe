"""Preferences dialog built with Adw.PreferencesDialog."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk

from ..config import (
    AUDIO_PRESETS,
    AUDIO_TAG_MODES,
    Settings,
    VIDEO_CODECS,
    VIDEO_CONTAINERS,
    save_settings,
)


class DropframePreferences(Adw.PreferencesDialog):
    def __init__(
        self,
        settings: Settings,
        on_changed: Callable[[], None],
        on_toast: Callable[[str], None],
    ) -> None:
        super().__init__()
        self.settings = settings
        self.on_changed = on_changed
        self.on_toast = on_toast
        self.set_title("Preferences")
        self.set_content_width(600)
        self.set_content_height(640)

        self._build_general_page()
        self._build_media_page()
        self._build_advanced_page()

    def _save(self) -> None:
        save_settings(self.settings)
        self.on_changed()

    def _build_general_page(self) -> None:
        page = Adw.PreferencesPage(title="General", icon_name="preferences-system-symbolic")

        # Storage group
        storage = Adw.PreferencesGroup(title="Downloads")
        self._folder_row = Adw.ActionRow(title="Download Folder")
        self._folder_row.set_subtitle(self.settings.download_dir)
        pick_btn = Gtk.Button(label="Choose…")
        pick_btn.set_valign(Gtk.Align.CENTER)
        pick_btn.connect("clicked", self._on_pick_folder)
        self._folder_row.add_suffix(pick_btn)
        storage.add(self._folder_row)

        conc_row = Adw.SpinRow.new_with_range(1, 5, 1)
        conc_row.set_title("Parallel Downloads")
        conc_row.set_subtitle("Maximum simultaneous active jobs")
        conc_row.set_value(float(self.settings.max_concurrent))
        conc_row.connect("notify::value", self._on_conc_changed)
        storage.add(conc_row)

        skip_row = Adw.SwitchRow(
            title="Skip existing playlist files",
            subtitle="Avoid re-downloading tracks already saved in the playlist folder",
        )
        skip_row.set_active(self.settings.skip_existing_playlist)
        skip_row.connect("notify::active", lambda r, _: self._set_attr("skip_existing_playlist", r.get_active()))
        storage.add(skip_row)
        page.add(storage)

        # Appearance & UX
        ux = Adw.PreferencesGroup(title="Appearance &amp; Behavior")
        theme_row = Adw.ComboRow(title="Color Theme")
        theme_model = Gtk.StringList.new(["Follow System", "Dark", "Light"])
        theme_row.set_model(theme_model)
        theme_keys = ["system", "dark", "light"]
        theme_row.set_selected(theme_keys.index(self.settings.theme) if self.settings.theme in theme_keys else 0)
        theme_row.connect("notify::selected", lambda r, _: self._on_theme_changed(theme_keys[r.get_selected()]))
        ux.add(theme_row)

        notif_row = Adw.SwitchRow(
            title="Desktop Notifications",
            subtitle="Notify when a download finishes or fails",
        )
        notif_row.set_active(self.settings.notifications)
        notif_row.connect("notify::active", lambda r, _: self._set_attr("notifications", r.get_active()))
        ux.add(notif_row)

        clip_row = Adw.SwitchRow(
            title="Clipboard Link Hint",
            subtitle="Offer to paste when a media URL is detected in your clipboard",
        )
        clip_row.set_active(self.settings.clipboard_hint)
        clip_row.connect("notify::active", lambda r, _: self._set_attr("clipboard_hint", r.get_active()))
        ux.add(clip_row)

        vlc_row = Adw.SwitchRow(
            title="Built-in VLC Player",
            subtitle="Play videos and audio inside Dropframe using LibVLC instead of an external app",
        )
        vlc_row.set_active(self.settings.use_builtin_player)
        vlc_row.connect("notify::active", lambda r, _: self._set_attr("use_builtin_player", r.get_active()))
        ux.add(vlc_row)
        page.add(ux)

        self.add(page)

    def _build_media_page(self) -> None:
        page = Adw.PreferencesPage(title="Media", icon_name="multimedia-player-symbolic")

        vid = Adw.PreferencesGroup(title="Video Defaults")
        fmt_row = Adw.ComboRow(title="Preferred Container")
        fmt_keys = [k for k, _ in VIDEO_CONTAINERS]
        fmt_row.set_model(Gtk.StringList.new([lbl for _, lbl in VIDEO_CONTAINERS]))
        fmt_row.set_selected(fmt_keys.index(self.settings.default_format) if self.settings.default_format in fmt_keys else 0)
        fmt_row.connect("notify::selected", lambda r, _: self._set_attr("default_format", fmt_keys[r.get_selected()]))
        vid.add(fmt_row)

        codec_row = Adw.ComboRow(title="Preferred Video Codec")
        codec_keys = [k for k, _ in VIDEO_CODECS]
        codec_row.set_model(Gtk.StringList.new([lbl for _, lbl in VIDEO_CODECS]))
        codec_row.set_selected(codec_keys.index(self.settings.default_codec) if self.settings.default_codec in codec_keys else 0)
        codec_row.connect("notify::selected", lambda r, _: self._set_attr("default_codec", codec_keys[r.get_selected()]))
        vid.add(codec_row)

        h264_row = Adw.SwitchRow(
            title="Ensure Universal H.264 MP4",
            subtitle="Re-encode non-H.264 MP4 files (e.g. VP9-in-MP4) so they play on all devices",
        )
        h264_row.set_active(self.settings.auto_convert_h264)
        h264_row.connect("notify::active", lambda r, _: self._set_attr("auto_convert_h264", r.get_active()))
        vid.add(h264_row)
        page.add(vid)

        aud = Adw.PreferencesGroup(title="Audio Defaults")
        afmt_row = Adw.ComboRow(title="Default Audio Format")
        afmt_keys = [a["id"] for a in AUDIO_PRESETS]
        afmt_row.set_model(Gtk.StringList.new([a["label"] for a in AUDIO_PRESETS]))
        afmt_row.set_selected(afmt_keys.index(self.settings.default_audio_format) if self.settings.default_audio_format in afmt_keys else 0)
        afmt_row.connect("notify::selected", lambda r, _: self._set_attr("default_audio_format", afmt_keys[r.get_selected()]))
        aud.add(afmt_row)

        tags_row = Adw.ComboRow(title="Metadata & Cover Art")
        tag_keys = [k for k, _ in AUDIO_TAG_MODES]
        tags_row.set_model(Gtk.StringList.new([lbl for _, lbl in AUDIO_TAG_MODES]))
        tags_row.set_selected(tag_keys.index(self.settings.default_audio_tags) if self.settings.default_audio_tags in tag_keys else 0)
        tags_row.connect("notify::selected", lambda r, _: self._set_attr("default_audio_tags", tag_keys[r.get_selected()]))
        aud.add(tags_row)
        page.add(aud)

        self.add(page)

    def _build_advanced_page(self) -> None:
        page = Adw.PreferencesPage(title="Engine", icon_name="system-run-symbolic")

        net = Adw.PreferencesGroup(title="Network &amp; Authentication")
        proxy_row = Adw.EntryRow(title="HTTP / SOCKS Proxy URL")
        proxy_row.set_text(self.settings.proxy_url)
        proxy_row.connect("changed", lambda r: self._set_attr("proxy_url", r.get_text().strip()))
        net.add(proxy_row)

        self._cookies_row = Adw.ActionRow(title="Cookies File (cookies.txt)")
        self._cookies_row.set_subtitle(self.settings.cookies_file or "Not set")
        c_box = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        c_pick = Gtk.Button(label="Browse…")
        c_pick.connect("clicked", self._on_pick_cookies)
        c_clear = Gtk.Button(icon_name="edit-clear-symbolic", tooltip_text="Clear cookies file")
        c_clear.add_css_class("flat")
        c_clear.connect("clicked", self._on_clear_cookies)
        c_box.append(c_pick)
        c_box.append(c_clear)
        self._cookies_row.add_suffix(c_box)
        net.add(self._cookies_row)

        extra_row = Adw.EntryRow(title="Extra yt-dlp Flags")
        extra_row.set_text(self.settings.extra_ytdlp_args)
        extra_row.connect("changed", lambda r: self._set_attr("extra_ytdlp_args", r.get_text().strip()))
        net.add(extra_row)
        page.add(net)

        tools = Adw.PreferencesGroup(title="Installed Tools")
        yt_row = Adw.ActionRow(title="yt-dlp", subtitle=self.settings.resolved_ytdlp())
        self._yt_ver_label = Gtk.Label(label="Checking…")
        self._yt_ver_label.add_css_class("df-mono")
        self._yt_ver_label.add_css_class("dim-label")
        self._yt_ver_label.set_valign(Gtk.Align.CENTER)
        update_btn = Gtk.Button(label="Update")
        update_btn.set_valign(Gtk.Align.CENTER)
        update_btn.connect("clicked", self._on_update_ytdlp)
        yt_row.add_suffix(self._yt_ver_label)
        yt_row.add_suffix(update_btn)
        tools.add(yt_row)

        ff_row = Adw.ActionRow(title="FFmpeg", subtitle=self.settings.resolved_ffmpeg())
        self._ff_ver_label = Gtk.Label(label="Checking…")
        self._ff_ver_label.add_css_class("df-mono")
        self._ff_ver_label.add_css_class("dim-label")
        self._ff_ver_label.set_valign(Gtk.Align.CENTER)
        ff_row.add_suffix(self._ff_ver_label)
        tools.add(ff_row)
        page.add(tools)

        self.add(page)
        threading.Thread(target=self._probe_versions, daemon=True).start()

    def _probe_versions(self) -> None:
        yt_ver = "Not found"
        ff_ver = "Not found"
        try:
            yt_ver = subprocess.check_output(
                [self.settings.resolved_ytdlp(), "--version"], text=True, timeout=6
            ).strip()
        except Exception:
            pass
        try:
            line = subprocess.check_output(
                [self.settings.resolved_ffmpeg(), "-version"], text=True, timeout=6
            ).splitlines()[0]
            parts = line.split()
            ff_ver = parts[2] if len(parts) > 2 else "OK"
        except Exception:
            pass
        GLib.idle_add(self._yt_ver_label.set_label, yt_ver)
        GLib.idle_add(self._ff_ver_label.set_label, ff_ver)

    def _on_update_ytdlp(self, btn: Gtk.Button) -> None:
        btn.set_sensitive(False)
        btn.set_label("Updating…")

        def worker():
            msg = "yt-dlp updated."
            try:
                out = subprocess.check_output(
                    [self.settings.resolved_ytdlp(), "-U"],
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=90,
                )
                last = [ln.strip() for ln in out.splitlines() if ln.strip()]
                if last:
                    msg = last[-1][:120]
            except Exception as exc:
                msg = f"Update failed: {str(exc)[:100]}"
            GLib.idle_add(done, msg)

        def done(message: str):
            btn.set_sensitive(True)
            btn.set_label("Update")
            self.on_toast(message)
            threading.Thread(target=self._probe_versions, daemon=True).start()
            return False

        threading.Thread(target=worker, daemon=True).start()

    def _set_attr(self, attr: str, value) -> None:
        setattr(self.settings, attr, value)
        self._save()

    def _on_conc_changed(self, row: Adw.SpinRow, _param) -> None:
        self.settings.max_concurrent = int(row.get_value())
        self._save()

    def _on_theme_changed(self, theme: str) -> None:
        self.settings.theme = theme
        style = Adw.StyleManager.get_default()
        if theme == "dark":
            style.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        elif theme == "light":
            style.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        else:
            style.set_color_scheme(Adw.ColorScheme.DEFAULT)
        self._save()

    def _on_pick_folder(self, _btn: Gtk.Button) -> None:
        dialog = Gtk.FileDialog(title="Choose Download Folder")
        cur = Path(self.settings.download_dir).expanduser()
        if cur.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(cur)))

        def on_done(dlg: Gtk.FileDialog, res: Gio.AsyncResult):
            try:
                folder = dlg.select_folder_finish(res)
                if folder and folder.get_path():
                    self.settings.download_dir = folder.get_path()
                    self._folder_row.set_subtitle(self.settings.download_dir)
                    self._save()
            except Exception:
                pass

        dialog.select_folder(self.get_root(), None, on_done)

    def _on_pick_cookies(self, _btn: Gtk.Button) -> None:
        dialog = Gtk.FileDialog(title="Select cookies.txt")

        def on_done(dlg: Gtk.FileDialog, res: Gio.AsyncResult):
            try:
                f = dlg.open_finish(res)
                if f and f.get_path():
                    self.settings.cookies_file = f.get_path()
                    self._cookies_row.set_subtitle(self.settings.cookies_file)
                    self._save()
            except Exception:
                pass

        dialog.open(self.get_root(), None, on_done)

    def _on_clear_cookies(self, _btn: Gtk.Button) -> None:
        self.settings.cookies_file = ""
        self._cookies_row.set_subtitle("Not set")
        self._save()
