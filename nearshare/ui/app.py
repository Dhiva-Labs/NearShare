"""GTK4 + libadwaita front-end for NearShare, built on the headless
`NearShareService` core (see core/service.py, core/connection.py,
core/mdns.py).

The window shows the devices nearby around this computer (see nearby.py):
click one, or drop files on it, to send. Above that is the visibility
switch, below it the transfers and the experimental Direct-mode hotspot.
Incoming transfers raise a dialog with the PIN and a desktop notification
with Accept and Decline buttons, so they can be answered while the window
is hidden.

Threading model: see asyncio_glue.py's module docstring. In short, the
asyncio loop the service depends on runs on its own background thread;
every `Events` callback below re-enters the GTK thread via `idle(...)`
before touching a widget, and every button handler that needs to call
into the service goes back out via `self.app.asyncio_thread.run_coroutine`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from .. import __version__, autostart, cli  # noqa: E402
from ..core.connection import (Events, PairRequest,  # noqa: E402
                               TransferRequest, announced_name, clean_text,
                               describe_error)
from ..core.hotspot import Hotspot  # noqa: E402
from ..core.mdns import Peer  # noqa: E402
from ..core.qr import QrError, QrInvitation  # noqa: E402
from ..core.service import AlreadyRunning, NearShareService  # noqa: E402
from ..core.trust import TrustedDevice  # noqa: E402
from . import prefs  # noqa: E402
from .asyncio_glue import (AsyncioThread, Coalescer,  # noqa: E402
                           bridge_future_to_asyncio, idle)
from .fmt import (describe_contents, describe_files,  # noqa: E402
                  human_duration, human_size, human_speed, split_sendable,
                  total_size)
from .moments import Button, Moment, MomentCard  # noqa: E402
from .nearby import (Badge, DeviceList, NearbyField, Tray,  # noqa: E402
                     add_file_drag, add_file_drop, announce, empty_state,
                     label_widget, settle)
from .notify import CRITICAL, NORMAL, Notifier, session_bus  # noqa: E402
from .portal import request_background  # noqa: E402
from .qrpanel import CodeSession, CodeView  # noqa: E402
from .settings import (DirectPage, Page, SettingsPage,  # noqa: E402
                       SetupPage, TrustedPage, esc, wrapping)
from .topbar import State, TopBarIcon  # noqa: E402
from .style import APP_ID, install_css  # noqa: E402

log = logging.getLogger("nearshare.ui.app")

WEBSITE = "https://github.com/Dhiva-Labs/NearShare"

# A strict snap may not own a name on the session bus, so there the
# application has no id. That it runs only once is ensured by the control
# socket in every kind of package (see nearshare/__main__.py).
BUS_ID = None if os.environ.get("SNAP") else APP_ID

# What a received file must not be opened as with a single click here: the
# application behind it may run what is inside.
_NOT_OPENED = ("application/x-executable", "application/x-sharedlib",
               "application/x-shellscript", "application/x-desktop",
               "application/x-java-archive", "application/java-archive",
               "application/vnd.debian.binary-package", "application/x-rpm",
               "application/vnd.appimage", "application/x-iso9660-appimage",
               "application/x-ms-dos-executable", "application/x-msdownload",
               "application/x-msi", "application/vnd.flatpak",
               "application/vnd.flatpak.ref", "application/vnd.snap",
               "application/x-perl", "text/x-python", "text/html",
               "application/xhtml+xml", "image/svg+xml")


def can_open(path: Path) -> bool:
    """Whether to offer Open, and not only Show in Files, for a file that
    someone else sent."""
    kind, _uncertain = Gio.content_type_guess(path.name, None)
    return not any(Gio.content_type_is_a(kind, bad) for bad in _NOT_OPENED)


class _TransferRow:
    """One transfer in the list: who, what, how far, and what can be done
    with it now (cancel, open, show in Files, try again)."""

    def __init__(self, group: Adw.PreferencesGroup, device: str,
                 receiving: bool, names: list[str], total: int,
                 on_cancel: Callable[["_TransferRow"], None],
                 on_remove: Callable[["_TransferRow"], None],
                 on_retry: Callable[["_TransferRow"], None] | None = None,
                 device_type: int = 0) -> None:
        self.device = device
        self.receiving = receiving
        # What is being transferred ("report.pdf and 2 more").
        self.detail = describe_files([Path(n) for n in names])
        self.what = describe_contents(names)
        self.device_type = device_type
        self.total = total
        self.done = 0
        self.finished = False
        self.session = ""
        self.trusted = False  # proved to be a trusted device
        self.paths: list[Path] = []
        # Reset when the first byte moves: a send spends its first
        # seconds waiting for the other person to accept, and counting
        # that would understate the speed for the whole transfer.
        self.started_at = self._created_at = time.monotonic()
        self._moving = False
        self._waiting_text = "Starting…" if receiving else "Connecting…"
        self._on_cancel, self._on_remove = on_cancel, on_remove
        self._on_retry = on_retry

        self.row = Adw.PreferencesRow(activatable=False, selectable=False)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.row.set_child(outer)
        line = Gtk.Box(spacing=10, margin_top=8, margin_bottom=8,
                       margin_start=10, margin_end=8)
        outer.append(line)
        # The same badge as in the picture above, so it is clear at a
        # glance which device this is about.
        self.badge = Badge(device, device_type, size=34)
        line.append(self.badge)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                       hexpand=True, valign=Gtk.Align.CENTER)
        line.append(text)
        # A long device name ellipsizes; the status line wraps, so a long
        # error message stays fully readable.
        self.title_label = Gtk.Label(
            label=f"{'From' if receiving else 'To'} {device}", xalign=0,
            ellipsize=Pango.EllipsizeMode.END, css_classes=["heading"])
        self.subtitle_label = Gtk.Label(
            xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
            css_classes=["caption", "dim-label"])
        text.append(self.title_label)
        text.append(self.subtitle_label)

        self.open_button = Gtk.Button(
            label="Open", valign=Gtk.Align.CENTER, visible=False)
        self.open_button.connect("clicked", lambda _b: _launch(self.paths[0]))
        self.folder_button = Gtk.Button(
            icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER,
            visible=False, css_classes=["flat"])
        self.folder_button.connect("clicked",
                                   lambda _b: _show_in_files(self.paths))
        self.retry_button = Gtk.Button(
            label="Try Again", valign=Gtk.Align.CENTER, visible=False)
        self.retry_button.connect(
            "clicked", lambda _b: self._on_retry and self._on_retry(self))
        # The one button cancels a running transfer and dismisses a
        # finished one.
        self.close_button = Gtk.Button(
            icon_name="window-close-symbolic", valign=Gtk.Align.CENTER,
            css_classes=["flat"])
        self.close_button.connect("clicked", self._on_close_clicked)
        for button in (self.open_button, self.retry_button,
                       self.folder_button, self.close_button):
            line.append(button)

        self.progress = Gtk.ProgressBar(css_classes=["transfer-progress"])
        outer.append(self.progress)
        group.add(self.row)
        self._group = group
        self._sync_button()
        self._update_subtitle()

    def _sync_button(self) -> None:
        text = "Remove from this list" if self.finished else "Cancel transfer"
        self.close_button.set_tooltip_text(text)
        label_widget(self.close_button, f"{text}: {self.title_label.get_label()}")

    def _on_close_clicked(self, _button: Gtk.Button) -> None:
        (self._on_remove if self.finished else self._on_cancel)(self)

    def set_waiting_text(self, text: str) -> None:
        """Status shown until bytes start moving (connecting, the PIN)."""
        self._waiting_text = text
        self._update_subtitle()

    def _update_subtitle(self) -> None:
        if self.finished:
            return
        if not self._moving and self.done == 0:
            self.subtitle_label.set_label(f"{self.detail} · {self._waiting_text}")
            return
        parts = [f"{human_size(self.done)} of {human_size(self.total)}"]
        # Held back for the first half second so a burst of early
        # callbacks doesn't show a wildly wrong rate.
        elapsed = time.monotonic() - self.started_at
        if elapsed > 0.5 and self.done > 0:
            speed = self.done / elapsed
            parts.append(human_speed(speed))
            if self.total > self.done and speed > 0:
                eta = (self.total - self.done) / speed
                parts.append(f"{human_duration(eta)} left")
        self.subtitle_label.set_label(" · ".join(parts))

    @property
    def fraction(self) -> float:
        return min(1.0, self.done / self.total) if self.total else 0.0

    def update_progress(self, done: int, total: int) -> None:
        if self.finished:
            return
        if not self._moving and done > 0:
            self._moving = True
            # Unless something set the clock deliberately (the screenshot
            # tool backdates it to show a realistic speed).
            if self.started_at == self._created_at:
                self.started_at = time.monotonic()
        self.done, self.total = done, total or self.total
        self.progress.set_fraction(self.fraction)
        self._update_subtitle()

    @property
    def progress_text(self) -> str:
        """The status line without the file names."""
        return self.subtitle_label.get_label().removeprefix(
            f"{self.detail} · ")

    @property
    def can_open(self) -> bool:
        return self.receiving and len(self.paths) == 1 \
            and can_open(self.paths[0])

    @property
    def can_retry(self) -> bool:
        return self._on_retry is not None

    def retry(self) -> None:
        if self._on_retry is not None:
            self._on_retry(self)

    def _finish(self, text: str) -> None:
        self.finished = True
        self.progress.set_visible(False)
        self.subtitle_label.set_label(text)
        self._sync_button()

    def mark_complete(self, paths: list[Path]) -> None:
        elapsed = human_duration(time.monotonic() - self.started_at)
        size = f" · {human_size(self.total)}" if self.total else ""
        verb = "Received" if self.receiving else "Sent"
        self._finish(f"{verb} {self.detail}{size} · {elapsed}")
        self.subtitle_label.remove_css_class("dim-label")
        if not self.receiving or not paths:
            return
        self.paths = paths
        self.folder_button.set_visible(True)
        self.folder_button.set_tooltip_text(f"Show in {paths[0].parent}")
        self.open_button.set_visible(self.can_open)
        # Received files can be dragged on: to a folder, a chat, or onto
        # another device above.
        add_file_drag(self.row, lambda: self.paths)
        self.row.set_tooltip_text("Drag to put the files somewhere else")

    def mark_error(self, message: str) -> None:
        message = message[:1].upper() + message[1:]
        self._finish(f"{self.detail} · {message}")
        self.subtitle_label.remove_css_class("dim-label")
        self.subtitle_label.add_css_class("error")
        self.retry_button.set_visible(self._on_retry is not None)

    def mark_cancelled(self) -> None:
        self._finish(f"{self.detail} · Cancelled")
        self.retry_button.set_visible(self._on_retry is not None)

    def remove(self) -> None:
        """Take the row away for good. The handlers of its buttons refer to
        this object and it to the buttons, a circle that Python cannot see
        through GTK; letting go of everything here is what frees them."""
        self._group.remove(self.row)
        self.__dict__.clear()
        self.finished = True


def _launch(path: Path) -> None:
    try:
        Gio.AppInfo.launch_default_for_uri(
            GLib.filename_to_uri(str(path), None), None)
    except GLib.Error as exc:
        log.warning("could not open %s: %s", path, exc)
        _open_folder(path.parent)


def _show_in_files(paths: list[Path]) -> None:
    """Open the folder with the file selected, where that is possible."""
    def after(launcher: Gtk.FileLauncher, result: Gio.AsyncResult) -> None:
        try:
            launcher.open_containing_folder_finish(result)
        except GLib.Error as exc:
            log.info("cannot select the file (%s); opening its folder", exc)
            _open_folder(paths[0].parent)

    if paths[0].exists():
        Gtk.FileLauncher.new(Gio.File.new_for_path(str(paths[0]))
                             ).open_containing_folder(None, None, after)
    else:
        _open_folder(paths[0].parent)


def _open_folder(folder: Path) -> None:
    if not folder.is_dir():
        return
    uri = GLib.filename_to_uri(str(folder), None)
    try:
        Gio.AppInfo.launch_default_for_uri(uri, None)
    except GLib.Error as exc:
        log.warning("could not open %s: %s", folder, exc)


class CodePage(Page):
    """The QR code, for a phone that does not show up by itself."""

    def build(self) -> None:
        self.column.set_valign(Gtk.Align.CENTER)
        self.view = CodeView(self._choose, self.restart)
        self.column.append(self.view)
        self.session: CodeSession | None = None
        self._idents: dict[QrInvitation, str] = {}

    def on_screen(self, visible: bool) -> None:
        """Only while it is the page in view is there a valid code."""
        if visible and self.session is None and self.window._staged:
            self.restart()
        elif not visible:
            self.stop()

    def restart(self) -> None:
        self.stop()
        self.session = CodeSession(self.view, self._run, self._sending,
                                   self.window._staged)

    def stop(self) -> None:
        if self.session is not None:
            self.session.close()
            self.session = None

    def _choose(self) -> None:
        self.window._choose_files("Choose Files to Send",
                                  self.window.stage_files)

    def files_changed(self, files: list[Path]) -> None:
        if self.session is not None:
            self.session.set_files(files)

    def _run(self, invitation: QrInvitation, session: CodeSession) -> Any:
        service, loop = self.app.service, self.app.asyncio_thread.loop
        ident = self._idents[invitation] = service.new_session_id()

        def after(_result, exc: BaseException | None) -> None:
            self._idents.pop(invitation, None)
            row = self.window._active.get(ident)
            if exc is None:
                return
            if row is not None:
                self.window.on_transfer_error(ident, row.device,
                                              describe_error(exc))
            elif isinstance(exc, QrError):
                session.failed(invitation, str(exc))

        return self.app.asyncio_thread.run_coroutine(
            service.send_by_code(
                invitation,
                lambda peer: session.files_for(loop, invitation, peer),
                ident), after)

    def _sending(self, invitation: QrInvitation, peer: Peer,
                 files: list[Path]) -> None:
        self.window._add_send_row(self._idents[invitation], peer, files,
                                  by_code=True)
        idle(self._leave)

    def _leave(self) -> None:
        self.window._set_staged([])
        if self.window.nav.get_visible_page() is self:
            self.window.nav.pop()


class NearShareWindow(Adw.ApplicationWindow):
    """The single main window; closing it hides rather than destroys it
    (see NearShareApplication's hidden-window pattern) so the service
    keeps serving the control socket/mDNS/TCP in the background."""

    def __init__(self, application: "NearShareApplication") -> None:
        super().__init__(application=application, title="NearShare",
                         default_width=500, default_height=740,
                         width_request=360, height_request=294)
        self.app = application
        # Every transfer is a session with an id of its own (see
        # NearShareService.events_for): names are chosen by the devices,
        # and two of them can have the same one.
        self._active: dict[str, _TransferRow] = {}
        self._completed: list[_TransferRow] = []
        self._pins: dict[str, tuple[str, str]] = {}  # session: pin, device
        # Files chosen (dropped, pasted, picked, or opened with NearShare)
        # before a device was: the next device clicked gets them.
        self._staged: list[Path] = []
        # Questions waiting for an answer, by session: how to answer, and
        # the request if it is about files. The card and the notification
        # both answer through answer().
        self._questions: dict[str, tuple[Callable[[bool], None],
                                         TransferRequest | None]] = {}
        self._pairing: set[str] = set()   # sessions started here
        self._trusted: set[str] = set()   # sessions with a trusted device
        self._updating_visibility_switch = False
        self._offer_due = False   # to keep running, see _offer_background
        self.setup_summary = ""

        self.connect("close-request", self._on_close_request)
        self._install_actions()
        self._build_ui()
        self.connect("notify::is-active", self._on_active_changed)
        for signal in ("map", "unmap"):
            self.connect(signal, lambda _w, on=signal == "map":
                         application.asyncio_thread.run_coroutine(
                             application.service.watch_devices(on)))

    # -------------------------------------------------------------- build

    def _install_actions(self) -> None:
        for name, handler in (
            ("send-files", lambda *_: self._choose_files_to_stage()),
            ("clear-transfers", lambda *_: self._clear_finished()),
            ("look-again", lambda *_: self._look_again()),
            ("shortcuts", lambda *_: self._show_shortcuts()),
            ("show-qr", lambda *_: self._show_qr()),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", handler)
            self.add_action(action)

        # Not application shortcuts: those come before the focused widget,
        # and would take Ctrl+V from a text field and Escape from a dialog.
        keys = Gtk.ShortcutController(
            propagation_phase=Gtk.PropagationPhase.BUBBLE)
        for trigger, run in (("<Control>v", self._paste_files),
                             ("Escape", lambda: self._set_staged([]))):
            def act(_widget, _args, run=run) -> bool:
                if self.get_visible_dialog() is not None or self.away:
                    return False  # Escape leads back from a page
                run()
                return True

            keys.add_shortcut(Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string(trigger),
                Gtk.CallbackAction.new(act)))
        self.add_controller(keys)

    def _build_ui(self) -> None:
        whole = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(whole)
        self.toast_overlay = Adw.ToastOverlay(vexpand=True)
        whole.append(self.toast_overlay)
        # Below everything else, on every page: what needs attention now.
        self.card = MomentCard(self._on_moment)
        whole.append(self.card)

        send_button = Gtk.Button(
            icon_name="document-send-symbolic",
            tooltip_text="Send Files… (Ctrl+O)",
            action_name="win.send-files")
        menu = Gio.Menu()
        primary = Gio.Menu()
        primary.append("Send Files…", "win.send-files")
        primary.append("Look for Devices Again", "win.look-again")
        menu.append_section(None, primary)
        places = Gio.Menu()
        places.append("Settings", "app.settings")
        places.append("Trusted Devices", "app.trusted")
        places.append("Send with QR Code…", "win.show-qr")
        if not cli._in_flatpak():
            places.append("Direct Mode", "app.direct")
        menu.append_section(None, places)
        about = Gio.Menu()
        about.append("Keyboard Shortcuts", "win.shortcuts")
        about.append("About NearShare", "app.about")
        about.append("Quit", "app.quit")
        menu.append_section(None, about)
        menu_button = Gtk.MenuButton(
            icon_name="open-menu-symbolic", menu_model=menu,
            tooltip_text="Main Menu", primary=True)
        settings_button = Gtk.Button(
            icon_name="emblem-system-symbolic", tooltip_text="Settings (Ctrl+,)",
            action_name="app.settings")

        # The home page is the switch, the devices and the transfers. In a
        # wide window the devices move to a pane of their own on the left,
        # and stay there whatever page is open on the right.
        self._visibility_part = self._build_visibility_group()
        self._build_field()
        rest = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        rest.append(self._build_transfers_group())
        rest.append(self._build_setup_hint())

        def column() -> Gtk.Box:
            return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                           margin_top=8, margin_bottom=18, margin_start=12,
                           margin_end=12)

        def scroller(child: Gtk.Widget) -> Gtk.ScrolledWindow:
            return Gtk.ScrolledWindow(
                child=child, hscrollbar_policy=Gtk.PolicyType.NEVER)

        self._home_column, self._left_column = column(), column()
        self._home_column.append(self._visibility_part)
        self._home_column.append(rest)
        home_scroller = scroller(Adw.Clamp(child=self._home_column,
                                           maximum_size=640))
        self._home_header = Adw.HeaderBar(
            # Not Adw.WindowTitle, which insists on five letters: with large
            # text in a small window the buttons need the room.
            title_widget=Gtk.Label(label="NearShare", css_classes=["title"],
                                   ellipsize=Pango.EllipsizeMode.END,
                                   single_line_mode=True, width_chars=1))
        self._home_header.pack_start(send_button)
        self._home_header.pack_end(menu_button)
        self._home_header.pack_end(settings_button)
        home_view = Adw.ToolbarView(content=home_scroller)
        home_view.add_top_bar(self._home_header)
        self.nav = Adw.NavigationView()
        self.nav.add(Adw.NavigationPage(title="NearShare", tag="home",
                                        child=home_view))
        self.pages = {
            "settings": SettingsPage(self, "Settings", "settings"),
            "trusted": TrustedPage(self, "Trusted Devices", "trusted"),
            "setup": SetupPage(self, "Setup", "setup"),
            "direct": DirectPage(self, "Direct Mode", "direct"),
            "qr": CodePage(self, "QR Code", "qr"),
        }
        for page in self.pages.values():
            self.nav.add(page)
        self.nav.connect("notify::visible-page", self._on_page_changed)

        left_scroller = scroller(self._left_column)
        self._left_header = Adw.HeaderBar(
            title_widget=Adw.WindowTitle(title="Nearby"),
            show_end_title_buttons=False)
        self._left = Adw.ToolbarView(content=left_scroller, hexpand=True,
                                     visible=False)
        self._left.add_top_bar(self._left_header)
        self._line = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL,
                                   visible=False)
        self._nav_clamp = Adw.Clamp(child=self.nav, hexpand=True)
        body = Gtk.Box()
        for widget in (self._left, self._line, self._nav_clamp):
            body.append(widget)
        self.toast_overlay.set_child(body)

        # The switch above the devices, and the margins.
        self.field.follow(home_scroller, lambda: 34 + self._visibility_part
                          .measure(Gtk.Orientation.VERTICAL, -1)[1]
                          - self.card.get_height())
        # The card takes its room from the bottom; the devices stay where
        # they are, and can be scrolled.
        self.field.follow(left_scroller, lambda: 26 - self.card.get_height())
        self._wide: bool | None = None
        self._arrange(False)
        beside = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(
            "min-width: 720sp and min-aspect-ratio: 1/1"))
        # Not in the signal itself: it comes in the middle of a layout.
        beside.connect("apply", lambda _b: GLib.idle_add(
            self._arrange, True, priority=GLib.PRIORITY_HIGH_IDLE))
        beside.connect("unapply", lambda _b: GLib.idle_add(
            self._arrange, False, priority=GLib.PRIORITY_HIGH_IDLE))
        self.add_breakpoint(beside)
        # The service is usually still starting when the window is built
        # (registering on mDNS takes a second or two). Show the state it
        # is heading for rather than an "off" switch that flips itself.
        self.update_visibility(
            self.app.service.visible or self.app.starting_visible)

        # Dropping files anywhere on the window gets them ready; dropping
        # them on a device (which has its own target) sends them there.
        add_file_drop(self.toast_overlay, self.stage_files, self.field)

        self.refresh_setup_status()

    def _arrange(self, wide: bool) -> bool:
        """One pane, or the devices beside everything else."""
        if wide == self._wide:
            return False
        self._wide = wide
        focus = self.get_focus()
        if self.field.get_parent() is not None:
            self.field.get_parent().remove(self.field)
        if wide:
            self._left_column.append(self.field)
        else:
            self._home_column.insert_child_after(self.field,
                                                 self._visibility_part)
        self.field.set_vexpand(wide)
        self._left.set_visible(wide)
        self._line.set_visible(wide)
        self._nav_clamp.set_hexpand(not wide)
        self._nav_clamp.set_maximum_size(400 if wide else 100_000)
        self.nav.set_size_request(340 if wide else -1, -1)
        # Two headers, but one title and one set of window buttons.
        self._home_header.set_show_title(not wide)
        for header in (self._home_header,
                       *(page.header for page in self.pages.values())):
            header.set_show_start_title_buttons(not wide)
        self.field.refit()
        if focus is not None and focus.get_root() is self:
            focus.grab_focus()
        self._sync_sending_moment()
        return False

    @property
    def away(self) -> bool:
        """A page other than the home page is open."""
        page = self.nav.get_visible_page()
        return page is not None and page.get_tag() != "home"

    def _on_page_changed(self, *_args) -> None:
        self._sync_sending_moment()
        self.pages["qr"].on_screen(
            self.nav.get_visible_page() is self.pages["qr"])

    def open_page(self, tag: str) -> None:
        """Go to a page; back leads to where one came from."""
        page = self.nav.get_visible_page()
        if page is not None and page.get_tag() == tag:
            return
        stack = self.nav.get_navigation_stack()
        if any(stack.get_item(i).get_tag() == tag
               for i in range(stack.get_n_items())):
            self.nav.pop_to_tag(tag)
            return
        self.nav.push_by_tag(tag)

    def _build_setup_hint(self) -> Adw.PreferencesGroup:
        """One line on the home page while an optional step is left, until
        it is done or sent away."""
        self.setup_hint = Adw.PreferencesGroup(visible=False)
        row = wrapping(Adw.ActionRow(
            title="Add NearShare to the right-click menu", activatable=True))
        self._setup_hint_row = row
        row.connect("activated", lambda _r: self.open_page("setup"))
        dismiss = Gtk.Button(icon_name="window-close-symbolic",
                             valign=Gtk.Align.CENTER, css_classes=["flat"],
                             tooltip_text="Don't show this again")
        dismiss.connect("clicked", lambda _b: (
            prefs.set_setup_dismissed(True),
            self.setup_hint.set_visible(False)))
        row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        row.add_suffix(dismiss)
        self.setup_hint.add(row)
        return self.setup_hint

    def _on_active_changed(self, *_args) -> None:
        # Back from the terminal, perhaps: tick off what was done there.
        page = self.nav.get_visible_page()
        if self.in_front and page is not None \
                and page.get_tag() == "setup":
            self.refresh_setup_status()

    def refresh_setup_status(self) -> None:
        """Re-check the desktop integration and update the setup page.

        cli.integration_status() shells out to gsettings (and snapctl
        under snap) several times. Run on the GTK thread, as it used to
        be, that delayed the window's first frame; it now runs on a
        worker thread and the page is filled in when the answer is in.
        """
        self.app.asyncio_thread.run_coroutine(
            asyncio.to_thread(cli.integration_status),
            lambda status, exc: (
                log.warning("setup status check failed: %s", exc)
                if exc is not None else self._apply_setup_status(status)))

    def _apply_setup_status(self, status: dict[str, Any]) -> None:
        self.setup_summary = self.pages["setup"].show_status(status)
        self.pages["settings"].setup_link.set_subtitle(self.setup_summary)
        todo = self.pages["setup"].todo
        self._setup_hint_row.set_title(
            "Add NearShare to the right-click menu" if not status["nautilus"]
            else "Finish setting up")
        self._setup_hint_row.set_subtitle(self.setup_summary)
        self.setup_hint.set_visible(bool(todo) and not prefs.setup_dismissed())

    def _build_visibility_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        self.visibility_row = wrapping(Adw.SwitchRow(
            title="Visible to nearby devices"))
        self.visibility_row.set_tooltip_text(
            "When on, nearby phones and laptops with Quick Share open "
            "can see this device and send you files. You can always "
            "send to others, visible or not.")
        self.visibility_row.connect(
            "notify::active", self._on_visibility_switch_toggled)
        self.visibility_row.add_prefix(
            Gtk.Image.new_from_icon_name("network-wireless-symbolic"))
        rename = Gtk.Button(icon_name="document-edit-symbolic",
                            valign=Gtk.Align.CENTER, css_classes=["flat"],
                            tooltip_text="Change the name others see")
        rename.connect("clicked", lambda _b: self.edit_name())
        # Beside the switch, which stays at the edge.
        switch = self.visibility_row.get_activatable_widget()
        self.visibility_row.add_suffix(rename)
        if switch is not None and switch.get_parent() is rename.get_parent():
            rename.insert_before(rename.get_parent(), switch)
        group.add(self.visibility_row)

        # Whether phones notice this computer by themselves; hidden as long
        # as they do. See update_ble_status.
        self._ble_health_row = wrapping(Adw.ActionRow(
            title="Phones need Quick Share open to find this computer",
            subtitle="Bluetooth would let them notice it by themselves",
            activatable=True, visible=False))
        self._ble_health_row.add_prefix(
            Gtk.Image.new_from_icon_name("dialog-information-symbolic"))
        self._ble_health_row.connect("activated",
                                     lambda _r: self.open_page("setup"))
        group.add(self._ble_health_row)
        return group

    def _build_field(self) -> None:
        self.tray = Tray(self._choose_files_to_stage,
                         lambda: self._set_staged([]), self._show_qr)
        self.field = NearbyField(self.tray)
        # Discovery has no "I've started looking and found nothing yet"
        # event (mdns.Browser only calls back on an actual change), so the
        # difference between searching and nobody there is a few seconds.
        placeholder, self._set_searching, self._set_files_ready = empty_state(
            self._look_again, self._show_qr,
            None if cli._in_flatpak() else lambda: self.open_page("direct"))
        self.field.set_placeholder(placeholder)
        self.devices = DeviceList(self.field, self._on_peer_activated,
                                  self._send_chosen, self._trust_device)
        self._settle_source = settle(8, self._on_search_settled)

    def _on_search_settled(self) -> None:
        self._settle_source = 0
        self._set_searching(False)

    def _look_again(self) -> None:
        self._come_home()
        if self._settle_source:
            self.field.ping(times=3)
            return  # already looking
        self._set_searching(True)
        self.field.ping(times=3)
        self._settle_source = settle(8, self._on_search_settled)

        def after(_result, exc: BaseException | None) -> None:
            if exc is not None:
                self.toast(f"Couldn't look for devices: {describe_error(exc)}")

        self.app.asyncio_thread.run_coroutine(
            self.app.service.look_again(), after)

    def _build_transfers_group(self) -> Adw.PreferencesGroup:
        self.transfers_group = Adw.PreferencesGroup(title="Transfers",
                                                    visible=False)
        self._clear_button = Gtk.Button(
            label="Clear", valign=Gtk.Align.CENTER, css_classes=["flat"],
            tooltip_text="Remove finished transfers from this list",
            action_name="win.clear-transfers", visible=False)
        self.transfers_group.set_header_suffix(self._clear_button)
        return self.transfers_group

    def update_ble_status(self, ble_status: str) -> None:
        # The technical reason is in About, under Troubleshooting. Only the
        # snap can do something about it from here.
        self._ble_health_row.set_visible(
            ble_status.startswith("unavailable")
            and bool(os.environ.get("SNAP")))

    def edit_name(self) -> None:
        self.open_page("settings")
        row = self.pages["settings"].name_row
        idle(lambda: (row.grab_focus(), row.select_region(0, -1)))

    def _show_shortcuts(self) -> None:
        group = Gtk.ShortcutsGroup(visible=True)
        for keys, title in (
                ("<Control>o", "Choose files to send"),
                ("<Control>v", "Get copied files ready to send"),
                ("Escape", "Put the files away, or go back"),
                ("F5", "Look for devices again"),
                ("Menu", "More for the selected device"),
                ("<Alt>a", "Accept"), ("<Alt>d", "Decline"),
                ("<Control>comma", "Settings"),
                ("<Alt>Left", "Back"),
                ("<Control>w", "Close the window"),
                ("<Control>q", "Quit")):
            group.add_shortcut(Gtk.ShortcutsShortcut(
                accelerator=keys, title=title, visible=True))
        section = Gtk.ShortcutsSection(section_name="all", visible=True,
                                       max_height=12)
        section.add_group(group)
        window = Gtk.ShortcutsWindow(modal=True, transient_for=self)
        window.add_section(section)
        window.present()

    # ---------------------------------------------------------- lifecycle

    def _on_close_request(self, _window: Adw.ApplicationWindow) -> bool:
        self.pages["settings"].apply_name()
        if self.nav.get_visible_page() is self.pages["qr"]:
            self.pages["qr"].stop()  # out of sight, out of use
            self.nav.pop_to_tag("home")
        self.set_visible(False)
        self.app.window_closed()
        return True  # the application decides whether to go on

    @property
    def in_front(self) -> bool:
        """Whether the person is looking at it. GTK 4.14 calls a window
        active that has never been on screen."""
        return self.get_visible() and self.is_active()

    @property
    def busy(self) -> bool:
        return bool(self._active or self._questions)

    # --------------------------------------------------------- visibility

    def update_visibility(self, visible: bool) -> None:
        self._updating_visibility_switch = True
        try:
            self.visibility_row.set_active(visible)
        finally:
            self._updating_visibility_switch = False
        name = announced_name(self.app.service.device_name)
        self.field.set_visible_to_others(visible)
        self.visibility_row.set_subtitle(esc(
            f"As {name}" if visible
            else "Hidden: you can send, but not receive"))
        self.pages["settings"].show_visible(visible)

    def update_device_name(self, name: str) -> None:
        self.update_visibility(self.visibility_row.get_active())

    def _on_visibility_switch_toggled(self, row: Adw.SwitchRow, _pspec) -> None:
        if self._updating_visibility_switch:
            return  # programmatic update from on_visibility_changed, not a click
        wanted = row.get_active()
        self.app.asyncio_thread.run_coroutine(
            self.app.service.set_visible(wanted))

    # ------------------------------------------------------------- peers

    def update_peers(self, peers: dict[str, Peer]) -> None:
        before = set(self.devices.peers)
        self.devices.update(peers)
        self._sync_devices()
        self._sync_staged_hint()
        new = [p.device_name for k, p in peers.items() if k not in before]
        if new and self.in_front:
            announce(self.field, f"{', '.join(new)} nearby")

    def _sync_devices(self) -> None:
        """Show on each device what is going on with it."""
        for key, button in self.devices.buttons.items():
            row = next((r for r in self._active.values()
                        if r.device == self.devices.peers[key].device_name),
                       None)
            if row is None:
                name = self.devices.peers[key].device_name
                asking = any(r is not None and r.device_name == name
                             for _set, r in self._questions.values())
                button.set_status("Wants to send" if asking else None)
            elif row.done:
                verb = "Receiving" if row.receiving else "Sending"
                button.set_status(f"{verb} {row.fraction:.0%}", row.fraction)
            else:
                button.set_status("Waiting…", 0.0)

    # ------------------------------------------------------- choosing files

    def _sendable(self, paths: list[Path]) -> list[Path]:
        """Drop what cannot be sent, telling the user why."""
        files, rejected = split_sendable(paths)
        if rejected:
            if any(p.is_dir() for p in rejected):
                self.toast("Folders can't be sent — compress the folder "
                           "into a .zip first")
            else:
                self.toast(f"Couldn't read {describe_files(rejected)}")
        return files

    def stage_files(self, paths: list[Path]) -> None:
        """Have files ready to send. Always waits for a device to be
        picked, even with a single one around: that one may belong to
        somebody else."""
        files = self._sendable(paths)
        if files:
            if self.nav.get_visible_page() is not self.pages["qr"]:
                self._come_home()  # to pick a device
            self._set_staged(self._staged + [f for f in files
                                             if f not in self._staged])

    def _set_staged(self, files: list[Path]) -> None:
        self._staged = files
        self.devices.set_files(files)
        self._set_files_ready(bool(files))
        self._sync_staged_hint()
        self.pages["qr"].files_changed(files)

    def _sync_staged_hint(self) -> None:
        self.tray.set_files(self._staged,
                            "pick a device" if self.devices.peers
                            else "waiting for a device")

    def _paste_files(self) -> None:
        clipboard = self.get_clipboard()
        if not clipboard.get_formats().contain_gtype(Gdk.FileList):
            self.toast("Copy some files first, then paste them here")
            return

        def after(source: Gdk.Clipboard, result: Gio.AsyncResult) -> None:
            try:
                value = source.read_value_finish(result)
            except GLib.Error as exc:
                self.toast(f"Couldn't paste: {exc.message}")
                return
            self.stage_files([Path(f.get_path()) for f in value.get_files()
                              if f.get_path()])

        clipboard.read_value_async(Gdk.FileList, GLib.PRIORITY_DEFAULT, None,
                                   after)

    def _choose_files(self, title: str,
                      on_files: Callable[[list[Path]], None]) -> None:
        dialog = Gtk.FileDialog(title=title, modal=True)

        def on_chosen(source: Gtk.FileDialog, result: Gio.AsyncResult,
                      _data=None) -> None:
            try:
                files = source.open_multiple_finish(result)
            except GLib.Error:
                return  # user cancelled
            paths = [Path(f.get_path()) for f in files if f.get_path()]
            if paths:
                on_files(paths)

        dialog.open_multiple(self, None, on_chosen)

    def _come_home(self) -> None:
        """Where the devices are, unless they are in view beside the page."""
        if self.away and not self._wide:
            self.nav.pop_to_tag("home")

    def _choose_files_to_stage(self) -> None:
        self._choose_files("Choose Files to Send", self.stage_files)

    def _on_peer_activated(self, key: str) -> None:
        peer = self.devices.peers.get(key)
        if peer is None:
            return  # peer vanished between click and callback
        if self._staged:
            files = self._staged
            self._set_staged([])
            self._start_send(peer, files)
            return
        self._choose_files(
            f"Send Files to {peer.device_name}",
            lambda paths: self._send_chosen(key, paths))

    def _send_chosen(self, key: str, paths: list[Path]) -> None:
        peer = self.devices.peers.get(key)
        files = self._sendable(paths)
        if not files:
            return
        if peer is None:
            # The device went away while the file chooser was open; keep
            # the selection rather than making the user pick it again.
            self._set_staged(files)
            self.toast("That device is no longer nearby")
            return
        if files == self._staged:
            self._set_staged([])  # dragged from the tray onto the device
        self._start_send(peer, files)

    def _start_send(self, peer: Peer, files: list[Path]) -> None:
        if any(not r.receiving and r.device == peer.device_name
               for r in self._active.values()):
            self._set_staged(files)
            self.toast(f"Still sending to {peer.device_name}")
            return
        session = self.app.service.new_session_id()
        self._add_send_row(session, peer, files)

        def after(_result, exc: BaseException | None) -> None:
            # Normally the service's Events callbacks have reported the
            # outcome; this is a backstop for anything outside that path.
            if exc is not None and session in self._active:
                self.on_transfer_error(session, peer.device_name,
                                       describe_error(exc))

        self.app.asyncio_thread.run_coroutine(
            self.app.service.send_files(peer, files, session), after)

    def _show_qr(self) -> None:
        """For a phone that does not show up. The files come first, see
        qrpanel.py; the button says so while there are none."""
        if self._staged:
            self.open_page("qr")
            return

        def chosen(paths: list[Path]) -> None:
            self.stage_files(paths)
            if self._staged:
                self.open_page("qr")

        self._choose_files("Choose Files for the QR Code", chosen)

    def _add_send_row(self, session: str, peer: Peer,
                      files: list[Path], by_code: bool = False) -> None:
        def retry(row: _TransferRow) -> None:
            # The same device may be back under another address by now.
            now = next((p for p in self.devices.peers.values()
                        if p.device_name == peer.device_name), None)
            still_there = self._sendable(files)
            if not still_there:
                return
            self._remove_row(row)
            if now is None or by_code:
                # Perhaps it never was visible and only scanned a code; that
                # code is used up.
                self._set_staged(still_there)
                self.open_page("qr")
            else:
                self._start_send(now, still_there)

        self._add_row(session, _TransferRow(
            self.transfers_group, peer.device_name, False,
            [f.name for f in files], total_size(files),
            lambda _r: self._cancel(session), self._remove_row, retry,
            peer.device_type))

    def on_pin(self, session: str, device: str, pin: str) -> None:
        """An outgoing connection finished its key exchange: show the PIN
        the other person is being asked to check."""
        row = self._active.get(session)
        if row is not None and session in self._trusted:
            # It has proved who it is; the PIN is only for the case that
            # this computer is not trusted over there.
            row.set_waiting_text(f"Trusted device · PIN {pin} if it asks")
        elif row is not None:
            row.set_waiting_text(f"PIN {pin} · Waiting for the other side")
            self._pins[session] = (pin, device)
            self._sync_pin()

    def _sync_pin(self) -> None:
        if self._pins:
            self.tray.show_pin(*list(self._pins.values())[-1])
        elif self.tray.pin_shown:
            self.tray.hide_pin()

    # --------------------------------------------------------- transfers

    def _add_row(self, session: str, row: _TransferRow) -> None:
        row.session = session
        self._active[session] = row
        self._sync_transfers()

    def _cancel(self, session: str) -> None:
        row = self._active.get(session)
        if row is None:
            return
        self.app.progress.drop(session)
        self.app.asyncio_thread.loop.call_soon_threadsafe(
            self.app.service.cancel_session, session)
        row.mark_cancelled()
        self.card.drop(session)
        self._retire(session)

    def _retire(self, session: str) -> None:
        """Move a finished transfer to the capped list of old ones."""
        self._completed.append(self._active.pop(session))
        self._trusted.discard(session)
        while len(self._completed) > 5:
            self._completed.pop(0).remove()
        if self._pins.pop(session, None):
            self._sync_pin()
        self._sync_transfers()

    def _remove_row(self, row: _TransferRow) -> None:
        self._completed.remove(row)
        row.remove()
        self._sync_transfers()

    def _clear_finished(self) -> None:
        for row in self._completed:
            row.remove()
        self._completed.clear()
        self._sync_transfers()

    def _sync_transfers(self) -> None:
        # What the card below shows is not said a second time in the list.
        shown = [row for session, row in self._rows()
                 if session != self.card.current]
        for _session, row in self._rows():
            row.row.set_visible(row in shown)
        self.transfers_group.set_visible(bool(shown))
        self._clear_button.set_visible(
            any(row.finished for row in shown))
        self._sync_devices()
        self.app.transfers_changed()

    def _rows(self) -> list[tuple[str, _TransferRow]]:
        return [*self._active.items(),
                *((row.session, row) for row in self._completed)]

    def on_progress(self, session: str, done: int, total: int) -> None:
        row = self._active.get(session)
        if row is None:
            return
        row.update_progress(done, total)
        if self._pins.pop(session, None):
            self._sync_pin()  # accepted: the PIN has done its work
        self._sync_devices()
        if row.receiving:
            self._show_receiving(row)
        else:
            self._sync_sending_moment()

    def on_transfer_complete(self, session: str, device: str,
                             paths: list[Path]) -> None:
        row = self._active.get(session)
        if row is None:
            return  # a text-only transfer: show_text already told the user
        row.mark_complete(paths)
        self._retire(session)
        folder = paths[0].parent if row.receiving and paths else None
        if folder is not None:
            title = f"Saved in {folder.name or folder}"
            detail = f"{row.what} from {row.device}"
            buttons = [Button("_Show in Files", lambda: (
                _show_in_files(paths), self.card.drop(session)))]
            if row.can_open:
                buttons.insert(0, Button("_Open", lambda: (
                    _launch(paths[0]), self.card.drop(session)),
                    "suggested-action"))
        else:
            title, detail, buttons = f"Sent to {row.device}", row.what, []
        self.card.put(session, Moment(
            row.device, title, detail, row.device_type, fraction=1.0,
            buttons=[*buttons, Button("Done", lambda: self.card.drop(session))],
            fades=True))
        # The window is usually closed or behind something else when a
        # phone finishes sending: say so where it will be seen. And always
        # when nobody was asked.
        if (row.trusted and row.receiving) or not self.in_front:
            self.app.notifier.show(
                session, title, detail,
                [("open", "Open")] * bool(folder and row.can_open)
                + [("folder", "Show in Files")] * bool(folder))
        else:
            self.app.notifier.withdraw(session)
        self._offer_due = prefs.keep_running() is None

    def _show_receiving(self, row: _TransferRow) -> None:
        self.card.put(row.session, Moment(
            row.device, f"Receiving {row.what}", row.progress_text,
            row.device_type, fraction=row.fraction,
            buttons=[Button("Cancel", lambda: self._cancel(row.session))]))

    def _sync_sending_moment(self) -> None:
        """Sending is shown on the device itself and in the list. While a
        page covers both, the card shows it."""
        covered = self.away and not self._wide
        for session, row in list(self._active.items()):
            if row.receiving:
                continue
            if not covered:
                self.card.drop(session)
                continue
            pin = self._pins.get(session, ("", ""))[0]
            self.card.put(session, Moment(
                row.device, f"Sending {row.what}",
                f"to {row.device}" if pin else row.progress_text,
                row.device_type, pin=pin, fraction=row.fraction,
                note="Accept on the other device if it shows the same PIN."
                if pin else "",
                buttons=[Button("Cancel",
                                lambda session=session: self._cancel(session))]))

    def _on_moment(self, key: str | None) -> None:
        """Another Moment is on the card, or none."""
        self._sync_transfers()
        if key is None and self._offer_due and self.is_visible():
            self._offer_due = False
            self._offer_background()

    def _offer_background(self) -> None:
        """Once, after the first transfer that worked. Never on by itself."""
        def answer(keep: bool) -> None:
            self.app.set_keep_running(keep)
            self.card.drop("background")

        self.card.put("background", Moment(
            announced_name(self.app.service.device_name),
            "Keep NearShare running?",
            "Then others can send you files also after you close this window. "
            + self.app.background_note(), 3,
            buttons=[Button("_Keep Running", lambda: answer(True),
                            "suggested-action"),
                     Button("_Not Now", lambda: answer(False))]))

    def on_transfer_error(self, session: str, device: str,
                          message: str) -> None:
        question = self._questions.pop(session, None)
        row = self._active.get(session)
        if row is not None:
            row.mark_error(message)
            self._retire(session)
        elif question is None and session not in self._pairing:
            # A connection that never got as far as asking. Reporting those
            # would let anybody on the network put messages on this screen.
            return
        self._pairing.discard(session)
        if question is not None:
            question[0](False)
        # The question is void, and so is its notification.
        self.app.notifier.withdraw(session)
        verb = "receive from" if row is None and question is not None \
            or row is not None and row.receiving else "send to"
        if row is None and (question is None or question[1] is None):
            title = f"{device} is not trusted"
        else:
            title = f"Couldn't {verb} {device}"
        buttons = [Button("Close", lambda: self.card.drop(session))]
        if row is not None and row.can_retry:
            buttons.insert(0, Button("_Try Again", lambda: (
                self.card.drop(session), row.retry()), "suggested-action"))
        text = message[:1].upper() + message[1:].rstrip(".") + "."
        self.card.put(session, Moment(
            device, title, text, row.device_type if row else 0,
            buttons=buttons))
        if row is not None and not self.in_front:
            self.app.notifier.show(session, title, text)

    # --------------------------------------------------- trusted devices

    def _trust_device(self, key: str) -> None:
        peer = self.devices.peers.get(key)
        if peer is None:
            return
        if peer.device_type in (1, 2):
            self.open_page("trusted")  # says why phones cannot be
            return
        session = self.app.service.new_session_id()
        self._pairing.add(session)
        self.toast(f"Asking {peer.device_name}…")
        self.app.asyncio_thread.run_coroutine(
            self.app.service.pair(peer, session),
            lambda _result, _exc: None)  # reported through the events

    def _ask(self, session: str, moment: Moment, yes: str, no: str,
             set_result: Callable[[bool], None],
             request: TransferRequest | None = None,
             style: str = "suggested-action") -> None:
        """Put a question on the card, and into a notification if the window
        is not in front. The window never comes up by itself."""
        self._questions[session] = (set_result, request)
        moment.question = True
        moment.buttons = [
            Button(yes, lambda: self.answer(session, True), style, True),
            Button(no, lambda: self.answer(session, False))]
        self.card.put(session, moment)
        if not self.in_front:
            quiet = self.app.notifier.quiet()
            self.app.notifier.show(
                session, moment.title,
                "\n".join(filter(None, (
                    moment.detail, moment.warning,
                    f"PIN {moment.pin}. {moment.note}"))),
                [("yes", yes.replace("_", "")), ("no", no.replace("_", ""))],
                NORMAL if quiet else CRITICAL, stays=True)
        self.app.transfers_changed()

    def answer(self, session: str, yes: bool) -> None:
        """From the card or the notification, whichever comes first."""
        entry = self._questions.pop(session, None)
        if entry is None:
            return
        set_result, request = entry
        self.app.notifier.withdraw(session)
        if yes and request is not None and request.files:
            self._receiving_row(session, request, request.device_name)
        else:
            self.card.drop(session)
            if not yes:
                self._pairing.discard(session)
        set_result(yes)
        self.app.transfers_changed()

    def show_pair_request(self, session: str, request: PairRequest,
                          set_result: Callable[[bool], None]) -> None:
        name = request.device_name

        def answered(yes: bool) -> None:
            if yes:
                self.toast(f"Now agree on {name} as well")
            set_result(yes)

        self._ask(session, Moment(
            name, f"Trust {name}?",
            "From then on, each saves the other's files without asking.", 3,
            pin=request.pin, note="Only if the other computer shows the same "
            "PIN. Agree there too."), "_Trust", "_Cancel", answered)

    def on_paired(self, session: str, device: TrustedDevice) -> None:
        self._pairing.discard(session)
        self.card.put(session, Moment(
            device.label, f"{device.label} is trusted",
            "Files from it are saved without asking.", 3, fades=True,
            buttons=[Button("Done", lambda: self.card.drop(session))]))
        self.pages["trusted"].refresh()

    def show_unproven(self, session: str, device: str, pin: str,
                      set_result: Callable[[bool], None]) -> None:
        """Sending to a name on the list, but it is not that device, or not
        with the key it had."""
        self._ask(session, Moment(
            device, f"Is this your {device}?",
            "You trust a device with this name, but this one could not prove "
            "to be it. Nothing has been sent.", self._kind(device),
            pin=pin, note="Send only if it shows the same PIN."),
            "_Send Anyway", "_Cancel", set_result, style="destructive-action")

    def on_trusted(self, session: str) -> None:
        self._trusted.add(session)
        if session in self._active:
            self._active[session].trusted = True

    def on_auto_accept(self, session: str, request: TransferRequest) -> None:
        """A trusted device sends something: no question."""
        self._trusted.add(session)
        if request.files:
            self._receiving_row(session, request, request.trusted.label)
            self._active[session].trusted = True

    # ---------------------------------------------------- incoming request

    def _kind(self, name: str) -> int:
        return next((p.device_type for p in self.devices.peers.values()
                     if p.device_name == name), 0)

    def show_transfer_request(self, session: str, request: TransferRequest,
                              set_result: Callable[[bool], None]) -> None:
        """Runs on the GTK thread (see _events_for: the async core callback
        marshals here via idle()). `set_result(bool)` is the thread-safe
        setter from bridge_future_to_asyncio that resumes the awaiting
        coroutine on the asyncio thread."""
        size = human_size(request.total_size).replace(" ", "\u00a0")
        what = (f"{describe_contents([f.name for f in request.files])} "
                f"({size})"
                if request.files else "a piece of text")
        self._ask(session, Moment(
            request.device_name, f"{request.device_name} wants to send you "
            f"{what}", f"“{request.text_preview}”" if request.text_preview
            else "", request.device_type or self._kind(request.device_name),
            pin=request.pin,
            note="Accept only if the other device shows the same PIN.",
            warning="You trust a device with this name, but this one could "
                    "not prove to be it." if request.unproven_name else "",
            files=[(f.name, human_size(f.size)) for f in request.files]),
            "_Accept", "_Decline", set_result, request)

    def _receiving_row(self, session: str, request: TransferRequest,
                       name: str) -> None:
        row = _TransferRow(
            self.transfers_group, name, True,
            [f.name for f in request.files], request.total_size,
            lambda _r: self._cancel(session), self._remove_row,
            device_type=request.device_type or self._kind(request.device_name))
        row.session = session
        self._show_receiving(row)
        self._add_row(session, row)

    # ------------------------------------------------------------- text

    def show_text(self, session: str, device: str, text: str) -> None:
        # GTK's text cannot hold NUL, and ends at the first one.
        text = text.replace("\0", "")
        link = text.strip()
        is_link = (link.startswith(("http://", "https://"))
                   and not any(c.isspace() for c in link))
        key = f"text-{session}"

        def done(run: Callable[[], Any] | None = None) -> None:
            if run is not None:
                run()
            self.card.drop(key)

        buttons = [Button("_Copy", lambda: done(lambda: self.copy(text)),
                          "suggested-action"),
                   Button("Close", done)]
        if is_link:
            buttons.insert(1, Button("_Open Link", lambda: done(
                lambda: Gtk.UriLauncher.new(link).launch(self, None, None))))
        self.card.put(key, Moment(device, f"Text from {device}",
                                  device_type=self._kind(device), text=text,
                                  buttons=buttons))
        self._trusted.discard(session)
        if not self.in_front:
            self.app.notifier.show(key, f"Text from {device}",
                                   clean_text(text, 200))

    def open_received(self, session: str, folder: bool) -> None:
        """Open or Show in Files, pressed on the notification."""
        row = next((r for r in self._completed if r.session == session), None)
        if row is None or not row.paths:
            return
        if folder or not row.can_open:
            _show_in_files(row.paths)
        else:
            _launch(row.paths[0])
        self.card.drop(session)

    def copy(self, text: str) -> None:
        self.get_clipboard().set(text)
        self.toast("Copied")

    # -------------------------------------------------------------- misc

    def toast(self, message: str) -> None:
        # Messages carry device and file names, which are not markup.
        self.toast_overlay.add_toast(Adw.Toast(title=message,
                                               use_markup=False))


class NearShareApplication(Adw.Application):
    """Owns the service, the asyncio background thread, and the hotspot;
    the window is created lazily and hidden (not destroyed) on close so
    the service keeps running -- `app.hold()` is what keeps the process
    alive with zero windows open."""

    def __init__(self) -> None:
        super().__init__(
            application_id=BUS_ID,
            flags=Gio.ApplicationFlags.HANDLES_OPEN if BUS_ID else
            Gio.ApplicationFlags.HANDLES_OPEN
            | Gio.ApplicationFlags.NON_UNIQUE)
        self.asyncio_thread = AsyncioThread()
        self.hotspot = Hotspot()
        self.service: NearShareService | None = None
        self.window: NearShareWindow | None = None
        self._start_hidden = False
        self._start_error = ""
        # Started without a window, at login: goes on whatever the setting.
        self._in_background = False
        self.notifier = Notifier(self._on_notification)
        self.top_bar = TopBarIcon(self._on_top_bar, lambda _available: self._place_changed())
        self._hide_timer = self._leave_timer = 0
        self._token = ""
        # True from launch until the service has finished starting.
        self.starting_visible = True
        # Progress arrives once per 512 KB chunk on the asyncio thread;
        # the window only needs the latest figure a few times a second.
        self.progress = Coalescer(self._deliver_progress)

        self.add_main_option(
            "background", ord("b"), GLib.OptionFlags.NONE,
            GLib.OptionArg.NONE,
            "Start without showing the window (used by Start at login)",
            None)
        self.add_main_option(
            "version", ord("v"), GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
            "Print the version and exit", None)

        for name, param, handler in (
            ("quit", None, lambda *_: self.quit()),
            ("present", None, lambda *_: self.activate()),
            ("about", None, lambda *_: self._show_about()),
            *((tag, None, lambda *_, tag=tag: self.show_page(tag))
              for tag in ("settings", "trusted", "setup", "direct")),
        ):
            action = Gio.SimpleAction.new(
                name, GLib.VariantType.new(param) if param else None)
            action.connect("activate", handler)
            self.add_action(action)
        self.set_accels_for_action("app.quit", ["<primary>q"])
        self.set_accels_for_action("app.settings", ["<primary>comma"])
        self.set_accels_for_action("win.shortcuts", ["<primary>question"])
        self.set_accels_for_action("win.send-files", ["<primary>o"])
        self.set_accels_for_action("win.look-again", ["<primary>r", "F5"])
        self.set_accels_for_action("window.close", ["<primary>w"])

    def do_handle_local_options(self, options: GLib.VariantDict) -> int:
        if options.contains("version"):
            print(f"NearShare {__version__}")
            return 0
        if options.contains("background"):
            # Asked to start hidden. If NearShare is already running that
            # request is already satisfied: exit without activating, which
            # would otherwise raise the running instance's window.
            try:
                self.register(None)
            except GLib.Error as exc:
                log.debug("could not register on the session bus: %s", exc)
            else:
                if self.get_is_remote():
                    return 0
            self._start_hidden = self._in_background = True
        return -1  # carry on with normal startup

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        self.asyncio_thread.start()

        self.service = NearShareService(
            device_name=prefs.device_name(),
            download_dir=prefs.download_dir())
        self.service.events_for = self._events_for
        self.service.on_visibility_changed = lambda visible: idle(
            self._visibility_changed, visible)
        self.service.on_show = lambda files, token: idle(
            self.show, files, token)
        self.service.on_peers_changed = lambda peers: idle(
            self._with_window(lambda w: w.update_peers(peers)))

        def after_start(_result, exc: BaseException | None) -> None:
            self.starting_visible = False
            if isinstance(exc, AlreadyRunning):
                # Started from another session bus or another package: the
                # one that runs takes over.
                hand_over([])
                idle(self.quit)
                return
            if exc is not None:
                log.error("service failed to start: %s", exc)
                self._start_error = (
                    f"NearShare couldn't start: {describe_error(exc)}")
                idle(self._with_window(lambda w: (
                    w.update_visibility(False),
                    w.toast(self._start_error))))
                return
            idle(self._with_window(
                lambda w: w.update_ble_status(self.service.ble_status)))
            self.transfers_changed()

        self.asyncio_thread.run_coroutine(
            self.service.start(visible=True), after_start)
        # Keep the process alive even with zero windows open (window
        # close hides rather than destroys; the service must keep
        # serving the control socket for the CLI regardless).
        self.hold()
        if self.keeps_running:
            self.top_bar.start()

    def _events_for(self, session: str) -> Events:
        """The core's callbacks for one transfer, brought to this thread."""
        def finished(method: str, device: str, value: Any) -> None:
            self.progress.drop(session)
            idle(self._with_window(
                lambda w: getattr(w, method)(session, device, value)))

        return Events(
            on_transfer_request=lambda request: self._ask_window(
                "show_transfer_request", session, request),
            on_progress=lambda _dev, done, total: self.progress.push(
                session, (done, total)),
            on_complete=lambda dev, paths: finished(
                "on_transfer_complete", dev, paths),
            on_error=lambda dev, err: finished("on_transfer_error", dev, err),
            on_text=lambda dev, text: idle(
                self._with_window(lambda w: w.show_text(session, dev, text),
                                  True)),
            on_pin=lambda dev, pin: idle(
                self._with_window(lambda w: w.on_pin(session, dev, pin))),
            on_trusted=lambda _dev, _who: idle(
                self._with_window(lambda w: w.on_trusted(session))),
            on_auto_accept=lambda request: idle(
                self._with_window(lambda w: w.on_auto_accept(session, request),
                                  True)),
            on_unproven=lambda dev, pin: self._ask_window(
                "show_unproven", session, dev, pin),
            on_pair_request=lambda request: self._ask_window(
                "show_pair_request", session, request),
            on_paired=lambda device: idle(
                self._with_window(lambda w: w.on_paired(session, device))))

    def do_open(self, files: list[Gio.File], _n_files: int,
                _hint: str) -> None:
        """`nearshare gui FILE...`, "Open With", or a drop on the icon."""
        self._start_hidden = False
        self.activate()
        paths = [Path(f.get_path()) for f in files if f.get_path()]
        if paths:
            self.window.stage_files(paths)

    def do_activate(self) -> None:
        # Icon association on GNOME/Wayland comes from the .desktop file
        # matching APP_ID; the explicit default covers X11 and non-GNOME.
        Gtk.Window.set_default_icon_name(APP_ID)
        if BUS_ID is None:
            GLib.set_prgname(APP_ID)  # what GTK tells the desktop instead
        if self._start_hidden:
            # Started at login: no window until somebody opens it or a
            # transfer needs one. That saves the memory and the work.
            self._start_hidden = False
            return
        self._need_window().present()

    def _need_window(self) -> NearShareWindow:
        if self.window is None:
            install_css()
            self.window = NearShareWindow(self)
            # What it missed while it did not exist.
            if self.service.browser.peers:
                self.window.update_peers(dict(self.service.browser.peers))
            self.window.update_ble_status(self.service.ble_status)
            if self._start_error:
                self.window.toast(self._start_error)
        return self.window

    # ------------------------------------------------- in the background

    @property
    def keeps_running(self) -> bool:
        return bool(prefs.keep_running()) or self._in_background

    def set_keep_running(self, keep: bool) -> None:
        prefs.set_keep_running(keep)
        if not keep:
            self._in_background = False
            try:
                if self.starts_at_login():
                    self.set_start_at_login(False)
            except OSError as exc:
                log.warning("cannot remove the login entry: %s", exc)
        if keep:
            self.top_bar.start()
            if cli._in_flatpak():
                request_background(session_bus(), False, lambda *_: None)
        else:
            self.top_bar.stop()
        self.transfers_changed()

    def set_start_at_login(self, on: bool) -> None:
        """Raises OSError if it cannot be done."""
        if not cli._in_flatpak():
            autostart.set_enabled(on)
            return

        def answered(_background: bool, login: bool) -> None:
            prefs.put("start_at_login", login or None)
            if self.window is not None:
                self.window.pages["settings"].refresh()
                if on and not login:
                    self.window.toast("Your desktop did not allow that")

        request_background(session_bus(), on, answered)

    def starts_at_login(self) -> bool:
        return bool(prefs.get("start_at_login")) if cli._in_flatpak() \
            else autostart.enabled()

    def background_note(self) -> str:
        """Where to find NearShare while its window is closed."""
        if cli._in_flatpak() and not self.top_bar.desktop_has_place():
            return ("Your desktop lists it under Background Apps in the "
                    "quick settings.")
        if self.top_bar.desktop_has_place():
            return "Its icon stays in the top bar."
        return ("Your desktop has no place for an icon. Open NearShare again "
                "to see it, or to quit.")

    def _place_changed(self) -> None:
        if self.window is not None:
            self.window.pages["settings"].refresh()

    def window_closed(self) -> None:
        """Stop, unless told to go on. A transfer is finished first, and its
        notification keeps working for a while."""
        self.transfers_changed()
        if self.keeps_running:
            return
        if not self.window.busy:
            self.quit()
        elif not self._leave_timer:
            self._leave_timer = GLib.timeout_add_seconds(600, self._leave)

    def _leave(self) -> bool:
        if self.window.get_visible() or self.keeps_running:
            self._leave_timer = 0
            return False
        if not self.window.busy:
            self.quit()
        return True

    def transfers_changed(self) -> None:
        """Something began, ended, or waits: the icon says so, and with the
        window closed this may be the moment to stop."""
        window = self.window
        waiting = ""
        if window is not None:
            if window.card.questions:
                moment = window.card.moments[window.card.current]
                waiting = moment.title if moment.question else ""
        self.top_bar.update(State(
            visible=bool(self.service and self.service.visible),
            busy=bool(window and window._active), waiting=waiting))

    def _visibility_changed(self, visible: bool) -> None:
        if self.window is not None:
            self.window.update_visibility(visible)
        self.plan_hiding()
        self.transfers_changed()

    def plan_hiding(self) -> None:
        """Stay visible only for as long as the person has chosen."""
        if self._hide_timer:
            GLib.source_remove(self._hide_timer)
            self._hide_timer = 0
        minutes = prefs.visible_minutes()
        if minutes and self.service is not None and self.service.visible:
            def hide() -> bool:
                self._hide_timer = 0
                self.set_visible(False)
                return False

            self._hide_timer = GLib.timeout_add_seconds(minutes * 60, hide)

    def set_visible(self, visible: bool) -> None:
        self.asyncio_thread.run_coroutine(self.service.set_visible(visible))

    def _on_top_bar(self, action: str) -> None:
        verb, _, value = action.partition(":")
        if verb == "token":
            self._token = value
        elif verb == "visible":
            self.set_visible(not self.service.visible)
        elif verb == "quit":
            self.quit()
        elif verb == "received":
            # Not there before the first file has arrived.
            self.service.download_dir.mkdir(parents=True, exist_ok=True)
            _open_folder(self.service.download_dir)
        else:
            self.show([], self._take_token())
            if verb == "send":
                self.window.activate_action("win.send-files", None)
            elif verb == "settings":
                self.window.open_page("settings")

    def _on_notification(self, key: str, action: str, token: str) -> None:
        window = self._need_window()
        if action in ("yes", "no"):
            window.answer(key, action == "yes")
        elif action in ("open", "folder"):
            window.open_received(key, action == "folder")
        else:
            self.show([], token)

    def _take_token(self) -> str:
        token, self._token = self._token, ""
        return token

    def show(self, files: list[str], token: str = "") -> None:
        """Bring the window up, asked for by a second start, the icon or a
        notification; the token is the desktop's permission to do so."""
        window = self._need_window()
        if token:
            window.set_startup_id(token)
        window.present()
        if files:
            window.stage_files([Path(f) for f in files])

    def show_page(self, tag: str) -> None:
        self.show([])
        self.window.open_page(tag)

    def do_shutdown(self) -> None:
        self.top_bar.stop()
        self.notifier.withdraw_all()  # nobody is left to press for
        if self.hotspot.active:
            fut = self.asyncio_thread.run_coroutine(self.hotspot.stop())
            try:
                fut.result(timeout=5)
            except Exception as exc:  # best-effort on the way out
                log.warning("hotspot teardown on shutdown: %s", exc)
        if self.service is not None:
            fut = self.asyncio_thread.run_coroutine(self.service.stop())
            try:
                fut.result(timeout=5)
            except Exception as exc:
                log.warning("service stop on shutdown: %s", exc)
        self.asyncio_thread.stop()
        Adw.Application.do_shutdown(self)

    # ------------------------------------------------------------ actions

    def rename_device(self, name: str) -> None:
        def after(_result, exc: BaseException | None) -> None:
            if self.window is None:
                return
            if exc is not None:
                self.window.toast(f"Couldn't rename this device: {exc}")
            else:
                self.window.update_device_name(name)

        self.asyncio_thread.run_coroutine(
            self.service.set_device_name(name), after)

    def _show_about(self) -> None:
        self.activate()
        if os.environ.get("SNAP"):
            build = f"snap (revision {os.environ.get('SNAP_REVISION', '?')})"
        elif cli._in_flatpak():
            build = "Flatpak"
        else:
            build = cli._install_layout()
        about = Adw.AboutDialog(
            application_name="NearShare",
            application_icon=APP_ID,
            version=__version__,
            developer_name="Dhiva Labs",
            comments="Share files with nearby Android, Windows, macOS and "
                     "Linux devices over Quick Share.",
            website=WEBSITE,
            issue_url=f"{WEBSITE}/issues",
            license_type=Gtk.License.MIT_X11,
            copyright="© 2026 Dhiva Labs",
            debug_info=(
                f"NearShare {__version__} ({build})\n"
                f"GTK {Gtk.get_major_version()}.{Gtk.get_minor_version()}."
                f"{Gtk.get_micro_version()}, libadwaita "
                f"{Adw.get_major_version()}.{Adw.get_minor_version()}."
                f"{Adw.get_micro_version()}\n"
                f"Python {sys.version.split()[0]}\n"
                f"Bluetooth: {self.service.ble_status}\n"),
            debug_info_filename="nearshare-debug.txt")
        about.add_link("Guide", "https://learn.dhivalabs.com/apps/nearshare/")
        about.add_legal_section(
            "Not affiliated with Google or Samsung", None,
            Gtk.License.CUSTOM,
            "NearShare is an independent implementation of the Quick Share "
            "protocol. Quick Share and Nearby Share are trademarks of their "
            "respective owners.")
        about.present(self.window)

    # ---------------------------------------------------- event dispatch

    def _deliver_progress(self, session: str, value: tuple[int, int]) -> None:
        if self.window is not None:
            self.window.on_progress(session, *value)

    def _with_window(self, fn, create: bool = False):
        """Wrap a window-method call. As long as there is no window (see
        do_activate) it does nothing, unless create says that somebody has
        to see this."""
        def call() -> None:
            if self.window is not None or create:
                fn(self._need_window())
        return call

    async def _ask_window(self, method: str, session: str, *args: Any) -> bool:
        """Awaited on the asyncio thread; returns once the person (on the
        GTK thread) has answered. See asyncio_glue.bridge_future_to_asyncio
        for how the two threads meet."""
        future, set_result = bridge_future_to_asyncio(self.asyncio_thread.loop)
        idle(self._with_window(
            lambda w: getattr(w, method)(session, *args, set_result), True))
        return await future


def hand_over(files: list[str]) -> bool:
    """Ask the instance that runs already to show its window and take these
    files. False if there is none."""
    token = os.environ.get("XDG_ACTIVATION_TOKEN") \
        or os.environ.get("DESKTOP_STARTUP_ID") or ""
    reply = cli._control_request({
        "cmd": "show", "token": token,
        "files": [str(Path(f).absolute()) for f in files]})
    return bool(reply and reply.get("ok"))


def main() -> int:
    arguments = [a for a in sys.argv[1:] if a != "--"]
    options = [a for a in arguments if a.startswith("-")]
    if BUS_ID is None and (not options or options in (["-b"], ["--background"])):
        # Without a name on the bus only the control socket can tell.
        if options:
            if cli._control_request({"cmd": "status"}) is not None:
                return 0
        elif hand_over(arguments):
            return 0
    app = NearShareApplication()
    return app.run(sys.argv)
