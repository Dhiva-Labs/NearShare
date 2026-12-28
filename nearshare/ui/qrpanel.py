"""Sending by QR code, as seen by the person: the code, the phone that
scanned it, the files. Shared by the main window, where it is a page, and
the send window.

The code is there at once. Files may be chosen before or after scanning.
"""

from __future__ import annotations

from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import GLib, Gtk, Pango  # noqa: E402

from ..core.mdns import Peer  # noqa: E402
from ..core.qr import VALID_SECONDS, QrInvitation  # noqa: E402
from .asyncio_glue import bridge_future_to_asyncio, idle  # noqa: E402
from .fmt import describe_files, human_size, total_size  # noqa: E402
from .nearby import Badge, announce  # noqa: E402
from .qrcode import QrCodeArea  # noqa: E402

# A new code takes the place of the old one this long before that one runs
# out, so that whoever is just scanning is not turned away.
OVERLAP_SECONDS = 30


class CodeView(Gtk.Box):
    """The code; or the phone that scanned it; or what went wrong."""

    def __init__(self, on_choose: Callable[[], None] | None,
                 on_new_code: Callable[[], None]) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._can_choose = on_choose is not None
        self.state = ""
        self.code = QrCodeArea(size=264)
        self.code.set_halign(Gtk.Align.CENTER)
        self._badge = Badge("", 0, size=88)
        self._title = Gtk.Label(css_classes=["title-3"], wrap=True,
                                wrap_mode=Pango.WrapMode.WORD_CHAR,
                                justify=Gtk.Justification.CENTER)
        self._text = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                               wrap_mode=Pango.WrapMode.WORD_CHAR,
                               max_width_chars=38)
        self._files = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                                wrap_mode=Pango.WrapMode.WORD_CHAR,
                                max_width_chars=38, css_classes=["heading"])
        self.main_button = Gtk.Button(
            label="Choose Files", halign=Gtk.Align.CENTER,
            css_classes=["pill", "suggested-action"])
        self.early_button = Gtk.Button(halign=Gtk.Align.CENTER,
                                       css_classes=["flat"])
        self.again_button = Gtk.Button(
            label="Show a New Code", halign=Gtk.Align.CENTER,
            css_classes=["pill", "suggested-action"])
        if on_choose is not None:
            for button in (self.main_button, self.early_button):
                button.connect("clicked", lambda _b: on_choose())
        self.again_button.connect("clicked", lambda _b: on_new_code())
        for widget in (self.code, self._badge, self._title, self._text,
                       self._files, self.main_button, self.early_button,
                       self.again_button):
            self.append(widget)
        self._show("")

    def _show(self, state: str) -> None:
        self.state = state
        waiting, ready = state == "waiting", state == "ready"
        self.code.set_visible(waiting)
        self._badge.set_visible(ready)
        self._files.set_visible(waiting and bool(self._files.get_label()))
        self.main_button.set_visible(ready)
        self.early_button.set_visible(waiting and self._can_choose)
        self.again_button.set_visible(state == "problem")
        if not waiting:
            self.code.set_text("")

    def show_code(self, url: str, left: str = "") -> None:
        """left: the phone that had scanned the last code, and gave up."""
        self.code.set_text(url)
        self._title.set_label(f"{left} stopped waiting. Scan once more"
                              if left else "Scan with the phone's camera")
        self._text.set_label(
            "Choose the files first this time, then they are sent as soon as "
            "the phone has scanned." if left and not self._files.get_label()
            else "Then open the link it shows. Both devices have to be on the "
            "same Wi\u2011Fi.")
        self._show("waiting")

    def set_files(self, files: list[Path]) -> None:
        self._files.set_label(
            f"Ready to send: {describe_files(files)}, "
            f"{human_size(total_size(files))}" if files else "")
        self.early_button.set_label("Add Files" if files
                                    else "Choose Files Now")
        self._show(self.state)

    def show_ready(self, peer: Peer) -> None:
        self._badge.set_device(peer.device_name, peer.device_type)
        self._title.set_label(f"{peer.device_name} is ready")
        self._text.set_label("Choose what to send, or drop it here.")
        self._show("ready")
        announce(self, self._title.get_label())

    def show_problem(self, message: str) -> None:
        self._title.set_label("Nothing was sent")
        self._text.set_label(message[:1].upper() + message[1:].rstrip(".")
                             + ".")
        self._show("problem")
        announce(self, message)


class CodeSession:
    """From showing a code to the start of the transfer, on the GTK thread.

    run(invitation, session) starts Service.send_by_code and returns its
    future. Closing ends the validity of every code shown."""

    def __init__(self, view: CodeView,
                 run: Callable[[QrInvitation, "CodeSession"], Future],
                 on_sending: Callable[[QrInvitation, Peer, list[Path]], None],
                 files: list[Path]) -> None:
        self._view, self._run, self._on_sending = view, run, on_sending
        self.files = files
        self.peer: Peer | None = None
        self._runs: dict[QrInvitation, Future] = {}
        self._answer: Callable[[list[Path]], None] | None = None
        self._chosen: QrInvitation | None = None  # whose code was scanned
        self._timer = 0
        self.closed = False
        view.set_files(files)
        self._new_code()

    def _new_code(self, left: str = "") -> bool:
        invitation = QrInvitation()
        self._view.show_code(invitation.url, left)
        self._runs[invitation] = self._run(invitation, self)
        self._timer = GLib.timeout_add_seconds(
            int(VALID_SECONDS - OVERLAP_SECONDS), lambda: self._new_code())
        return False

    def _stop(self, keep: QrInvitation | None = None) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        for invitation, future in list(self._runs.items()):
            if invitation is not keep:
                del self._runs[invitation]
                invitation.close()
                future.cancel()

    def close(self) -> None:
        """No longer on screen. A transfer that has begun goes on."""
        self.closed = True
        self._stop(self._chosen if self._answer is None else None)

    async def files_for(self, loop: Any, invitation: QrInvitation,
                        peer: Peer) -> list[Path]:
        """Awaited by the service, on its thread, when somebody scanned."""
        future, answer = bridge_future_to_asyncio(loop)
        idle(self._scanned, invitation, peer, answer)
        return await future

    def _scanned(self, invitation: QrInvitation, peer: Peer,
                 answer: Callable[[list[Path]], None]) -> None:
        if self.closed or self._chosen is not None:
            return  # the other code was quicker; this one is cancelled
        self._chosen, self.peer, self._answer = invitation, peer, answer
        self._stop(keep=invitation)
        if self.files:
            self._send()
        else:
            self._view.show_ready(peer)

    def set_files(self, files: list[Path]) -> None:
        """Chosen or dropped. If the phone is there already, off they go."""
        self.files = files
        self._view.set_files(files)
        if files and self._answer is not None:
            self._send()

    def _send(self) -> None:
        answer, self._answer = self._answer, None
        files = list(self.files)
        self._on_sending(self._chosen, self.peer, files)
        answer(files)

    @property
    def sending(self) -> QrInvitation | None:
        """The code whose transfer has begun."""
        return self._chosen if self._answer is None else None

    def failed(self, invitation: QrInvitation, message: str,
               gone: bool = False) -> None:
        """Before anything was sent."""
        if self.closed or self._runs.pop(invitation, None) is None:
            return
        if self._chosen is None and self._runs and not invitation.hosts:
            return  # ran out; the next code is on screen already
        name = self.peer.device_name if self.peer else ""
        self._answer = self._chosen = self.peer = None
        self._stop()
        if gone:
            self._new_code(name)
        else:
            self._view.show_problem(message)
