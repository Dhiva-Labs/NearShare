"""The application id and the small stylesheet shared by the main window
and the send picker. Kept apart from app.py so the picker, which must
open fast from a right-click, does not import the whole main window."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk  # noqa: E402

APP_ID = "dev.dhivalabs.nearshare"

# One colour per device identity (see nearby.py). The symbol on the badge
# is drawn in the window's background colour, so the light set is dark
# enough and the dark set light enough to read it: 4.5:1 or better.
BADGE_COLORS_LIGHT = ("#1a7480", "#9a5700", "#7d4bb3", "#b8325f", "#2b7a3d",
                      "#3a63b8")
BADGE_COLORS_DARK = ("#6ad0d0", "#f0b35c", "#c9a3f2", "#f59bb8", "#8dd69b",
                     "#9dbdf5")

_CSS = """
.nearby { color: alpha(@window_fg_color, 0.55); }
.nearby.visible-to-others { color: @accent_color; }
.nearby > * { color: @window_fg_color; }

button.device {
  padding: 8px 4px;
  border-radius: 18px;
  font-weight: normal;
  /* Solid, so that the rings pass behind and never through a name. */
  background-color: @window_bg_color;
}
button.device:hover {
  background-color: mix(@window_bg_color, @window_fg_color, 0.07);
}
.empty-state {
  padding: 6px;
  border-radius: 16px;
  background-color: @window_bg_color;
}
button.device.compact { border-radius: 12px; padding: 4px 10px; }
button.device.large .caption-heading { font-size: 1em; }
button.device .badge { transition: transform 160ms ease-out; }
button.device:hover .badge,
button.device:focus-visible .badge { transform: scale(1.06); }
button.device.ready {
  background-color: mix(@window_bg_color, @accent_bg_color, 0.05);
  box-shadow: inset 0 0 0 1px alpha(@accent_color, 0.45);
}
button.device.ready:hover {
  background-color: mix(@window_bg_color, @accent_bg_color, 0.18);
}
button.device.drop-highlight {
  background-color: mix(@window_bg_color, @accent_bg_color, 0.28);
  box-shadow: inset 0 0 0 2px @accent_color;
}
button.device.drop-highlight .badge { transform: scale(1.16); }
.badge > image { color: @window_bg_color; }

.tray {
  padding: 10px 14px;
  border-radius: 16px;
  /* In dark mode the card colour alone lets the rings shine through. */
  background-color: @window_bg_color;
  background-image: linear-gradient(@card_bg_color, @card_bg_color);
  box-shadow: 0 0 0 1px alpha(@window_fg_color, 0.12);
}
button.tray.empty {
  background-color: @window_bg_color;
  background-image: none;
  box-shadow: none;
  border: 2px dashed alpha(@window_fg_color, 0.28);
  font-weight: normal;
}
button.tray.empty:hover {
  background-image: linear-gradient(@card_bg_color, @card_bg_color);
}
.drop-highlight button.tray.empty {
  border-color: @accent_color;
  background-color: mix(@window_bg_color, @accent_bg_color, 0.14);
}
.paper { color: @view_bg_color; }
.paper > image { color: alpha(@view_fg_color, 0.75); }

.moment-area {
  background-color: @card_bg_color;
  border-top: 1px solid alpha(@window_fg_color, 0.15);
}
.moment-text {
  padding: 8px 10px;
  border-radius: 9px;
  background-color: @view_bg_color;
}

.pin-digit {
  min-width: 38px;
  padding: 5px 0;
  border-radius: 9px;
  font-size: 1.9em;
  font-weight: 800;
  font-feature-settings: "tnum";
  background-color: @view_bg_color;
  color: @view_fg_color;
  box-shadow: 0 0 0 1px alpha(@view_fg_color, 0.18),
              0 2px 0 alpha(@view_fg_color, 0.18);
}

progressbar.transfer-progress > trough,
progressbar.transfer-progress > trough > progress {
  min-height: 3px;
  border-radius: 0;
}
"""


def _stylesheet(dark: bool) -> str:
    colors = BADGE_COLORS_DARK if dark else BADGE_COLORS_LIGHT
    return _CSS + "".join(f".badge.id-{i} {{ color: {color}; }}\n"
                          for i, color in enumerate(colors))


def install_css() -> None:
    display = Gdk.Display.get_default()
    if display is None:
        return
    provider = Gtk.CssProvider()
    manager = Adw.StyleManager.get_default()

    def load(*_args) -> None:
        provider.load_from_data(_stylesheet(manager.get_dark()).encode())

    load()
    manager.connect("notify::dark", load)
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
