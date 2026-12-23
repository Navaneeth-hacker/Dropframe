"""Dropframe GTK4 / Libadwaita application entry point."""

from __future__ import annotations

import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, Gtk

from . import APP_ID, APP_NAME
from .config import load_settings
from .engine import DropframeEngine
from .ui.styles import install_css
from .ui.window import DropframeWindow


def _register_icon_theme_path() -> None:
    """Allow running directly from source tree while resolving the custom app icon."""
    icon_dir = Path(__file__).resolve().parent.parent / "data" / "icons"
    if not icon_dir.is_dir():
        return
    from gi.repository import Gdk

    gdisp = Gdk.Display.get_default()
    if gdisp:
        theme = Gtk.IconTheme.get_for_display(gdisp)
        theme.add_search_path(str(icon_dir))


class DropframeApp(Adw.Application):
    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_OPEN,
        )
        self.settings = load_settings()
        self.settings.ensure_dirs()
        self.engine = DropframeEngine(self.settings)
        self._window: DropframeWindow | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        style = Adw.StyleManager.get_default()
        if self.settings.theme == "dark":
            style.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        elif self.settings.theme == "light":
            style.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        else:
            style.set_color_scheme(Adw.ColorScheme.DEFAULT)
        install_css()
        _register_icon_theme_path()

    def do_activate(self) -> None:
        if self._window is None:
            self._window = DropframeWindow(self, self.settings, self.engine)
        self._window.present()

    def do_open(self, files: list[Gio.File], n_files: int, _hint: str) -> None:
        self.do_activate()
        if n_files > 0 and self._window is not None:
            f = files[0]
            target = f.get_path() or f.get_uri()
            if target:
                self._window.play_media(target)


def main(argv: list[str] | None = None) -> int:
    app = DropframeApp()
    return app.run(argv if argv is not None else sys.argv)
