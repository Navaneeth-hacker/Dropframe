"""Evidence Cases view: list sealed/incomplete captures and verify integrity + SSH signatures off-thread."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk, Pango

from ..config import Settings
from ..evidence import (
    DEFAULT_CASES_ROOT,
    DEFAULT_KEY_DIR,
    DEFAULT_SIGNER_ID,
    export_case_copy,
    list_cases,
    verify_case,
)
from .queue_page import open_path_default, reveal_in_folder


class EvidencePage(Gtk.Box):
    def __init__(self, settings: Settings, on_toast: Callable[[str], None]) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.settings = settings
        self.on_toast = on_toast
        self._cases_root = DEFAULT_CASES_ROOT
        self._allowed_signers = DEFAULT_KEY_DIR / "allowed_signers"
        self._signer_id = DEFAULT_SIGNER_ID

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        top.set_margin_start(24)
        top.set_margin_end(24)
        top.set_margin_top(18)
        top.set_margin_bottom(12)

        tbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        heading = Gtk.Label(label="Evidence Cases", xalign=0)
        heading.add_css_class("title-2")
        self._sub_lbl = Gtk.Label(label=f"Stored in {self._cases_root}", xalign=0)
        self._sub_lbl.add_css_class("df-meta")
        tbox.append(heading)
        tbox.append(self._sub_lbl)
        top.append(tbox)

        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh cases")
        refresh_btn.connect("clicked", lambda _: self.refresh())
        top.append(refresh_btn)
        self.append(top)

        self._stack = Gtk.Stack()
        self._stack.set_vexpand(True)
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        empty = Adw.StatusPage(
            icon_name="security-high-symbolic",
            title="No evidence cases yet",
            description="Enable the Evidence toggle on Fetch to capture raw media with a SHA-256 manifest and SSH signature.",
        )
        self._stack.add_named(empty, "empty")

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        clamp = Adw.Clamp(maximum_size=920, tightening_threshold=640)
        self._list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self._list_box.set_margin_start(24)
        self._list_box.set_margin_end(24)
        self._list_box.set_margin_top(4)
        self._list_box.set_margin_bottom(24)
        clamp.set_child(self._list_box)
        scroll.set_child(clamp)
        self._stack.add_named(scroll, "list")

        self.append(self._stack)
        self.refresh()

    def refresh(self) -> None:
        def worker():
            cases = list_cases(self._cases_root)
            GLib.idle_add(self._render_cases, cases)

        threading.Thread(target=worker, daemon=True).start()

    def _render_cases(self, cases: list[dict]) -> bool:
        while child := self._list_box.get_first_child():
            self._list_box.remove(child)

        if not cases:
            self._stack.set_visible_child_name("empty")
            self._sub_lbl.set_label(f"0 cases in {self._cases_root}")
            return False

        self._stack.set_visible_child_name("list")
        self._sub_lbl.set_label(f"{len(cases)} case{'s' if len(cases) != 1 else ''} in {self._cases_root}")

        for cap in cases:
            self._list_box.append(self._build_case_row(cap))
        return False

    def _build_case_row(self, cap: dict) -> Gtk.Box:
        cdir = Path(cap["case_dir"])
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        row.add_css_class("df-card-tight")

        icon = Gtk.Image.new_from_icon_name(
            "security-high-symbolic" if cap.get("sealed") and cap.get("has_signature")
            else "dialog-warning-symbolic"
        )
        icon.set_pixel_size(28)
        icon.set_valign(Gtk.Align.CENTER)
        icon.set_opacity(0.85)
        row.append(icon)

        mid = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True, valign=Gtk.Align.CENTER)
        top_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        id_lbl = Gtk.Label(label=cap.get("case_id", cdir.name), xalign=0)
        id_lbl.add_css_class("heading")
        id_lbl.add_css_class("df-mono")
        top_line.append(id_lbl)

        st_pill = Gtk.Label()
        if cap.get("status") != "complete":
            st_pill.set_label("Incomplete")
            st_pill.add_css_class("df-pill-err")
        elif cap.get("sealed") and cap.get("has_signature"):
            st_pill.set_label("Sealed & Signed")
            st_pill.add_css_class("df-pill-ok")
        elif cap.get("has_manifest"):
            st_pill.set_label("Unsigned")
            st_pill.add_css_class("df-pill-warn")
        else:
            st_pill.set_label("Unsealed")
            st_pill.add_css_class("df-pill-warn")
        top_line.append(st_pill)
        mid.append(top_line)

        url_lbl = Gtk.Label(label=str(cap.get("url") or ""), xalign=0)
        url_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        url_lbl.add_css_class("df-meta")
        mid.append(url_lbl)

        ts_lbl = Gtk.Label(
            label=f"Captured UTC: {cap.get('started_utc') or 'unknown'}",
            xalign=0,
        )
        ts_lbl.add_css_class("caption")
        ts_lbl.add_css_class("dim-label")
        ts_lbl.add_css_class("df-mono")
        mid.append(ts_lbl)
        row.append(mid)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
        verify_btn = Gtk.Button(label="Verify")
        verify_btn.add_css_class("suggested-action")
        verify_btn.set_sensitive(bool(cap.get("has_manifest")))
        verify_btn.connect("clicked", self._on_verify_clicked, cdir, st_pill)
        actions.append(verify_btn)

        report_btn = Gtk.Button(label="Report")
        report_btn.add_css_class("flat")
        report_btn.set_sensitive(bool(cap.get("has_report")))
        report_btn.connect("clicked", lambda _, p=str(cdir / "report.html"): open_path_default(p))
        actions.append(report_btn)

        export_btn = Gtk.Button(label="Export…")
        export_btn.add_css_class("flat")
        export_btn.connect("clicked", self._on_export_clicked, cdir)
        actions.append(export_btn)

        folder_btn = Gtk.Button(icon_name="folder-open-symbolic", tooltip_text="Open case folder")
        folder_btn.add_css_class("flat")
        folder_btn.add_css_class("circular")
        folder_btn.connect("clicked", lambda _, p=str(cdir): reveal_in_folder(p))
        actions.append(folder_btn)

        row.append(actions)
        return row

    def _on_verify_clicked(self, btn: Gtk.Button, cdir: Path, pill: Gtk.Label) -> None:
        btn.set_sensitive(False)
        btn.set_label("Checking…")

        def worker():
            res = verify_case(cdir, self._allowed_signers, self._signer_id)
            GLib.idle_add(done, res)

        def done(res: dict):
            btn.set_sensitive(True)
            btn.set_label("Verify")
            overall = res["overall"]
            for cls in ("df-pill-ok", "df-pill-warn", "df-pill-err"):
                pill.remove_css_class(cls)
            if overall == "PASS":
                pill.set_label("PASS")
                pill.add_css_class("df-pill-ok")
            elif overall == "BAD SIGNATURE":
                pill.set_label("BAD SIGNATURE")
                pill.add_css_class("df-pill-err")
            else:
                pill.set_label("FAIL")
                pill.add_css_class("df-pill-err")
            self._show_verify_dialog(cdir.name, res)
            return False

        threading.Thread(target=worker, daemon=True).start()

    def _show_verify_dialog(self, case_id: str, res: dict) -> None:
        overall = res["overall"]
        m = res["manifest"]
        s = res["signature"]
        cnt = m.get("counts", {})
        body_lines = [
            f"Signature: {s['status']} — {s['detail']}",
            f"Files: {cnt.get('PASS', 0)} PASS · {cnt.get('MODIFIED', 0)} MODIFIED · "
            f"{cnt.get('MISSING', 0)} MISSING · {cnt.get('ADDED', 0)} ADDED",
        ]
        if m.get("error"):
            body_lines.append(f"Error: {m['error']}")

        dlg = Adw.AlertDialog(
            heading=f"Verify {case_id}: {overall}",
            body="\n".join(body_lines),
        )
        # Detail list (scrollable plain text — zero markup risk!)
        details = [f"[{r['status']}] {r['path']}  ({r['detail']})" for r in m.get("results", [])]
        if details:
            tv = Gtk.TextView(editable=False, cursor_visible=False, monospace=True)
            tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
            tv.get_buffer().set_text("\n".join(details))
            sc = Gtk.ScrolledWindow()
            sc.set_min_content_height(140)
            sc.set_max_content_height(260)
            sc.set_child(tv)
            dlg.set_extra_child(sc)

        dlg.add_response("close", "Close")
        dlg.set_default_response("close")
        dlg.choose(self.get_root(), None, None)

    def _on_export_clicked(self, _btn: Gtk.Button, cdir: Path) -> None:
        dlg = Adw.AlertDialog(
            heading="Export Case Copy",
            body=(
                "Warning: captured .info.json metadata may contain HTTP headers, signed URLs, "
                "and your IP address.\n\n"
                "Export a REDACTED copy (recommended for sharing — labeled as NOT the signed original), "
                "or export an unredacted copy?"
            ),
        )
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("original", "Unredacted Copy")
        dlg.add_response("redacted", "Redacted Copy")
        dlg.set_response_appearance("redacted", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("redacted")

        def on_choice(d: Adw.AlertDialog, res: Gio.AsyncResult):
            try:
                choice = d.choose_finish(res)
            except Exception:
                return
            if choice not in ("redacted", "original"):
                return
            self._pick_export_dest(cdir, redact=(choice == "redacted"))

        dlg.choose(self.get_root(), None, on_choice)

    def _pick_export_dest(self, cdir: Path, *, redact: bool) -> None:
        fd = Gtk.FileDialog(title="Choose Export Destination Folder")

        def on_done(d: Gtk.FileDialog, res: Gio.AsyncResult):
            try:
                folder = d.select_folder_finish(res)
                if not folder or not folder.get_path():
                    return
                dest_parent = Path(folder.get_path())
            except Exception:
                return

            def worker():
                try:
                    out = export_case_copy(cdir, dest_parent, redact=redact)
                    GLib.idle_add(lambda: (self.on_toast(f"Exported to {out.name}"), reveal_in_folder(str(out)), False)[2])
                except Exception as exc:
                    GLib.idle_add(lambda: (self.on_toast(f"Export failed: {exc}"), False)[1])

            threading.Thread(target=worker, daemon=True).start()

        fd.select_folder(self.get_root(), None, on_done)
