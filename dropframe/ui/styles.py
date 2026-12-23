"""Custom GTK4 / Libadwaita styling and visual helper utilities for Dropframe."""

from __future__ import annotations

from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")

from gi.repository import Gdk, GdkPixbuf, Gtk

APP_CSS = """
/* ── Brand & Accent Palette ─────────────────────────────────── */
@define-color df_accent #14b8a6;
@define-color df_accent_dark #0d9488;
@define-color df_accent_glow rgba(20, 184, 166, 0.22);
@define-color df_accent_soft rgba(20, 184, 166, 0.14);

.df-brand-title {
    font-weight: 800;
    letter-spacing: -0.02em;
}

.df-hero-title {
    font-size: 28px;
    font-weight: 800;
    letter-spacing: -0.03em;
}

.df-hero-sub {
    font-size: 14px;
    opacity: 0.72;
}

/* ── URL Input Bar ──────────────────────────────────────────── */
.df-url-card {
    background-color: alpha(@card_bg_color, 0.96);
    border: 1.5px solid alpha(@borders, 0.9);
    border-radius: 16px;
    padding: 6px 8px 6px 14px;
    transition: border-color 160ms ease, box-shadow 160ms ease;
}

.df-url-card:focus-within {
    border-color: @df_accent;
    box-shadow: 0 0 0 3px @df_accent_glow;
}

.df-url-entry {
    background: transparent;
    border: none;
    box-shadow: none;
    font-size: 14.5px;
    min-height: 38px;
}

.df-url-entry:focus {
    outline: none;
    box-shadow: none;
}

/* ── Primary Teal Action Buttons ────────────────────────────── */
.df-cta {
    background: linear-gradient(135deg, #14b8a6 0%, #0284c7 100%);
    color: #ffffff;
    font-weight: 700;
    border-radius: 11px;
    border: none;
    padding: 8px 18px;
    box-shadow: 0 2px 8px rgba(2, 132, 199, 0.25);
    transition: filter 140ms ease, transform 100ms ease;
}

.df-cta:hover {
    filter: brightness(1.08);
}

.df-cta:active {
    transform: scale(0.98);
}

.df-cta:disabled {
    opacity: 0.45;
    box-shadow: none;
}

.df-cta-large {
    padding: 12px 24px;
    font-size: 14.5px;
    border-radius: 12px;
}

/* ── Cards & Sections ───────────────────────────────────────── */
.df-card {
    background-color: @card_bg_color;
    border: 1px solid alpha(@borders, 0.72);
    border-radius: 16px;
    padding: 16px;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.06);
}

.df-card-tight {
    background-color: @card_bg_color;
    border: 1px solid alpha(@borders, 0.72);
    border-radius: 14px;
    padding: 12px 14px;
}

.df-banner-clip {
    background-color: @df_accent_soft;
    border: 1px solid alpha(@df_accent, 0.35);
    border-radius: 12px;
    padding: 8px 14px;
}

/* ── Quality Option Cards ───────────────────────────────────── */
.df-quality-row {
    background-color: alpha(@view_bg_color, 0.65);
    border: 1.5px solid alpha(@borders, 0.65);
    border-radius: 12px;
    padding: 10px 14px;
    transition: border-color 130ms ease, background-color 130ms ease;
}

.df-quality-row:hover {
    border-color: alpha(@df_accent, 0.65);
    background-color: alpha(@df_accent, 0.06);
}

.df-quality-row.selected {
    border-color: @df_accent;
    background-color: @df_accent_soft;
}

/* ── Thumbnail Frame ────────────────────────────────────────── */
.df-thumb-frame {
    border-radius: 11px;
    background-color: alpha(@borders, 0.25);
    border: 1px solid alpha(@borders, 0.55);
}

.df-thumb-sm {
    border-radius: 9px;
    background-color: alpha(@borders, 0.25);
    border: 1px solid alpha(@borders, 0.45);
}

/* ── Badges / Pills ─────────────────────────────────────────── */
.df-pill {
    background-color: alpha(@borders, 0.38);
    border-radius: 999px;
    padding: 2px 9px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.02em;
}

.df-pill-accent {
    background-color: @df_accent_soft;
    color: @df_accent;
    border: 1px solid alpha(@df_accent, 0.32);
    border-radius: 999px;
    padding: 2px 9px;
    font-size: 11px;
    font-weight: 700;
}

.df-pill-ok {
    background-color: rgba(34, 197, 94, 0.16);
    color: #22c55e;
    border-radius: 999px;
    padding: 2px 9px;
    font-size: 11px;
    font-weight: 700;
}

.df-pill-warn {
    background-color: rgba(245, 158, 11, 0.18);
    color: #f59e0b;
    border-radius: 999px;
    padding: 2px 9px;
    font-size: 11px;
    font-weight: 700;
}

.df-pill-err {
    background-color: rgba(239, 68, 68, 0.16);
    color: #ef4444;
    border-radius: 999px;
    padding: 2px 9px;
    font-size: 11px;
    font-weight: 700;
}

.df-site-chip {
    background-color: alpha(@card_bg_color, 0.6);
    border: 1px solid alpha(@borders, 0.55);
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 11.5px;
    opacity: 0.78;
}

.df-filter-chip {
    border-radius: 999px;
    padding: 4px 13px;
    font-size: 12.5px;
    font-weight: 600;
}

.df-filter-chip:checked {
    background-color: @df_accent_soft;
    color: @df_accent;
    border: 1px solid alpha(@df_accent, 0.45);
}

/* ── Progress Bars ──────────────────────────────────────────── */
.df-progress trough {
    min-height: 7px;
    border-radius: 999px;
    background-color: alpha(@borders, 0.5);
}

.df-progress progress {
    min-height: 7px;
    border-radius: 999px;
    background: linear-gradient(90deg, #14b8a6 0%, #0ea5e9 100%);
}

.df-progress-done progress {
    background: #22c55e;
}

.df-progress-err progress {
    background: #ef4444;
}

/* ── Monospace Metrics ──────────────────────────────────────── */
.df-mono {
    font-family: ui-monospace, "JetBrains Mono", "Fira Code", "IBM Plex Mono", monospace;
    font-variant-numeric: tabular-nums;
}

.df-meta {
    font-size: 12.5px;
    opacity: 0.72;
}

.df-section-label {
    font-size: 11.5px;
    font-weight: 700;
    letter-spacing: 0.06em;
    opacity: 0.62;
}

.df-queue-badge {
    background-color: @df_accent;
    color: #ffffff;
    font-size: 11px;
    font-weight: 700;
    border-radius: 999px;
    padding: 1px 7px;
    min-width: 18px;
}

.df-error-box {
    background-color: rgba(239, 68, 68, 0.10);
    border: 1px solid rgba(239, 68, 68, 0.30);
    border-radius: 12px;
    padding: 10px 14px;
}

/* ── Embedded VLC Player ────────────────────────────────────── */
.df-player-stage {
    background-color: #07090e;
}

.df-player-topbar {
    background-color: alpha(@headerbar_bg_color, 0.92);
    border-bottom: 1px solid alpha(@borders, 0.65);
    padding: 8px 16px;
}

.df-player-controls {
    background-color: alpha(@headerbar_bg_color, 0.96);
    border-top: 1px solid alpha(@borders, 0.72);
    padding: 10px 18px 12px;
}

.df-seek trough {
    min-height: 6px;
    border-radius: 999px;
}

.df-seek highlight {
    min-height: 6px;
    border-radius: 999px;
    background-color: @df_accent;
}
"""


