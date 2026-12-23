"""Library view: browse, search, sort, play, and manage downloaded media files."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from ..config import ALL_MEDIA_EXTS, AUDIO_EXTS, IMAGE_EXTS, Settings, VIDEO_EXTS, format_duration, format_size
from ..evidence import is_path_inside_case_dir
from ..media_tools import get_local_media_thumbnail, probe_media_file
from .queue_page import open_path_default, reveal_in_folder
from .styles import load_picture_from_file, make_thumbnail_widget


class LibraryPage(Gtk.Box):
    def __init__(
        self,
        settings: Settings,
        on_toast: Callable[[str], None],
        on_play: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.settings = settings
        self.on_toast = on_toast
        self._on_play = on_play
        self._all_items: list[dict[str, Any]] = []
        self._filter_kind = "all"
        self._scan_seq = 0

        # Header & controls
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        head.set_margin_start(24)
        head.set_margin_end(24)
        head.set_margin_top(18)
        head.set_margin_bottom(10)

        tbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        heading = Gtk.Label(label="Library", xalign=0)
        heading.add_css_class("title-2")
        self._sub_lbl = Gtk.Label(label="", xalign=0)
        self._sub_lbl.add_css_class("df-meta")
        tbox.append(heading)
        tbox.append(self._sub_lbl)
        head.append(tbox)

        open_dir_btn = Gtk.Button()
        open_dir_btn.set_child(self._icon_label("folder-open-symbolic", "Open Folder"))
        open_dir_btn.connect("clicked", lambda _: self._open_download_dir())
        head.append(open_dir_btn)

        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Rescan folder")
        refresh_btn.connect("clicked", lambda _: self.refresh())
        head.append(refresh_btn)
        self.append(head)

        # Search + filter + sort bar
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        bar.set_margin_start(24)
        bar.set_margin_end(24)
        bar.set_margin_bottom(12)

        self._search_entry = Gtk.SearchEntry(placeholder_text="Search saved files…")
        self._search_entry.set_hexpand(True)
        self._search_entry.connect("search-changed", lambda _: self._render_filtered())
        bar.append(self._search_entry)

        self._filter_all = Gtk.ToggleButton(label="All")
        self._filter_vid = Gtk.ToggleButton(label="Video")
        self._filter_aud = Gtk.ToggleButton(label="Audio")
        self._filter_img = Gtk.ToggleButton(label="Images")
        for b, kind in (
            (self._filter_all, "all"),
            (self._filter_vid, "video"),
            (self._filter_aud, "audio"),
            (self._filter_img, "image"),
        ):
            if b is not self._filter_all:
                b.set_group(self._filter_all)
            b.add_css_class("df-filter-chip")
            b.connect("toggled", lambda btn, k=kind: self._set_filter(k) if btn.get_active() else None)
            bar.append(b)

        self._sort_dd = Gtk.DropDown.new_from_strings(["Newest", "Oldest", "Name", "Largest"])
        self._sort_dd.connect("notify::selected", lambda *_: self._render_filtered())
        bar.append(self._sort_dd)
        self.append(bar)

        self._stack = Gtk.Stack()
        self._stack.set_vexpand(True)
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        empty = Adw.StatusPage(
            icon_name="folder-videos-symbolic",
            title="Nothing saved yet",
            description="Completed downloads in your folder will appear here automatically.",
        )
        self._stack.add_named(empty, "empty")

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        clamp = Adw.Clamp(maximum_size=940, tightening_threshold=640)
        self._list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._list_box.set_margin_start(24)
        self._list_box.set_margin_end(24)
        self._list_box.set_margin_top(4)
        self._list_box.set_margin_bottom(24)
        clamp.set_child(self._list_box)
        scroll.set_child(clamp)
        self._stack.add_named(scroll, "list")

        self.append(self._stack)
        self._filter_all.set_active(True)

    @staticmethod
    def _icon_label(icon_name: str, text: str) -> Gtk.Box:
        b = Gtk.Box(spacing=6)
        b.append(Gtk.Image.new_from_icon_name(icon_name))
        b.append(Gtk.Label(label=text))
        return b

    def _open_download_dir(self) -> None:
        dl = Path(self.settings.download_dir).expanduser()
        dl.mkdir(parents=True, exist_ok=True)
        open_path_default(str(dl))

    def _set_filter(self, kind: str) -> None:
        self._filter_kind = kind
        self._render_filtered()

    def refresh(self) -> None:
        self._scan_seq += 1
        seq = self._scan_seq
        root_dir = Path(self.settings.download_dir).expanduser()

        def worker():
            items: list[dict[str, Any]] = []
            if root_dir.is_dir():
                for p in root_dir.rglob("*"):
                    if not p.is_file() or p.name.startswith("."):
                        continue
                    ext = p.suffix.lower()
                    if ext not in ALL_MEDIA_EXTS:
                        continue
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    if st.st_size == 0:
                        continue
                    kind = "video" if ext in VIDEO_EXTS else ("audio" if ext in AUDIO_EXTS else "image")
                    rel_parent = p.parent.relative_to(root_dir)
                    folder_label = str(rel_parent) if str(rel_parent) != "." else ""
                    items.append({
                        "path": p,
                        "name": p.name,
                        "stem": p.stem,
                        "ext": ext.lstrip(".").upper(),
                        "kind": kind,
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                        "folder": folder_label,
                    })
            GLib.idle_add(self._apply_scan, seq, items)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_scan(self, seq: int, items: list[dict[str, Any]]) -> bool:
        if seq != self._scan_seq:
            return False
        self._all_items = items
        total_bytes = sum(i["size"] for i in items)
        self._sub_lbl.set_label(
            f"{len(items)} file{'s' if len(items) != 1 else ''} · {format_size(total_bytes) or '0 B'} in {self.settings.download_dir}"
        )
        self._render_filtered()
        return False

    def _render_filtered(self) -> None:
        query = self._search_entry.get_text().strip().lower()
        items = [
            i for i in self._all_items
            if (self._filter_kind == "all" or i["kind"] == self._filter_kind)
            and (not query or query in i["name"].lower() or query in i["folder"].lower())
        ]

        sort_idx = self._sort_dd.get_selected()
        if sort_idx == 0:
            items.sort(key=lambda i: i["mtime"], reverse=True)
        elif sort_idx == 1:
            items.sort(key=lambda i: i["mtime"])
        elif sort_idx == 2:
            items.sort(key=lambda i: i["name"].lower())
        elif sort_idx == 3:
            items.sort(key=lambda i: i["size"], reverse=True)

        while child := self._list_box.get_first_child():
            self._list_box.remove(child)

        if not items:
            self._stack.set_visible_child_name("empty")
            return

        self._stack.set_visible_child_name("list")
        seq = self._scan_seq

        for item in items[:150]:
            row = self._build_item_row(item, seq)
            self._list_box.append(row)

    def _build_item_row(self, item: dict[str, Any], seq: int) -> Gtk.Box:
        p: Path = item["path"]
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        row.add_css_class("df-card-tight")

        overlay, pic, fallback = make_thumbnail_widget(104, 60, "df-thumb-sm")
        icon_name = (
            "audio-x-generic-symbolic" if item["kind"] == "audio"
            else "image-x-generic-symbolic" if item["kind"] == "image"
            else "video-x-generic-symbolic"
        )
        fallback.set_from_icon_name(icon_name)
        row.append(overlay)

        mid = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True, valign=Gtk.Align.CENTER)
        title = Gtk.Label(label=item["stem"], xalign=0)
        title.set_ellipsize(Pango.EllipsizeMode.END)
        title.add_css_class("heading")
        mid.append(title)

        meta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        ext_pill = Gtk.Label(label=item["ext"])
        ext_pill.add_css_class("df-pill")
        meta_row.append(ext_pill)
        if item["folder"]:
            fld_pill = Gtk.Label(label=item["folder"])
            fld_pill.add_css_class("df-pill-accent")
            fld_pill.set_ellipsize(Pango.EllipsizeMode.END)
            fld_pill.set_max_width_chars(22)
            meta_row.append(fld_pill)

        dt_str = datetime.fromtimestamp(item["mtime"]).strftime("%b %d, %Y")
        meta_lbl = Gtk.Label(label=f"{format_size(item['size'])} · {dt_str}", xalign=0)
        meta_lbl.add_css_class("df-mono")
        meta_lbl.add_css_class("df-meta")
        meta_row.append(meta_lbl)
        mid.append(meta_row)
        row.append(mid)

        # Actions
        play_btn = Gtk.Button(icon_name="media-playback-start-symbolic", tooltip_text="Play in VLC Player")
        play_btn.add_css_class("flat")
        play_btn.add_css_class("circular")
        play_btn.connect("clicked", lambda _, path=str(p): (self._on_play(path) if self._on_play else open_path_default(path)))

        folder_btn = Gtk.Button(icon_name="folder-open-symbolic", tooltip_text="Show in folder")
        folder_btn.add_css_class("flat")
        folder_btn.add_css_class("circular")
        folder_btn.connect("clicked", lambda _, path=str(p): reveal_in_folder(path))

        copy_btn = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy file path")
        copy_btn.add_css_class("flat")
        copy_btn.add_css_class("circular")
        copy_btn.connect("clicked", lambda _, path=str(p): self._copy_path(path))

        del_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Move to Trash")
        del_btn.add_css_class("flat")
        del_btn.add_css_class("circular")
        del_btn.connect("clicked", lambda _, path=p: self._confirm_trash(path))

        for b in (play_btn, folder_btn, copy_btn, del_btn):
            b.set_valign(Gtk.Align.CENTER)
            row.append(b)

        # Async thumbnail + ffprobe resolution/duration
        def load_extras():
            thumb_file: Path | None = None
            if item["kind"] == "image":
                thumb_file = p
            else:
                thumb_file = get_local_media_thumbnail(self.settings.resolved_ffmpeg(), p)
            extra_txt = ""
            if item["kind"] in ("video", "audio"):
                info = probe_media_file(self.settings.resolved_ffprobe(), p)
                bits = []
                if info.get("height"):
                    bits.append(f"{info['height']}p")
                if info.get("duration"):
                    bits.append(format_duration(info["duration"]))
                extra_txt = " · ".join(bits)

            def apply():
                if seq != self._scan_seq:
                    return False
                if thumb_file and load_picture_from_file(pic, thumb_file, max_width=220):
                    pic.set_visible(True)
                    fallback.set_visible(False)
                if extra_txt:
                    meta_lbl.set_label(f"{extra_txt} · {format_size(item['size'])} · {dt_str}")
                return False

            GLib.idle_add(apply)

        threading.Thread(target=load_extras, daemon=True).start()
        return row

    def _copy_path(self, path_str: str) -> None:
        display = Gdk.Display.get_default()
        if display:
            display.get_clipboard().set(path_str)
            self.on_toast("Copied file path to clipboard")

    def _confirm_trash(self, file_path: Path) -> None:
        if is_path_inside_case_dir(file_path):
            self.on_toast("Protected: Evidence case files cannot be trashed from Library.")
            return
        dlg = Adw.AlertDialog(
            heading="Move file to Trash?",
            body=f"“{file_path.name}” will be moved to your system Trash.",
        )
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("trash", "Move to Trash")
        dlg.set_response_appearance("trash", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def on_resp(d: Adw.AlertDialog, res: Gio.AsyncResult):
            try:
                choice = d.choose_finish(res)
            except Exception:
                return
            if choice == "trash":
                try:
                    Gio.File.new_for_path(str(file_path)).trash(None)
                    self.on_toast("Moved to Trash")
                    self.refresh()
                except Exception as exc:
                    self.on_toast(f"Could not remove file: {exc}")

        dlg.choose(self.get_root(), None, on_resp)
