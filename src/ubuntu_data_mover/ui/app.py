"""Adw.Application entry point for Ubuntu Data Mover."""

from __future__ import annotations

import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, Gtk  # type: ignore

from ubuntu_data_mover import APP_ID
from ubuntu_data_mover.ui.window import MainWindow

APP_CSS = b"""
.udm-detected-card {
    background: alpha(@accent_bg_color, 0.12);
    border: 1px solid alpha(@accent_bg_color, 0.35);
    border-radius: 14px;
    padding: 16px;
}
.udm-drive-bar {
    padding: 12px 18px;
    border-bottom: 1px solid alpha(@borders, 0.7);
}
.udm-log-view {
    font-family: monospace;
    font-size: 12px;
}
.udm-badge {
    background: alpha(@accent_bg_color, 0.18);
    color: @accent_color;
    border-radius: 999px;
    padding: 2px 10px;
    font-size: 11px;
    font-weight: 700;
}
.udm-badge-warn {
    background: alpha(@warning_color, 0.18);
    color: @warning_color;
    border-radius: 999px;
    padding: 2px 10px;
    font-size: 11px;
    font-weight: 700;
}
"""


class UbuntuDataMoverApp(Adw.Application):
    def __init__(self) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self._window: MainWindow | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_data(APP_CSS)
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display,
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

    def do_activate(self) -> None:
        if self._window is None:
            self._window = MainWindow(self)
        self._window.present()


def main() -> int:
    app = UbuntuDataMoverApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
