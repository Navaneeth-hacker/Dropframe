"""Main Fetch workspace: URL input, instant preview, quality picker, clip/trim, and playlist picker."""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from ..config import (
    AUDIO_PRESETS,
    AUDIO_TAG_MODES,
    SUPPORTED_SITES,
    Settings,
    VIDEO_CODECS,
    VIDEO_CONTAINERS,
    format_duration,
    has_list_param,
    is_playlist_url,
    is_valid_url,
    parse_clip_seconds,
    sanitize_filename,
)
from ..engine import DownloadJob, DropframeEngine
from ..evidence import (
    DEFAULT_CASES_ROOT,
    DEFAULT_KEY_DIR,
    DEFAULT_SIGNER_ID,
    build_manifest,
    capture_evidence,
    ensure_signing_key,
    generate_report,
    sign_manifest,
)
from ..preview import download_thumbnail_cached, fetch_instant_preview
from .styles import load_picture_from_file, make_thumbnail_widget


class FetchPage(Gtk.ScrolledWindow):
    def __init__(
        self,
        engine: DropframeEngine,
        settings: Settings,
        on_toast: Callable[[str], None],
        on_goto_queue: Callable[[], None],
    ) -> None:
        super().__init__()
        self.engine = engine
        self.settings = settings
        self.on_toast = on_toast
        self.on_goto_queue = on_goto_queue

        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._probe_seq = 0
        self._current_url = ""
        self._current_probe: dict[str, Any] | None = None
        self._current_thumb_path: str = ""
        self._selected_quality: dict[str, Any] | None = None
        self._quality_buttons: list[tuple[Gtk.ToggleButton, dict[str, Any]]] = []
        self._custom_out_dir: str = ""
        self._playlist_checks: list[tuple[Gtk.CheckButton, dict[str, Any]]] = []
        self._last_clip_url = ""
        self._mode = "video"  # video | audio | thumbnail
        self._ev_cancel: threading.Event | None = None
        self._on_goto_cases: Callable[[], None] | None = None

        clamp = Adw.Clamp(maximum_size=820, tightening_threshold=580)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        root.set_margin_start(24)
        root.set_margin_end(24)
        root.set_margin_top(26)
        root.set_margin_bottom(32)
        clamp.set_child(root)
        self.set_child(clamp)

        # ── Hero heading ───────────────────────────────────────────────
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        hero.set_halign(Gtk.Align.CENTER)
        title = Gtk.Label(label="Grab video or audio, up to 4K")
        title.add_css_class("df-hero-title")
        sub = Gtk.Label(label="Paste any link from YouTube, Vimeo, TikTok, Instagram, X, Reddit, SoundCloud & more.")
        sub.add_css_class("df-hero-sub")
        sub.set_justify(Gtk.Justification.CENTER)
        sub.set_wrap(True)
        hero.append(title)
        hero.append(sub)
        root.append(hero)

        # ── Clipboard hint banner ──────────────────────────────────────
        self._clip_banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._clip_banner.add_css_class("df-banner-clip")
        self._clip_banner.set_visible(False)
        clip_icon = Gtk.Image.new_from_icon_name("edit-paste-symbolic")
        clip_icon.set_opacity(0.85)
        self._clip_label = Gtk.Label(xalign=0)
        self._clip_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        self._clip_label.set_hexpand(True)
        self._clip_label.add_css_class("caption")
        clip_use_btn = Gtk.Button(label="Paste & Analyze")
        clip_use_btn.add_css_class("suggested-action")
        clip_use_btn.add_css_class("pill")
        clip_use_btn.connect("clicked", self._on_use_clipboard_banner)
        clip_dismiss = Gtk.Button(icon_name="window-close-symbolic")
        clip_dismiss.add_css_class("flat")
        clip_dismiss.add_css_class("circular")
        clip_dismiss.connect("clicked", lambda _: self._clip_banner.set_visible(False))
        self._clip_banner.append(clip_icon)
        self._clip_banner.append(self._clip_label)
        self._clip_banner.append(clip_use_btn)
        self._clip_banner.append(clip_dismiss)
        root.append(self._clip_banner)

        # ── URL Entry Card ─────────────────────────────────────────────
        url_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        url_card.add_css_class("df-url-card")

        link_icon = Gtk.Image.new_from_icon_name("insert-link-symbolic")
        link_icon.set_opacity(0.55)
        url_card.append(link_icon)

        self._url_entry = Gtk.Entry()
        self._url_entry.set_placeholder_text("https://youtube.com/watch?v=…  or any supported media URL")
        self._url_entry.set_hexpand(True)
        self._url_entry.add_css_class("df-url-entry")
        self._url_entry.set_has_frame(False)
        self._url_entry.connect("activate", lambda _: self.start_probe())
        self._url_entry.connect("changed", self._on_url_changed)
        url_card.append(self._url_entry)

        self._clear_btn = Gtk.Button(icon_name="edit-clear-symbolic", tooltip_text="Clear")
        self._clear_btn.add_css_class("flat")
        self._clear_btn.add_css_class("circular")
        self._clear_btn.set_visible(False)
        self._clear_btn.connect("clicked", self._on_clear_url)
        url_card.append(self._clear_btn)

        paste_btn = Gtk.Button(label="Paste")
        paste_btn.add_css_class("flat")
        paste_btn.connect("clicked", self._on_paste_clicked)
        url_card.append(paste_btn)

        self._analyze_btn = Gtk.Button(label="Analyze")
        self._analyze_btn.add_css_class("df-cta")
        self._analyze_btn.connect("clicked", lambda _: self.start_probe())
        url_card.append(self._analyze_btn)
        root.append(url_card)

        # Evidence Mode toggle row
        ev_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        ev_bar.set_halign(Gtk.Align.CENTER)
        self._ev_toggle = Gtk.ToggleButton(label="Evidence Mode")
        self._ev_toggle.add_css_class("df-filter-chip")
        self._ev_toggle.set_tooltip_text("Capture raw untouched streams into ~/Dropframe-Cases/ with SHA-256 manifest and SSH signature")
        self._ev_toggle.connect("toggled", self._on_ev_toggle)
        self._ev_hint_lbl = Gtk.Label(label="Normal download mode")
        self._ev_hint_lbl.add_css_class("df-meta")
        self._ev_status_lbl = Gtk.Label(label="")
        self._ev_status_lbl.add_css_class("caption")
        self._ev_status_lbl.add_css_class("df-mono")
        self._ev_cancel_btn = Gtk.Button(label="Cancel Capture")
        self._ev_cancel_btn.add_css_class("flat")
        self._ev_cancel_btn.set_visible(False)
        self._ev_cancel_btn.connect("clicked", self._on_ev_cancel)
        ev_bar.append(self._ev_toggle)
        ev_bar.append(self._ev_hint_lbl)
        ev_bar.append(self._ev_status_lbl)
        ev_bar.append(self._ev_cancel_btn)
        root.append(ev_bar)

        # Subtle watch+playlist prompt
        self._pl_hint_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._pl_hint_box.set_halign(Gtk.Align.CENTER)
        self._pl_hint_box.set_visible(False)
        pl_hint_lbl = Gtk.Label(label="This link belongs to a playlist.")
        pl_hint_lbl.add_css_class("df-meta")
        pl_hint_btn = Gtk.Button(label="Load Full Playlist")
        pl_hint_btn.add_css_class("flat")
        pl_hint_btn.connect("clicked", lambda _: self.start_probe(force_playlist=True))
        self._pl_hint_box.append(pl_hint_lbl)
        self._pl_hint_box.append(pl_hint_btn)
        root.append(self._pl_hint_box)

        # ── Error Box ──────────────────────────────────────────────────
        self._error_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._error_box.add_css_class("df-error-box")
        self._error_box.set_visible(False)
        err_icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
        err_icon.add_css_class("error")
        self._error_lbl = Gtk.Label(xalign=0, wrap=True)
        self._error_lbl.set_hexpand(True)
        self._error_lbl.add_css_class("caption")
        err_retry = Gtk.Button(label="Retry")
        err_retry.add_css_class("flat")
        err_retry.connect("clicked", lambda _: self.start_probe())
        self._error_box.append(err_icon)
        self._error_box.append(self._error_lbl)
        self._error_box.append(err_retry)
        root.append(self._error_box)

        # ── Single Media Preview + Options Card ────────────────────────
        self._result_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self._result_card.add_css_class("df-card")
        self._result_card.set_visible(False)

        # Preview header
        prev_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        thumb_ov, self._thumb_pic, self._thumb_fallback = make_thumbnail_widget(208, 117, "df-thumb-frame")
        prev_row.append(thumb_ov)

        info_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        info_col.set_hexpand(True)
        info_col.set_valign(Gtk.Align.CENTER)

        badge_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._source_pill = Gtk.Label(label="WEB")
        self._source_pill.add_css_class("df-pill-accent")
        self._dur_pill = Gtk.Label(label="--:--")
        self._dur_pill.add_css_class("df-pill")
        self._dur_pill.add_css_class("df-mono")
        self._res_pill = Gtk.Label()
        self._res_pill.add_css_class("df-pill")
        self._res_pill.set_visible(False)
        self._probe_spinner = Gtk.Spinner()
        self._probe_spinner.set_visible(False)
        self._probe_state_lbl = Gtk.Label(label="")
        self._probe_state_lbl.add_css_class("caption")
        self._probe_state_lbl.add_css_class("dim-label")
        badge_line.append(self._source_pill)
        badge_line.append(self._dur_pill)
        badge_line.append(self._res_pill)
        badge_line.append(self._probe_spinner)
        badge_line.append(self._probe_state_lbl)
        info_col.append(badge_line)

        self._media_title = Gtk.Label(xalign=0, wrap=True, lines=2)
        self._media_title.set_ellipsize(Pango.EllipsizeMode.END)
        self._media_title.add_css_class("title-4")
        info_col.append(self._media_title)

        self._media_uploader = Gtk.Label(xalign=0)
        self._media_uploader.set_ellipsize(Pango.EllipsizeMode.END)
        self._media_uploader.add_css_class("df-meta")
        info_col.append(self._media_uploader)

        prev_row.append(info_col)
        self._result_card.append(prev_row)

        # Mode switcher (Video / Audio / Thumbnail)
        mode_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        mode_bar.set_halign(Gtk.Align.START)
        self._mode_video_btn = Gtk.ToggleButton(label="Video")
        self._mode_audio_btn = Gtk.ToggleButton(label="Audio")
        self._mode_thumb_btn = Gtk.ToggleButton(label="Thumbnail")
        self._mode_audio_btn.set_group(self._mode_video_btn)
        self._mode_thumb_btn.set_group(self._mode_video_btn)
        self._mode_video_btn.set_active(True)
        for b in (self._mode_video_btn, self._mode_audio_btn, self._mode_thumb_btn):
            b.add_css_class("df-filter-chip")
        self._mode_video_btn.connect("toggled", lambda b: self._set_mode("video") if b.get_active() else None)
        self._mode_audio_btn.connect("toggled", lambda b: self._set_mode("audio") if b.get_active() else None)
        self._mode_thumb_btn.connect("toggled", lambda b: self._set_mode("thumbnail") if b.get_active() else None)
        mode_bar.append(self._mode_video_btn)
        mode_bar.append(self._mode_audio_btn)
        mode_bar.append(self._mode_thumb_btn)
        self._result_card.append(mode_bar)

        # Mode panels
        self._mode_stack = Gtk.Stack()
        self._mode_stack.set_vhomogeneous(False)
        self._mode_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        # Video panel: quality grid
        vid_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._quality_flow = Gtk.FlowBox()
        self._quality_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self._quality_flow.set_homogeneous(True)
        self._quality_flow.set_min_children_per_line(2)
        self._quality_flow.set_max_children_per_line(3)
        self._quality_flow.set_row_spacing(8)
        self._quality_flow.set_column_spacing(8)
        vid_panel.append(self._quality_flow)
        self._mode_stack.add_named(vid_panel, "video")

        # Audio panel
        aud_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        aud_grid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        af_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        af_lbl = Gtk.Label(label="FORMAT", xalign=0)
        af_lbl.add_css_class("df-section-label")
        self._audio_fmt_dd = Gtk.DropDown.new_from_strings([a["label"] for a in AUDIO_PRESETS])
        self._audio_fmt_dd.connect("notify::selected", self._on_audio_fmt_changed)
        af_col.append(af_lbl)
        af_col.append(self._audio_fmt_dd)

        aq_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        aq_lbl = Gtk.Label(label="BITRATE / QUALITY", xalign=0)
        aq_lbl.add_css_class("df-section-label")
        self._audio_br_dd = Gtk.DropDown.new_from_strings(["Best", "320 kbps", "192 kbps", "128 kbps"])
        aq_col.append(aq_lbl)
        aq_col.append(self._audio_br_dd)

        at_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        at_lbl = Gtk.Label(label="METADATA", xalign=0)
        at_lbl.add_css_class("df-section-label")
        self._audio_tags_dd = Gtk.DropDown.new_from_strings([lbl for _, lbl in AUDIO_TAG_MODES])
        at_col.append(at_lbl)
        at_col.append(self._audio_tags_dd)

        aud_grid.append(af_col)
        aud_grid.append(aq_col)
        aud_grid.append(at_col)
        aud_panel.append(aud_grid)
        self._mode_stack.add_named(aud_panel, "audio")

        # Thumbnail panel
        thumb_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        tp_lbl = Gtk.Label(
            label="Saves the highest-resolution cover artwork available as a JPG image.",
            xalign=0,
            wrap=True,
        )
        tp_lbl.add_css_class("df-meta")
        thumb_panel.append(tp_lbl)
        self._mode_stack.add_named(thumb_panel, "thumbnail")

        self._result_card.append(self._mode_stack)

        # Advanced options expander (Clip, Container/Codec, Folder)
        adv_exp = Gtk.Expander(label="Trim clip, container & save folder")
        adv_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        adv_box.set_margin_top(10)

        # Clip row
        clip_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        clip_lbl = Gtk.Label(label="Clip segment (optional)", xalign=0)
        clip_lbl.set_hexpand(True)
        clip_lbl.add_css_class("caption")
        self._clip_start_entry = Gtk.Entry(placeholder_text="Start (e.g. 0:30)")
        self._clip_start_entry.set_width_chars(14)
        arrow_lbl = Gtk.Label(label="→")
        arrow_lbl.add_css_class("dim-label")
        self._clip_end_entry = Gtk.Entry(placeholder_text="End (e.g. 2:15)")
        self._clip_end_entry.set_width_chars(14)
        clip_row.append(clip_lbl)
        clip_row.append(self._clip_start_entry)
        clip_row.append(arrow_lbl)
        clip_row.append(self._clip_end_entry)
        adv_box.append(clip_row)

        # Container & codec row
        cc_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        c_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        c_lbl = Gtk.Label(label="VIDEO CONTAINER", xalign=0)
        c_lbl.add_css_class("df-section-label")
        self._container_dd = Gtk.DropDown.new_from_strings([lbl for _, lbl in VIDEO_CONTAINERS])
        c_col.append(c_lbl)
        c_col.append(self._container_dd)

        co_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        co_lbl = Gtk.Label(label="CODEC PREFERENCE", xalign=0)
        co_lbl.add_css_class("df-section-label")
        self._codec_dd = Gtk.DropDown.new_from_strings([lbl for _, lbl in VIDEO_CODECS])
        co_col.append(co_lbl)
        co_col.append(self._codec_dd)
        cc_row.append(c_col)
        cc_row.append(co_col)
        adv_box.append(cc_row)

        # Save folder override
        fld_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._save_dir_lbl = Gtk.Label(xalign=0)
        self._save_dir_lbl.set_ellipsize(Pango.EllipsizeMode.START)
        self._save_dir_lbl.set_hexpand(True)
        self._save_dir_lbl.add_css_class("df-meta")
        self._save_dir_lbl.add_css_class("df-mono")
        fld_pick = Gtk.Button(label="Change Folder…")
        fld_pick.connect("clicked", self._on_pick_override_dir)
        fld_row.append(Gtk.Label(label="Save to:", css_classes=["caption"]))
        fld_row.append(self._save_dir_lbl)
        fld_row.append(fld_pick)
        adv_box.append(fld_row)

        adv_exp.set_child(adv_box)
        self._result_card.append(adv_exp)

        # Download action row
        dl_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._dl_summary_lbl = Gtk.Label(xalign=0)
        self._dl_summary_lbl.set_hexpand(True)
        self._dl_summary_lbl.add_css_class("df-meta")
        self._download_btn = Gtk.Button(label="Download Now")
        self._download_btn.add_css_class("df-cta")
        self._download_btn.add_css_class("df-cta-large")
        self._download_btn.connect("clicked", self._on_download_single)
        dl_bar.append(self._dl_summary_lbl)
        dl_bar.append(self._download_btn)
        self._result_card.append(dl_bar)

        root.append(self._result_card)

        # ── Playlist Card ──────────────────────────────────────────────
        self._playlist_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self._playlist_card.add_css_class("df-card")
        self._playlist_card.set_visible(False)

        pl_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        pl_titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        self._pl_title_lbl = Gtk.Label(xalign=0)
        self._pl_title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._pl_title_lbl.add_css_class("title-4")
        self._pl_sub_lbl = Gtk.Label(xalign=0)
        self._pl_sub_lbl.add_css_class("df-meta")
        pl_titles.append(self._pl_title_lbl)
        pl_titles.append(self._pl_sub_lbl)
        pl_head.append(pl_titles)

        self._pl_quality_dd = Gtk.DropDown.new_from_strings([
            "1080p MP4", "720p MP4", "480p MP4", "360p MP4", "MP3 Audio (320k)",
        ])
        pl_head.append(self._pl_quality_dd)
        self._playlist_card.append(pl_head)

        pl_sel_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sel_all_btn = Gtk.Button(label="Select All")
        sel_all_btn.add_css_class("flat")
        sel_all_btn.connect("clicked", lambda _: self._set_all_playlist(True))
        sel_none_btn = Gtk.Button(label="Select None")
        sel_none_btn.add_css_class("flat")
        sel_none_btn.connect("clicked", lambda _: self._set_all_playlist(False))
        self._pl_count_lbl = Gtk.Label(xalign=1, hexpand=True)
        self._pl_count_lbl.add_css_class("df-meta")
        self._pl_count_lbl.add_css_class("df-mono")
        pl_sel_row.append(sel_all_btn)
        pl_sel_row.append(sel_none_btn)
        pl_sel_row.append(self._pl_count_lbl)
        self._playlist_card.append(pl_sel_row)

        pl_scroll = Gtk.ScrolledWindow()
        pl_scroll.set_min_content_height(240)
        pl_scroll.set_max_content_height(360)
        pl_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._pl_items_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        pl_scroll.set_child(self._pl_items_box)
        self._playlist_card.append(pl_scroll)

        pl_foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._pl_folder_lbl = Gtk.Label(xalign=0, hexpand=True)
        self._pl_folder_lbl.set_ellipsize(Pango.EllipsizeMode.START)
        self._pl_folder_lbl.add_css_class("df-meta")
        self._pl_download_btn = Gtk.Button(label="Queue Selected")
        self._pl_download_btn.add_css_class("df-cta")
        self._pl_download_btn.add_css_class("df-cta-large")
        self._pl_download_btn.connect("clicked", self._on_download_playlist)
        pl_foot.append(self._pl_folder_lbl)
        pl_foot.append(self._pl_download_btn)
        self._playlist_card.append(pl_foot)

        root.append(self._playlist_card)

        # ── Supported Sites Strip ──────────────────────────────────────
        sites_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sites_box.set_margin_top(6)
        sites_lbl = Gtk.Label(label="WORKS WITH 1,000+ SITES", xalign=0.5)
        sites_lbl.add_css_class("df-section-label")
        sites_flow = Gtk.FlowBox()
        sites_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        sites_flow.set_halign(Gtk.Align.CENTER)
        sites_flow.set_max_children_per_line(14)
        sites_flow.set_row_spacing(6)
        sites_flow.set_column_spacing(6)
        for site in SUPPORTED_SITES:
            chip = Gtk.Label(label=site)
            chip.add_css_class("df-site-chip")
            sites_flow.append(chip)
        sites_box.append(sites_lbl)
        sites_box.append(sites_flow)
        root.append(sites_box)

        self.sync_defaults_from_settings()

    # ── Settings sync ──────────────────────────────────────────────────

    def sync_defaults_from_settings(self) -> None:
        self._save_dir_lbl.set_label(self._custom_out_dir or self.settings.download_dir)
        fmt_keys = [k for k, _ in VIDEO_CONTAINERS]
        if self.settings.default_format in fmt_keys:
            self._container_dd.set_selected(fmt_keys.index(self.settings.default_format))
        codec_keys = [k for k, _ in VIDEO_CODECS]
        if self.settings.default_codec in codec_keys:
            self._codec_dd.set_selected(codec_keys.index(self.settings.default_codec))
        af_keys = [a["id"] for a in AUDIO_PRESETS]
        if self.settings.default_audio_format in af_keys:
            self._audio_fmt_dd.set_selected(af_keys.index(self.settings.default_audio_format))
        tag_keys = [k for k, _ in AUDIO_TAG_MODES]
        if self.settings.default_audio_tags in tag_keys:
            self._audio_tags_dd.set_selected(tag_keys.index(self.settings.default_audio_tags))

    # ── Clipboard detection ────────────────────────────────────────────

    def check_clipboard_hint(self) -> None:
        if not self.settings.clipboard_hint:
            return
        display = Gdk.Display.get_default()
        if not display:
            return
        clipboard = display.get_clipboard()

        def on_text(cb: Gdk.Clipboard, res: Gio.AsyncResult):
            try:
                text = (cb.read_text_finish(res) or "").strip()
            except Exception:
                return
            if (
                is_valid_url(text)
                and text != self._last_clip_url
                and text != self._url_entry.get_text().strip()
                and any(
                    d in text.lower()
                    for d in (
                        "youtube.com", "youtu.be", "vimeo.com", "tiktok.com",
                        "instagram.com", "twitter.com", "x.com", "reddit.com",
                        "soundcloud.com", "twitch.tv", "facebook.com", "fb.watch",
                        "bsky.app", "dailymotion.com", "pinterest.com", "tumblr.com",
                    )
                )
            ):
                self._last_clip_url = text
                self._clip_label.set_label(f"Link in clipboard: {text}")
                self._clip_banner.set_visible(True)

        clipboard.read_text_async(None, on_text)

    def _on_use_clipboard_banner(self, _btn: Gtk.Button) -> None:
        if self._last_clip_url:
            self._url_entry.set_text(self._last_clip_url)
            self._clip_banner.set_visible(False)
            self.start_probe()

    def _on_paste_clicked(self, _btn: Gtk.Button) -> None:
        display = Gdk.Display.get_default()
        if not display:
            return
        cb = display.get_clipboard()

        def on_text(c: Gdk.Clipboard, res: Gio.AsyncResult):
            try:
                text = (c.read_text_finish(res) or "").strip()
            except Exception:
                return
            if text:
                self._url_entry.set_text(text)
                self._clip_banner.set_visible(False)
                if is_valid_url(text):
                    self.start_probe()

        cb.read_text_async(None, on_text)

    def _on_url_changed(self, entry: Gtk.Entry) -> None:
        text = entry.get_text().strip()
        self._clear_btn.set_visible(bool(text))
        self._pl_hint_box.set_visible(is_valid_url(text) and has_list_param(text) and not is_playlist_url(text))

    def _on_clear_url(self, _btn: Gtk.Button) -> None:
        self._url_entry.set_text("")
        self._result_card.set_visible(False)
        self._playlist_card.set_visible(False)
        self._error_box.set_visible(False)
        self._pl_hint_box.set_visible(False)
        self._current_probe = None
        self._current_url = ""

    # ── Probing ────────────────────────────────────────────────────────

    def start_probe(self, *, force_playlist: bool = False) -> None:
        if self._ev_toggle.get_active():
            self._start_evidence_capture()
            return
        url = self._url_entry.get_text().strip()
        if not is_valid_url(url):
            self._show_error("Please enter a valid http:// or https:// media link.")
            return

        self._clip_banner.set_visible(False)
        self._error_box.set_visible(False)
        self._probe_seq += 1
        seq = self._probe_seq
        self._current_url = url
        self._current_probe = None
        self._current_thumb_path = ""
        self._analyze_btn.set_sensitive(False)
        self._analyze_btn.set_label("Analyzing…")

        want_playlist = force_playlist or is_playlist_url(url)
        if want_playlist:
            self._result_card.set_visible(False)
            self._playlist_card.set_visible(False)
            self._pl_hint_box.set_visible(False)
            threading.Thread(target=self._probe_playlist_worker, args=(seq, url), daemon=True).start()
        else:
            self._playlist_card.set_visible(False)
            self._prepare_loading_card(url)
            threading.Thread(target=self._instant_preview_worker, args=(seq, url), daemon=True).start()
            threading.Thread(target=self._probe_single_worker, args=(seq, url), daemon=True).start()

    def _prepare_loading_card(self, url: str) -> None:
        self._result_card.set_visible(True)
        self._thumb_pic.set_visible(False)
        self._thumb_fallback.set_visible(True)
        self._source_pill.set_label("LOADING")
        self._dur_pill.set_label("--:--")
        self._res_pill.set_visible(False)
        self._media_title.set_label("Fetching media info…")
        self._media_uploader.set_label(url)
        self._probe_spinner.set_visible(True)
        self._probe_spinner.start()
        self._probe_state_lbl.set_label("Reading formats…")
        self._download_btn.set_sensitive(False)
        self._clear_quality_rows()
        self._dl_summary_lbl.set_label("Probing available qualities…")

    def _instant_preview_worker(self, seq: int, url: str) -> None:
        prev = fetch_instant_preview(url)
        if not prev:
            return
        thumb_path = ""
        if prev.get("thumbnail"):
            tp = download_thumbnail_cached(prev["thumbnail"])
            if tp:
                thumb_path = str(tp)

        def apply():
            if seq != self._probe_seq or self._current_probe is not None:
                return False
            if prev.get("title"):
                self._media_title.set_label(prev["title"])
            if prev.get("uploader"):
                self._media_uploader.set_label(prev["uploader"])
            if thumb_path:
                if load_picture_from_file(self._thumb_pic, thumb_path, max_width=420):
                    self._thumb_pic.set_visible(True)
                    self._thumb_fallback.set_visible(False)
                    self._current_thumb_path = thumb_path
            return False

        GLib.idle_add(apply)

    def _probe_single_worker(self, seq: int, url: str) -> None:
        try:
            data = self.engine.probe_url(url)
        except Exception as exc:
            def on_err():
                if seq != self._probe_seq:
                    return False
                self._analyze_btn.set_sensitive(True)
                self._analyze_btn.set_label("Analyze")
                self._probe_spinner.stop()
                self._probe_spinner.set_visible(False)
                self._result_card.set_visible(False)
                self._show_error(str(exc)[:280])
                return False
            GLib.idle_add(on_err)
            return

        thumb_path = self._current_thumb_path
        if data.get("thumbnail"):
            tp = download_thumbnail_cached(data["thumbnail"])
            if tp:
                thumb_path = str(tp)

        GLib.idle_add(self._apply_single_probe, seq, data, thumb_path)

    def _apply_single_probe(self, seq: int, data: dict[str, Any], thumb_path: str) -> bool:
        if seq != self._probe_seq:
            return False
        self._current_probe = data
        self._current_thumb_path = thumb_path
        self._analyze_btn.set_sensitive(True)
        self._analyze_btn.set_label("Analyze")
        self._probe_spinner.stop()
        self._probe_spinner.set_visible(False)
        self._probe_state_lbl.set_label("")

        self._source_pill.set_label(data.get("extractor", "WEB").upper()[:16])
        self._dur_pill.set_label(format_duration(data.get("duration")))
        max_h = data.get("max_height")
        if max_h:
            self._res_pill.set_label(f"UP TO {max_h}p")
            self._res_pill.set_visible(True)
        else:
            self._res_pill.set_visible(False)

        self._media_title.set_label(data.get("title") or "Untitled")
        self._media_uploader.set_label(data.get("uploader") or data.get("webpage_url") or "")

        if thumb_path and load_picture_from_file(self._thumb_pic, thumb_path, max_width=420):
            self._thumb_pic.set_visible(True)
            self._thumb_fallback.set_visible(False)

        self._populate_quality_rows(data.get("qualities") or [])
        self._download_btn.set_sensitive(True)
        self._update_download_summary()
        return False

    def _probe_playlist_worker(self, seq: int, url: str) -> None:
        try:
            data = self.engine.probe_playlist(url)
        except Exception as exc:
            def on_err():
                if seq != self._probe_seq:
                    return False
                self._analyze_btn.set_sensitive(True)
                self._analyze_btn.set_label("Analyze")
                self._show_error(str(exc)[:280])
                return False
            GLib.idle_add(on_err)
            return
        GLib.idle_add(self._apply_playlist_probe, seq, data)

    def _apply_playlist_probe(self, seq: int, data: dict[str, Any]) -> bool:
        if seq != self._probe_seq:
            return False
        self._analyze_btn.set_sensitive(True)
        self._analyze_btn.set_label("Analyze")

        entries = data.get("entries") or []
        if not entries:
            self._show_error("No downloadable items were found in this playlist.")
            return False

        self._current_probe = data
        self._pl_title_lbl.set_label(data.get("title") or "Playlist")
        uploader = data.get("uploader") or ""
        self._pl_sub_lbl.set_label(f"{len(entries)} items" + (f" · {uploader}" if uploader else ""))
        pl_folder = Path(self._custom_out_dir or self.settings.download_dir) / sanitize_filename(data.get("title") or "Playlist", "Playlist", max_len=64)
        self._pl_folder_lbl.set_label(f"Saves to: {pl_folder}")

        while child := self._pl_items_box.get_first_child():
            self._pl_items_box.remove(child)
        self._playlist_checks.clear()

        existing_stems = set()
        if self.settings.skip_existing_playlist and pl_folder.is_dir():
            existing_stems = {p.stem.lower() for p in pl_folder.iterdir() if p.is_file()}

        for item in entries:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.set_margin_start(4)
            row.set_margin_end(4)
            row.set_margin_top(2)
            row.set_margin_bottom(2)
            chk = Gtk.CheckButton()
            already = item["title"].lower()[:30] in " ".join(existing_stems) if existing_stems else False
            chk.set_active(not already)
            chk.connect("toggled", lambda _: self._update_playlist_count())
            idx_lbl = Gtk.Label(label=f"{item['index']:02d}")
            idx_lbl.add_css_class("df-mono")
            idx_lbl.add_css_class("dim-label")
            idx_lbl.set_width_chars(3)
            t_lbl = Gtk.Label(label=item["title"], xalign=0, hexpand=True)
            t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            dur_lbl = Gtk.Label(label=format_duration(item.get("duration")))
            dur_lbl.add_css_class("df-mono")
            dur_lbl.add_css_class("df-meta")
            row.append(chk)
            row.append(idx_lbl)
            row.append(t_lbl)
            if already:
                saved_pill = Gtk.Label(label="Saved")
                saved_pill.add_css_class("df-pill-ok")
                row.append(saved_pill)
            row.append(dur_lbl)
            self._pl_items_box.append(row)
            self._playlist_checks.append((chk, item))

        self._update_playlist_count()
        self._playlist_card.set_visible(True)
        return False

    def _set_all_playlist(self, active: bool) -> None:
        for chk, _ in self._playlist_checks:
            chk.set_active(active)
        self._update_playlist_count()

    def _update_playlist_count(self) -> None:
        selected = sum(1 for chk, _ in self._playlist_checks if chk.get_active())
        total = len(self._playlist_checks)
        self._pl_count_lbl.set_label(f"{selected} / {total} selected")
        self._pl_download_btn.set_sensitive(selected > 0)
        self._pl_download_btn.set_label(f"Queue {selected} Item{'s' if selected != 1 else ''}")

    # ── Quality Cards ──────────────────────────────────────────────────

    def _clear_quality_rows(self) -> None:
        self._quality_buttons.clear()
        self._selected_quality = None
        while child := self._quality_flow.get_first_child():
            self._quality_flow.remove(child)

    def _populate_quality_rows(self, qualities: list[dict[str, Any]]) -> None:
        self._clear_quality_rows()
        # Keep video tiers in the Video grid
        video_qs = [q for q in qualities if q.get("download_type") == "video"]
        if not video_qs:
            return

        group_head: Gtk.ToggleButton | None = None
        preferred_idx = 0
        # Default to 1080p if available (best universal balance), else highest
        for i, q in enumerate(video_qs):
            if q.get("id") == "1080":
                preferred_idx = i
                break

        for i, q in enumerate(video_qs):
            btn = Gtk.ToggleButton()
            btn.add_css_class("df-quality-row")
            if group_head is None:
                group_head = btn
            else:
                btn.set_group(group_head)

            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            top_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            tag_lbl = Gtk.Label(label=q.get("tag", "HD"), xalign=0)
            tag_lbl.add_css_class("heading")
            top_line.append(tag_lbl)
            if q.get("fps"):
                fps_lbl = Gtk.Label(label=f"{q['fps']}fps")
                fps_lbl.add_css_class("df-pill-accent")
                top_line.append(fps_lbl)
            left.append(top_line)

            sub_parts = [q.get("label", "")]
            if q.get("codec"):
                sub_parts.append(q["codec"])
            fmt_label = q.get("format", "mp4").upper()
            sub_parts.append(fmt_label if fmt_label != "ANY" else "ORIG")
            sub_lbl = Gtk.Label(label=" · ".join(p for p in sub_parts if p), xalign=0)
            sub_lbl.add_css_class("caption")
            sub_lbl.add_css_class("dim-label")
            left.append(sub_lbl)

            size_lbl = Gtk.Label(label=q.get("size", ""), valign=Gtk.Align.CENTER)
            size_lbl.add_css_class("df-mono")
            size_lbl.add_css_class("df-meta")

            box.append(left)
            box.append(size_lbl)
            btn.set_child(box)
            btn.connect("toggled", self._on_quality_toggled, q)
            self._quality_flow.append(btn)
            self._quality_buttons.append((btn, q))

        self._quality_buttons[preferred_idx][0].set_active(True)

    def _on_quality_toggled(self, btn: Gtk.ToggleButton, q: dict[str, Any]) -> None:
        if btn.get_active():
            btn.add_css_class("selected")
            self._selected_quality = q
            self._update_download_summary()
        else:
            btn.remove_css_class("selected")

    def _set_mode(self, mode: str) -> None:
        self._mode = mode
        self._mode_stack.set_visible_child_name(mode)
        self._update_download_summary()

    def _on_audio_fmt_changed(self, dd: Gtk.DropDown, _param) -> None:
        idx = dd.get_selected()
        if idx >= len(AUDIO_PRESETS):
            return
        preset = AUDIO_PRESETS[idx]
        opts = ["Best"] + [f"{b} kbps" for b in preset["bitrates"]]
        self._audio_br_dd.set_model(Gtk.StringList.new(opts))
        self._audio_br_dd.set_selected(0)
        self._audio_tags_dd.set_sensitive(bool(preset["tags"]))
        self._update_download_summary()

    def _update_download_summary(self) -> None:
        if self._mode == "thumbnail":
            self._dl_summary_lbl.set_label("Saves cover artwork as JPG")
        elif self._mode == "audio":
            p = AUDIO_PRESETS[self._audio_fmt_dd.get_selected()]
            self._dl_summary_lbl.set_label(f"Extracts {p['label']} audio")
        elif self._selected_quality:
            q = self._selected_quality
            self._dl_summary_lbl.set_label(
                f"Ready: {q.get('tag', '')} ({q.get('size', 'auto')})"
            )
        else:
            self._dl_summary_lbl.set_label("")

    def _on_pick_override_dir(self, _btn: Gtk.Button) -> None:
        dialog = Gtk.FileDialog(title="Choose Save Folder")
        cur = Path(self._custom_out_dir or self.settings.download_dir).expanduser()
        if cur.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(cur)))

        def on_done(dlg: Gtk.FileDialog, res: Gio.AsyncResult):
            try:
                folder = dlg.select_folder_finish(res)
                if folder and folder.get_path():
                    self._custom_out_dir = folder.get_path()
                    self._save_dir_lbl.set_label(self._custom_out_dir)
            except Exception:
                pass

        dialog.select_folder(self.get_root(), None, on_done)

    # ── Enqueue Downloads ──────────────────────────────────────────────

    def _parse_clip_inputs(self) -> tuple[int | None, int | None] | None:
        s_raw = self._clip_start_entry.get_text().strip()
        e_raw = self._clip_end_entry.get_text().strip()
        c_start = parse_clip_seconds(s_raw) if s_raw else None
        c_end = parse_clip_seconds(e_raw) if e_raw else None
        if s_raw and c_start is None:
            self._show_error("Invalid clip start time. Use seconds (90) or mm:ss (1:30).")
            return None
        if e_raw and c_end is None:
            self._show_error("Invalid clip end time. Use seconds (180) or mm:ss (3:00).")
            return None
        if c_start is not None and c_end is not None and c_end <= c_start:
            self._show_error("Clip end time must be greater than start time.")
            return None
        return (c_start, c_end)

    def _on_download_single(self, _btn: Gtk.Button) -> None:
        if not self._current_probe:
            return
        clip = self._parse_clip_inputs()
        if clip is None:
            return
        c_start, c_end = clip
        self._error_box.set_visible(False)

        out_dir = self._custom_out_dir or self.settings.download_dir
        probe = self._current_probe

        if self._mode == "thumbnail":
            job = DownloadJob(
                id=uuid.uuid4().hex[:12],
                url=probe.get("webpage_url") or self._current_url,
                title=probe.get("title") or "Thumbnail",
                uploader=probe.get("uploader") or "",
                thumbnail_url=probe.get("thumbnail") or "",
                thumbnail_path=self._current_thumb_path,
                download_type="thumbnail",
                format="jpg",
                quality="best",
                output_dir=out_dir,
            )
        elif self._mode == "audio":
            preset = AUDIO_PRESETS[self._audio_fmt_dd.get_selected()]
            br_idx = self._audio_br_dd.get_selected()
            br_val = "best" if br_idx == 0 or not preset["bitrates"] else preset["bitrates"][br_idx - 1]
            tag_mode = AUDIO_TAG_MODES[self._audio_tags_dd.get_selected()][0]
            job = DownloadJob(
                id=uuid.uuid4().hex[:12],
                url=probe.get("webpage_url") or self._current_url,
                title=probe.get("title") or "Audio",
                uploader=probe.get("uploader") or "",
                thumbnail_url=probe.get("thumbnail") or "",
                thumbnail_path=self._current_thumb_path,
                download_type="audio",
                format=preset["id"],
                quality=br_val,
                audio_tags=tag_mode,
                output_dir=out_dir,
                clip_start=c_start,
                clip_end=c_end,
            )
        else:
            q = self._selected_quality or {"quality": "best", "format": self.settings.default_format, "format_id": None, "size": ""}
            chosen_container = VIDEO_CONTAINERS[self._container_dd.get_selected()][0]
            chosen_codec = VIDEO_CODECS[self._codec_dd.get_selected()][0]
            # Honor WEBM native tier when user left container at default MP4 and resolution > 1080p
            final_fmt = chosen_container
            if q.get("quality") in ("1440", "2160") and q.get("format") == "webm" and chosen_container == "mp4" and chosen_codec == "auto":
                final_fmt = "webm"
            job = DownloadJob(
                id=uuid.uuid4().hex[:12],
                url=probe.get("webpage_url") or self._current_url,
                title=probe.get("title") or "Video",
                uploader=probe.get("uploader") or "",
                thumbnail_url=probe.get("thumbnail") or "",
                thumbnail_path=self._current_thumb_path,
                download_type="video",
                format=final_fmt,
                quality=str(q.get("quality") or "best"),
                codec=chosen_codec,
                format_id=q.get("format_id") if final_fmt == q.get("format") else None,
                output_dir=out_dir,
                clip_start=c_start,
                clip_end=c_end,
                size_hint=str(q.get("size") or ""),
            )

        self.engine.enqueue(job)
        self.on_toast(f"Added “{job.title[:40]}” to queue")
        self.on_goto_queue()

    def _on_download_playlist(self, _btn: Gtk.Button) -> None:
        if not self._current_probe or self._current_probe.get("kind") != "playlist":
            return
        pl_title = self._current_probe.get("title") or "Playlist"
        out_dir = self._custom_out_dir or self.settings.download_dir
        sel_idx = self._pl_quality_dd.get_selected()
        presets = [
            ("video", "mp4", "1080"),
            ("video", "mp4", "720"),
            ("video", "mp4", "480"),
            ("video", "mp4", "360"),
            ("audio", "mp3", "320"),
        ]
        dtype, fmt, qual = presets[min(sel_idx, len(presets) - 1)]

        jobs: list[DownloadJob] = []
        for chk, item in self._playlist_checks:
            if not chk.get_active():
                continue
            jobs.append(DownloadJob(
                id=uuid.uuid4().hex[:12],
                url=item["url"],
                title=item["title"],
                uploader=item.get("uploader") or "",
                download_type=dtype,
                format=fmt,
                quality=qual,
                audio_tags=self.settings.default_audio_tags if dtype == "audio" else "none",
                output_dir=out_dir,
                playlist_name=pl_title,
            ))

        if not jobs:
            return
        self.engine.enqueue_many(jobs)
        self.on_toast(f"Queued {len(jobs)} items from “{pl_title[:36]}”")
        self.on_goto_queue()

    def _show_error(self, message: str) -> None:
        self._error_lbl.set_label(message)
        self._error_box.set_visible(True)

    # ── Evidence Mode Capture (runs off GTK main thread) ───────────────

    def set_goto_cases_callback(self, cb: Callable[[], None]) -> None:
        self._on_goto_cases = cb

    def _on_ev_toggle(self, btn: Gtk.ToggleButton) -> None:
        on = btn.get_active()
        self._analyze_btn.set_label("Capture Evidence" if on else "Analyze")
        self._ev_hint_lbl.set_label(
            "Raw capture (no merge/remux) → SHA-256 manifest → SSH sign" if on else "Normal download mode"
        )
        if on:
            self._result_card.set_visible(False)
            self._playlist_card.set_visible(False)
            self._pl_hint_box.set_visible(False)

    def _on_ev_cancel(self, _btn: Gtk.Button) -> None:
        if self._ev_cancel is not None:
            self._ev_cancel.set()

    def _start_evidence_capture(self) -> None:
        url = self._url_entry.get_text().strip()
        if not is_valid_url(url):
            self._show_error("Please enter a valid http:// or https:// URL for Evidence capture.")
            return
        self._error_box.set_visible(False)
        self._clip_banner.set_visible(False)
        self._ev_cancel = threading.Event()
        cancel_ev = self._ev_cancel
        self._analyze_btn.set_sensitive(False)
        self._analyze_btn.set_label("Capturing…")
        self._ev_cancel_btn.set_visible(True)
        self._ev_status_lbl.set_label("Starting capture…")

        def worker():
            try:
                rec = capture_evidence(
                    self.settings,
                    url,
                    cases_root=DEFAULT_CASES_ROOT,
                    cancel_event=cancel_ev,
                    on_status=lambda msg: GLib.idle_add(self._ev_status_lbl.set_label, msg),
                )
                if rec["status"] != "complete":
                    GLib.idle_add(done, False, f"Incomplete capture ({rec['case_id']}): {rec.get('error', '')}")
                    return
                cdir = Path(rec["case_dir"])
                GLib.idle_add(self._ev_status_lbl.set_label, "Generating report.html…")
                generate_report(cdir)
                GLib.idle_add(self._ev_status_lbl.set_label, "Hashing & sealing manifest…")
                build_manifest(cdir, seal_readonly=True)
                GLib.idle_add(self._ev_status_lbl.set_label, "Signing manifest…")
                priv, _allowed, _sid = ensure_signing_key(DEFAULT_KEY_DIR, DEFAULT_SIGNER_ID)
                sign_manifest(cdir, priv)
                GLib.idle_add(done, True, f"Sealed & signed case {rec['case_id']}")
            except Exception as exc:
                GLib.idle_add(done, False, f"Evidence capture failed: {exc}")

        def done(ok: bool, msg: str):
            self._ev_cancel = None
            self._analyze_btn.set_sensitive(True)
            self._analyze_btn.set_label("Capture Evidence" if self._ev_toggle.get_active() else "Analyze")
            self._ev_cancel_btn.set_visible(False)
            self._ev_status_lbl.set_label("")
            if ok:
                self.on_toast(msg)
                if self._on_goto_cases:
                    self._on_goto_cases()
            else:
                self._show_error(msg)
            return False

        threading.Thread(target=worker, daemon=True).start()
