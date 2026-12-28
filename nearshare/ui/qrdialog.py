"""The QR code to scan with a phone, large, with what to do next to it.
Shared by the main window and the send window."""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from .nearby import announce  # noqa: E402
from .qrcode import QrCodeArea  # noqa: E402


class QrDialog(Adw.Dialog):
    """Closing it, in whatever way, ends the validity of the code."""

    def __init__(self, on_closed: Callable[[], None],
                 on_new_code: Callable[[], None]) -> None:
        super().__init__(title="Scan to Receive", content_width=380)
        self._over = False
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_start=18, margin_end=18, margin_bottom=18)
        self._code = QrCodeArea(size=288)
        self._code.set_halign(Gtk.Align.CENTER)
        self._title = Gtk.Label(css_classes=["title-4"], wrap=True,
                                justify=Gtk.Justification.CENTER)
        self._text = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                               max_width_chars=38)
        self._again = Gtk.Button(label="Show a New Code", visible=False,
                                 halign=Gtk.Align.CENTER,
                                 css_classes=["pill", "suggested-action"])
        self._again.connect("clicked", lambda _b: on_new_code())
        for widget in (self._code, self._title, self._text, self._again):
            box.append(widget)
        view.set_content(Gtk.ScrolledWindow(
            child=box, propagate_natural_height=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER))
        self.connect("closed", lambda _d: self._over or on_closed())

    def show_code(self, url: str) -> None:
        self._code.set_text(url)
        self._title.set_label("Point the phone's camera at the code")
        self._text.set_label(
            "Then open the link it offers. The phone need not be visible to "
            "others, but it has to be on the same Wi-Fi as this computer. "
            "The code works for one device, for two minutes.")
        self._again.set_visible(False)

    def show_problem(self, message: str) -> None:
        self._code.set_text("")
        self._title.set_label("This code is no longer valid")
        self._text.set_label(message[:1].upper() + message[1:] + ".")
        self._again.set_visible(True)
        announce(self, message)

    def finish(self) -> None:
        """A device has scanned the code and the sending goes on elsewhere."""
        self._over = True
        self.force_close()