def install_css() -> None:
    provider = Gtk.CssProvider()
    provider.load_from_data(APP_CSS.encode("utf-8"))
    display = Gdk.Display.get_default()
    if display:
        Gtk.StyleContext.add_provider_for_display(
            display,
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )


def load_picture_from_file(picture: Gtk.Picture, path: str | Path, max_width: int = 360) -> bool:
    """Safely decode an image file into a Gtk.Picture using GdkPixbuf."""
    try:
        p = Path(path)
        if not p.is_file() or p.stat().st_size == 0:
            return False
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
            str(p),
            width=max_width,
            height=-1,
            preserve_aspect_ratio=True,
        )
        texture = Gdk.Texture.new_for_pixbuf(pixbuf)
        picture.set_paintable(texture)
        return True
    except Exception:
        return False


def make_thumbnail_widget(width: int, height: int, css_class: str = "df-thumb-frame") -> tuple[Gtk.Overlay, Gtk.Picture, Gtk.Image]:
    """Create a clipped rounded thumbnail container with a fallback icon."""
    overlay = Gtk.Overlay()
    overlay.set_size_request(width, height)
    overlay.set_overflow(Gtk.Overflow.HIDDEN)
    overlay.add_css_class(css_class)
    overlay.set_valign(Gtk.Align.CENTER)
    overlay.set_halign(Gtk.Align.CENTER)

    fallback = Gtk.Image.new_from_icon_name("video-x-generic-symbolic")
    fallback.set_pixel_size(max(22, min(width, height) // 2))
    fallback.set_opacity(0.45)
    fallback.set_halign(Gtk.Align.CENTER)
    fallback.set_valign(Gtk.Align.CENTER)
    overlay.set_child(fallback)

    picture = Gtk.Picture()
    picture.set_content_fit(Gtk.ContentFit.COVER)
    picture.set_can_shrink(True)
    picture.set_hexpand(True)
    picture.set_vexpand(True)
    picture.set_visible(False)
    overlay.add_overlay(picture)

    return overlay, picture, fallback
