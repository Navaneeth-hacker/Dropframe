"""Main Adw.ApplicationWindow for Dropframe."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk

from .. import APP_ID, APP_NAME, APP_TAGLINE, APP_VERSION
from ..config import Settings, save_settings
from ..engine import DownloadJob, DropframeEngine
from .fetch_page import FetchPage
from .evidence_page import EvidencePage
from .library_page import LibraryPage
from .player_view import PlayerPage
from .preferences import DropframePreferences
from .queue_page import QueuePage, open_path_default


class DropframeWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, settings: Settings, engine: DropframeEngine) -> None:
        super().__init__(application=app, title=APP_NAME)
        self.app = app
        self.settings = settings
        self.engine = engine

        self.set_default_size(
            max(760, settings.window_width),
            max(560, settings.window_height),
        )
        self.set_size_request(680, 500)
        self.set_icon_name(APP_ID)

        self._toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()
        self._toolbar_view = toolbar_view

        # ── Header Bar ─────────────────────────────────────────────────
        header = Adw.HeaderBar()
        self._header_bar = header

        # Left brand mark + title
        brand_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        brand_box.set_margin_start(4)
        brand_icon = Gtk.Image.new_from_icon_name(APP_ID)
        brand_icon.set_pixel_size(22)
        brand_lbl = Gtk.Label(label=APP_NAME)
        brand_lbl.add_css_class("df-brand-title")
        brand_box.append(brand_icon)
        brand_box.append(brand_lbl)
        header.pack_start(brand_box)

        # Center view switcher
        self._view_stack = Adw.ViewStack()
        self._view_stack.set_vhomogeneous(False)
        self._switcher = Adw.ViewSwitcher()
        self._switcher.set_stack(self._view_stack)
        self._switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(self._switcher)

        # Right actions: preferences + menu
        menu = Gio.Menu()
        menu.append("Open Download Folder", "win.open-folder")
        menu.append("Preferences", "win.preferences")
        menu.append("About Dropframe", "win.about")

        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, tooltip_text="Menu")
        header.pack_end(menu_btn)

        prefs_btn = Gtk.Button(icon_name="emblem-system-symbolic", tooltip_text="Preferences")
        prefs_btn.connect("clicked", lambda _: self.open_preferences())
        header.pack_end(prefs_btn)

        toolbar_view.add_top_bar(header)

        # ── Pages ──────────────────────────────────────────────────────
        self._fetch_page = FetchPage(
            engine=self.engine,
            settings=self.settings,
            on_toast=self.show_toast,
            on_goto_queue=lambda: self._view_stack.set_visible_child_name("queue"),
        )
        self._queue_page = QueuePage(
            engine=self.engine,
            on_toast=self.show_toast,
            on_play=self.play_media,
        )
        self._library_page = LibraryPage(
            settings=self.settings,
            on_toast=self.show_toast,
            on_play=self.play_media,
        )
        self._player_page = PlayerPage(
            settings=self.settings,
            on_toast=self.show_toast,
            on_toggle_fullscreen=self._set_player_fullscreen,
        )
        self._evidence_page = EvidencePage(
            settings=self.settings,
            on_toast=self.show_toast,
        )
        self._fetch_page.set_goto_cases_callback(
            lambda: self._view_stack.set_visible_child_name("cases")
        )

        self._view_stack.add_titled_with_icon(self._fetch_page, "fetch", "Fetch", "insert-link-symbolic")
        self._queue_stack_page = self._view_stack.add_titled_with_icon(
            self._queue_page, "queue", "Queue", "folder-download-symbolic"
        )
        self._view_stack.add_titled_with_icon(self._library_page, "library", "Library", "folder-videos-symbolic")
        self._view_stack.add_titled_with_icon(self._player_page, "player", "Player", "multimedia-player-symbolic")
        self._view_stack.add_titled_with_icon(self._evidence_page, "cases", "Cases", "security-high-symbolic")

        self._view_stack.connect("notify::visible-child-name", self._on_tab_changed)

        toolbar_view.set_content(self._view_stack)
        self._toast_overlay.set_child(toolbar_view)
        self.set_content(self._toast_overlay)

        # Register actions
        self._register_actions()

        # Subscribe to engine events
        self.engine.add_listener(self._on_engine_update)
        self.engine.add_completion_listener(self._on_job_complete)

        # Check clipboard on window focus / start
        self.connect("notify::is-active", self._on_focus_change)
        self.connect("close-request", self._on_close_request)
        key_ctrl = Gtk.EventControllerKey.new()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)
        GLib.timeout_add(350, self._initial_clipboard_check)

        self._update_queue_badge()

    def _register_actions(self) -> None:
        act_prefs = Gio.SimpleAction.new("preferences", None)
        act_prefs.connect("activate", lambda *_: self.open_preferences())
        self.add_action(act_prefs)

        act_about = Gio.SimpleAction.new("about", None)
        act_about.connect("activate", lambda *_: self.open_about())
        self.add_action(act_about)

        act_folder = Gio.SimpleAction.new("open-folder", None)
        act_folder.connect("activate", lambda *_: self._library_page._open_download_dir())
        self.add_action(act_folder)

        self.app.set_accels_for_action("win.preferences", ["<Primary>comma"])

    def _initial_clipboard_check(self) -> bool:
        self._fetch_page.check_clipboard_hint()
        return False

    def _on_focus_change(self, _win, _param) -> None:
        if self.is_active() and self._view_stack.get_visible_child_name() == "fetch":
            self._fetch_page.check_clipboard_hint()

    def _on_tab_changed(self, stack: Adw.ViewStack, _param) -> None:
        name = stack.get_visible_child_name()
        if name == "library":
            self._library_page.refresh()
        elif name == "queue":
            self._queue_page.refresh_all()
        elif name == "cases":
            self._evidence_page.refresh()

    def _on_engine_update(self, job: DownloadJob | None) -> None:
        def apply():
            if job is None:
                self._queue_page.refresh_all()
            else:
                self._queue_page.refresh_job(job)
            self._update_queue_badge()
            return False

        GLib.idle_add(apply)

    def _on_job_complete(self, job: DownloadJob) -> None:
        def notify():
            if job.status == "done":
                self.show_toast(f"Saved: {job.title[:48]}")
                if self.settings.notifications and not self.is_active():
                    n = Gio.Notification.new("Download complete")
                    n.set_body(job.title)
                    n.set_icon(Gio.ThemedIcon.new(APP_ID))
                    self.app.send_notification(f"df-{job.id}", n)
                if self._view_stack.get_visible_child_name() == "library":
                    self._library_page.refresh()
            elif job.status == "failed":
                if self.settings.notifications and not self.is_active():
                    n = Gio.Notification.new("Download failed")
                    n.set_body(f"{job.title}: {job.error[:80]}")
                    self.app.send_notification(f"df-{job.id}", n)
            return False

        GLib.idle_add(notify)

    def _update_queue_badge(self) -> None:
        active = self.engine.active_count()
        self._queue_stack_page.set_badge_number(active)
        self._queue_stack_page.set_needs_attention(active > 0)

    def show_toast(self, message: str) -> None:
        toast = Adw.Toast.new(message)
        toast.set_timeout(3)
        self._toast_overlay.add_toast(toast)

    def open_preferences(self) -> None:
        dlg = DropframePreferences(
            settings=self.settings,
            on_changed=self._fetch_page.sync_defaults_from_settings,
            on_toast=self.show_toast,
        )
        dlg.present(self)

    def open_about(self) -> None:
        dlg = Adw.AboutDialog(
            application_name=APP_NAME,
            application_icon=APP_ID,
            version=APP_VERSION,
            comments=APP_TAGLINE.replace("&", "&amp;") + "\nUses yt-dlp, FFmpeg, and LibVLC.",
            copyright="© 2026 Navaneeth. All rights reserved.",
            license_type=Gtk.License.CUSTOM,
            license=(
                "Dropframe is free to use, NOT open source.\n\n"
                "Copyright (c) 2026 Navaneeth. All rights reserved.\n"
                "You may install and use this software free of charge, but you may not "
                "copy, modify, redistribute, rebrand, or sell Dropframe or its source code "
                "without written permission from the copyright holder.\n\n"
                "Provided \"AS IS\" without warranty of any kind.\n"
                "Separately installed third-party tools (yt-dlp, FFmpeg, LibVLC, GTK 4, "
                "Libadwaita, requests, OpenSSH) remain under their own licenses."
            ),
        )
        dlg.present(self)

    def play_media(self, path_or_url: str) -> None:
        if self.settings.use_builtin_player:
            self._view_stack.set_visible_child_name("player")
            self._player_page.play_target(path_or_url)
        else:
            open_path_default(path_or_url)

    def _set_player_fullscreen(self, enabled: bool) -> None:
        self._header_bar.set_visible(not enabled)
        if enabled:
            self.fullscreen()
        else:
            self.unfullscreen()

    def _on_key_pressed(self, _ctrl, keyval: int, _keycode: int, _state) -> bool:
        if self._view_stack.get_visible_child_name() == "player":
            # Avoid stealing keys from an entry widget
            focus = self.get_focus()
            if isinstance(focus, (Gtk.Entry, Gtk.TextView, Gtk.SearchEntry)):
                return False
            return self._player_page.handle_key(keyval)
        return False

    def _on_close_request(self, _win) -> bool:
        self._player_page.shutdown()
        w, h = self.get_default_size()
        if w > 0 and h > 0:
            self.settings.window_width = w
            self.settings.window_height = h
            save_settings(self.settings)
        # Cancel active processes gracefully if any are running? Keep prompt clean or stop them.
        active = self.engine.active_count()
        if active > 0:
            self.engine.cancel_all()
        return False
