"""Queue & Transfers view showing live progress, speed, ETA, and finished jobs."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk, Pango

from ..config import format_eta, format_size, format_speed
from ..engine import DownloadJob, DropframeEngine
from .styles import load_picture_from_file, make_thumbnail_widget


def open_path_default(path_str: str) -> None:
    p = Path(path_str)
    if p.exists():
        Gio.AppInfo.launch_default_for_uri(p.as_uri(), None)


def reveal_in_folder(path_str: str) -> None:
    p = Path(path_str)
    if not p.exists():
        return
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync(
            "org.freedesktop.FileManager1",
            "/org/freedesktop/FileManager1",
            "org.freedesktop.FileManager1",
            "ShowItems",
            GLib.Variant("(ass)", ([p.as_uri()], "")),
            None,
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        return
    except Exception:
        pass
    target = p if p.is_dir() else p.parent
    subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class JobRowWidget(Gtk.Box):
    def __init__(
        self,
        job: DownloadJob,
        engine: DropframeEngine,
        on_toast: Callable[[str], None],
        on_play: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        self.job_id = job.id
        self.engine = engine
        self.on_toast = on_toast
        self._on_play = on_play
        self._thumb_loaded = ""

        self.add_css_class("df-card-tight")
        self.set_valign(Gtk.Align.START)

        overlay, self._pic, self._fallback = make_thumbnail_widget(112, 64, "df-thumb-sm")
        self.append(overlay)

        mid = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        mid.set_hexpand(True)
        mid.set_valign(Gtk.Align.CENTER)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._title_lbl = Gtk.Label(xalign=0)
        self._title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._title_lbl.set_hexpand(True)
        self._title_lbl.add_css_class("heading")
        top.append(self._title_lbl)

        self._status_pill = Gtk.Label()
        self._status_pill.set_valign(Gtk.Align.CENTER)
        top.append(self._status_pill)
        mid.append(top)

        badges = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._fmt_pill = Gtk.Label(label=job.quality_badge())
        self._fmt_pill.add_css_class("df-pill")
        badges.append(self._fmt_pill)

        clip_txt = job.clip_badge()
        if clip_txt:
            clip_lbl = Gtk.Label(label=f"Clip {clip_txt}")
            clip_lbl.add_css_class("df-pill-accent")
            badges.append(clip_lbl)

        if job.playlist_name:
            pl_lbl = Gtk.Label(label=job.playlist_name)
            pl_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            pl_lbl.set_max_width_chars(24)
            pl_lbl.add_css_class("df-pill")
            badges.append(pl_lbl)

        self._metrics_lbl = Gtk.Label(xalign=1)
        self._metrics_lbl.set_hexpand(True)
        self._metrics_lbl.add_css_class("df-mono")
        self._metrics_lbl.add_css_class("df-meta")
        badges.append(self._metrics_lbl)
        mid.append(badges)

        self._progress = Gtk.ProgressBar()
        self._progress.add_css_class("df-progress")
        mid.append(self._progress)

        self._error_lbl = Gtk.Label(xalign=0, wrap=True)
        self._error_lbl.add_css_class("caption")
        self._error_lbl.add_css_class("error")
        self._error_lbl.set_visible(False)
        mid.append(self._error_lbl)

        self.append(mid)

        # Action buttons
        self._actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._actions.set_valign(Gtk.Align.CENTER)

        self._open_btn = Gtk.Button(icon_name="media-playback-start-symbolic", tooltip_text="Open file")
        self._open_btn.add_css_class("flat")
        self._open_btn.add_css_class("circular")
        self._open_btn.connect("clicked", lambda _: self._open_file())

        self._folder_btn = Gtk.Button(icon_name="folder-open-symbolic", tooltip_text="Show in folder")
        self._folder_btn.add_css_class("flat")
        self._folder_btn.add_css_class("circular")
        self._folder_btn.connect("clicked", lambda _: self._show_folder())

        self._cancel_btn = Gtk.Button(icon_name="process-stop-symbolic", tooltip_text="Cancel")
        self._cancel_btn.add_css_class("flat")
        self._cancel_btn.add_css_class("circular")
        self._cancel_btn.connect("clicked", lambda _: self.engine.cancel_job(self.job_id))

        self._retry_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Retry")
        self._retry_btn.add_css_class("flat")
        self._retry_btn.add_css_class("circular")
        self._retry_btn.connect("clicked", lambda _: self.engine.retry_job(self.job_id))

        self._remove_btn = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Remove from queue")
        self._remove_btn.add_css_class("flat")
        self._remove_btn.add_css_class("circular")
        self._remove_btn.connect("clicked", lambda _: self.engine.remove_job(self.job_id))

        for b in (self._open_btn, self._folder_btn, self._cancel_btn, self._retry_btn, self._remove_btn):
            self._actions.append(b)
        self.append(self._actions)

        self.update_from_job(job)

    def _get_job(self) -> DownloadJob | None:
        return next((j for j in self.engine.jobs if j.id == self.job_id), None)

    def _open_file(self) -> None:
        j = self._get_job()
        if j and j.output_path and Path(j.output_path).exists():
            if self._on_play:
                self._on_play(j.output_path)
            else:
                open_path_default(j.output_path)
        else:
            self.on_toast("File was moved or deleted.")

    def _show_folder(self) -> None:
        j = self._get_job()
        if j and j.output_path and Path(j.output_path).exists():
            reveal_in_folder(j.output_path)
        elif j and j.output_dir and Path(j.output_dir).exists():
            reveal_in_folder(j.output_dir)

    def update_from_job(self, job: DownloadJob) -> None:
        self._title_lbl.set_label(job.title)
        self._fmt_pill.set_label(job.quality_badge())

        if job.thumbnail_path and job.thumbnail_path != self._thumb_loaded:
            if load_picture_from_file(self._pic, job.thumbnail_path, max_width=240):
                self._pic.set_visible(True)
                self._fallback.set_visible(False)
                self._thumb_loaded = job.thumbnail_path
        elif not job.thumbnail_path:
            icon = "audio-x-generic-symbolic" if job.download_type == "audio" else (
                "image-x-generic-symbolic" if job.download_type == "thumbnail" else "video-x-generic-symbolic"
            )
            self._fallback.set_from_icon_name(icon)

        # Status pill style
        for cls in ("df-pill", "df-pill-accent", "df-pill-ok", "df-pill-warn", "df-pill-err"):
            self._status_pill.remove_css_class(cls)
        self._progress.remove_css_class("df-progress-done")
        self._progress.remove_css_class("df-progress-err")

        st = job.status
        if st == "queued":
            self._status_pill.set_label("Queued")
            self._status_pill.add_css_class("df-pill")
            self._progress.set_fraction(0.0)
        elif st == "downloading":
            self._status_pill.set_label(f"{job.percent:.0f}%")
            self._status_pill.add_css_class("df-pill-accent")
            self._progress.set_fraction(max(0.0, min(1.0, job.percent / 100.0)))
        elif st == "merging":
            self._status_pill.set_label("Merging…")
            self._status_pill.add_css_class("df-pill-warn")
            self._progress.pulse()
        elif st == "converting":
            self._status_pill.set_label("H.264…")
            self._status_pill.add_css_class("df-pill-warn")
            self._progress.pulse()
        elif st == "done":
            self._status_pill.set_label("Saved")
            self._status_pill.add_css_class("df-pill-ok")
            self._progress.add_css_class("df-progress-done")
            self._progress.set_fraction(1.0)
        elif st == "failed":
            self._status_pill.set_label("Failed")
            self._status_pill.add_css_class("df-pill-err")
            self._progress.add_css_class("df-progress-err")
            self._progress.set_fraction(max(0.05, job.percent / 100.0))
        else:
            self._status_pill.set_label("Cancelled")
            self._status_pill.add_css_class("df-pill")
            self._progress.set_fraction(max(0.0, job.percent / 100.0))

        # Metrics string
        parts: list[str] = []
        if st == "downloading":
            if job.downloaded_bytes is not None and job.total_bytes:
                parts.append(f"{format_size(job.downloaded_bytes)} / {format_size(job.total_bytes)}")
            elif job.downloaded_bytes is not None:
                parts.append(format_size(job.downloaded_bytes))
            spd = format_speed(job.speed_bps)
            if spd:
                parts.append(spd)
            eta = format_eta(job.eta_sec)
            if eta:
                parts.append(eta)
        elif st == "done":
            if job.total_bytes:
                parts.append(format_size(job.total_bytes))
        elif st == "queued" and job.size_hint:
            parts.append(job.size_hint)
        elif st == "merging":
            parts.append("Finalizing container")
        elif st == "converting":
            parts.append("Encoding universal MP4")
        self._metrics_lbl.set_label(" · ".join(parts))

        if st == "failed" and job.error:
            self._error_lbl.set_label(job.error.splitlines()[-1][:220])
            self._error_lbl.set_visible(True)
        else:
            self._error_lbl.set_visible(False)

        is_active = st in ("queued", "downloading", "merging", "converting")
        self._open_btn.set_visible(st == "done")
        self._folder_btn.set_visible(st == "done")
        self._cancel_btn.set_visible(is_active)
        self._retry_btn.set_visible(st in ("failed", "cancelled"))
        self._remove_btn.set_visible(not is_active)


class QueuePage(Gtk.Box):
    def __init__(
        self,
        engine: DropframeEngine,
        on_toast: Callable[[str], None],
        on_play: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.engine = engine
        self.on_toast = on_toast
        self._on_play = on_play
        self._row_map: dict[str, JobRowWidget] = {}

        # Header bar strip
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        top.set_margin_start(24)
        top.set_margin_end(24)
        top.set_margin_top(18)
        top.set_margin_bottom(12)

        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title_box.set_hexpand(True)
        heading = Gtk.Label(label="Transfers", xalign=0)
        heading.add_css_class("title-2")
        self._summary_lbl = Gtk.Label(label="No active downloads", xalign=0)
        self._summary_lbl.add_css_class("df-meta")
        title_box.append(heading)
        title_box.append(self._summary_lbl)
        top.append(title_box)

        self._cancel_all_btn = Gtk.Button(label="Cancel All")
        self._cancel_all_btn.add_css_class("flat")
        self._cancel_all_btn.connect("clicked", lambda _: self.engine.cancel_all())
        top.append(self._cancel_all_btn)

        self._clear_btn = Gtk.Button(label="Clear Finished")
        self._clear_btn.connect("clicked", lambda _: self.engine.clear_finished())
        top.append(self._clear_btn)
        self.append(top)

        self._stack = Gtk.Stack()
        self._stack.set_vexpand(True)
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        empty = Adw.StatusPage(
            icon_name="folder-download-symbolic",
            title="Your queue is clear",
            description="Paste a link on the Fetch tab to start downloading videos, playlists, or audio.",
        )
        self._stack.add_named(empty, "empty")

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        clamp = Adw.Clamp(maximum_size=900, tightening_threshold=640)
        self._list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self._list_box.set_margin_start(24)
        self._list_box.set_margin_end(24)
        self._list_box.set_margin_top(6)
        self._list_box.set_margin_bottom(24)
        clamp.set_child(self._list_box)
        scroll.set_child(clamp)
        self._stack.add_named(scroll, "list")

        self.append(self._stack)
        self.refresh_all()

    def refresh_all(self) -> None:
        jobs = list(self.engine.jobs)
        if not jobs:
            self._row_map.clear()
            while child := self._list_box.get_first_child():
                self._list_box.remove(child)
            self._stack.set_visible_child_name("empty")
            self._summary_lbl.set_label("No transfers yet")
            self._cancel_all_btn.set_sensitive(False)
            self._clear_btn.set_sensitive(False)
            return

        self._stack.set_visible_child_name("list")
        current_ids = {j.id for j in jobs}

        # Remove stale widgets
        for jid in list(self._row_map.keys()):
            if jid not in current_ids:
                w = self._row_map.pop(jid)
                self._list_box.remove(w)

        # Ensure order & create missing rows
        prev: Gtk.Widget | None = None
        for job in jobs:
            row = self._row_map.get(job.id)
            if row is None:
                row = JobRowWidget(job, self.engine, self.on_toast, self._on_play)
                self._row_map[job.id] = row
                self._list_box.insert_child_after(row, prev)
            else:
                row.update_from_job(job)
                if prev is None and self._list_box.get_first_child() != row:
                    self._list_box.reorder_child_after(row, None)
            prev = row

        self._update_summary(jobs)

    def refresh_job(self, job: DownloadJob) -> None:
        row = self._row_map.get(job.id)
        if row is None:
            self.refresh_all()
            return
        row.update_from_job(job)
        self._update_summary(list(self.engine.jobs))

    def _update_summary(self, jobs: list[DownloadJob]) -> None:
        active = sum(1 for j in jobs if j.status in ("queued", "downloading", "merging", "converting"))
        done = sum(1 for j in jobs if j.status == "done")
        failed = sum(1 for j in jobs if j.status == "failed")
        parts = []
        if active:
            parts.append(f"{active} active")
        if done:
            parts.append(f"{done} saved")
        if failed:
            parts.append(f"{failed} failed")
        self._summary_lbl.set_label(" · ".join(parts) if parts else "Idle")
        self._cancel_all_btn.set_sensitive(active > 0)
        self._clear_btn.set_sensitive(any(j.status in ("done", "failed", "cancelled") for j in jobs))
