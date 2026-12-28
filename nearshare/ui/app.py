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
import secrets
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
                               TransferRequest, announced_name,
                               describe_error)
from ..core.hotspot import Hotspot, HotspotError  # noqa: E402
from ..core.mdns import Peer  # noqa: E402
from ..core.names import MAX_ANNOUNCED_BYTES, shorten  # noqa: E402
from ..core.qr import QrError, QrInvitation  # noqa: E402
from ..core.service import NearShareService, default_device_name  # noqa: E402
from ..core.trust import TrustedDevice  # noqa: E402
from . import prefs  # noqa: E402
from .asyncio_glue import (AsyncioThread, Coalescer,  # noqa: E402
                           bridge_future_to_asyncio, idle)
from .fmt import (WHY_NOT_A_PHONE, count_files,  # noqa: E402
                  describe_files,
                  human_duration, human_size, human_speed, split_sendable,
                  total_size)
from .nearby import (Badge, DeviceList, NearbyField,  # noqa: E402
                     PinDisplay, Tray, add_file_drag, add_file_drop, announce,
                     empty_state, file_icon, label_widget, settle)
from .qrcode import QrCodeArea, wifi_qr_payload  # noqa: E402
from .qrdialog import QrDialog  # noqa: E402
from .style import APP_ID, install_css  # noqa: E402

log = logging.getLogger("nearshare.ui.app")

WEBSITE = "https://github.com/Dhiva-Labs/NearShare"

# Inside a strictly-confined snap, AppArmor only permits owning a
# session-bus name matching the snap's own name: registering as APP_ID
# fails with "not allowed to own the service" and the GUI never starts.
# A dbus slot would grant it, but that forces the snap into the Snap
# Store's manual review queue, so use the already-permitted name. The
# desktop file and icon keep their reverse-DNS identity either way --
# only the bus name differs, and only under snap confinement.
BUS_ID = (os.environ.get("SNAP_INSTANCE_NAME", APP_ID)
          if os.environ.get("SNAP") else APP_ID)

# The snap interfaces snapd does not connect on its own, and what each
# one is for. Shown in the setup group until connected.
_SNAP_INTERFACES = (
    ("bluez", "Bluetooth discovery",
     "Lets phones find this computer without opening Quick Share first."),
    ("network-manager", "Direct mode",
     "Needed for the built-in hotspot when there is no shared Wi-Fi."),
)

# An incoming request can appear while someone is typing or clicking; the
# Accept button only works once it has been on screen for this long.
ACCEPT_DELAY_MS = 700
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


def _esc(text: str) -> str:
    """Row titles and subtitles are Pango markup: a device called
    "Tom & Ana's phone" must not be parsed as a broken entity."""
    return GLib.markup_escape_text(text)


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
        self.total = total
        self.done = 0
        self.finished = False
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
        self.open_button.set_visible(len(paths) == 1 and can_open(paths[0]))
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


def _take_down(dialog: Adw.AlertDialog) -> None:
    """Close a dialog that has been answered elsewhere."""
    def again() -> bool:
        if dialog.get_mapped():
            dialog.force_close()
        return False

    dialog.force_close()
    # libadwaita 1.5 ignores that while the dialog is only just opening.
    GLib.timeout_add(100, again)


def _open_folder(folder: Path) -> None:
    if not folder.is_dir():
        return
    uri = GLib.filename_to_uri(str(folder), None)
    try:
        Gio.AppInfo.launch_default_for_uri(uri, None)
    except GLib.Error as exc:
        log.warning("could not open %s: %s", folder, exc)


def _copy_row_button(text_getter: Callable[[], str | None],
                     copy: Callable[[str], None]) -> Gtk.Button:
    button = Gtk.Button(icon_name="edit-copy-symbolic",
                        valign=Gtk.Align.CENTER, tooltip_text="Copy",
                        css_classes=["flat"])

    def on_clicked(_button: Gtk.Button) -> None:
        value = text_getter()
        if value:
            copy(value)

    button.connect("clicked", on_clicked)
    return button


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
        # Incoming requests waiting for an answer, by session, so the
        # dialog and the notification buttons can both resolve the same one.
        self._requests: dict[str, tuple[TransferRequest, Callable[[bool], None],
                                        Adw.AlertDialog]] = {}
        self._answer_tokens: dict[str, str] = {}
        # Other questions on screen (trust, a name without proof).
        self._questions: dict[str, tuple[Callable[[bool], None],
                                         Adw.AlertDialog]] = {}
        self._pairing: set[str] = set()   # sessions started here
        self._trusted: set[str] = set()   # sessions with a trusted device
        self._updating_visibility_switch = False
        self._updating_hotspot_switch = False
        # Only nag once per process run that closing the window doesn't
        # quit the app -- the first-ever close already explains this at
        # length (see _show_background_explainer); repeating a dialog
        # every time would be the annoying kind of "helpful".
        self._background_notice_sent = False
        self._setup_asked_for = False

        self.connect("close-request", self._on_close_request)
        self._install_actions()
        self._build_ui()
        self.connect("notify::is-active", self._on_active_changed)

    # -------------------------------------------------------------- build

    def _install_actions(self) -> None:
        for name, handler in (
            ("send-files", lambda *_: self._choose_files_to_stage()),
            ("show-setup", lambda *_: self._show_setup_again()),
            ("clear-transfers", lambda *_: self._clear_finished()),
            ("look-again", lambda *_: self._look_again()),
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
                if self.get_visible_dialog() is not None:
                    return False
                run()
                return True

            keys.add_shortcut(Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string(trigger),
                Gtk.CallbackAction.new(act)))
        self.add_controller(keys)

    def _build_ui(self) -> None:
        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        header = Adw.HeaderBar(title_widget=Adw.WindowTitle(title="NearShare"))

        send_button = Gtk.Button(
            icon_name="document-send-symbolic",
            tooltip_text="Send Files… (Ctrl+O)",
            action_name="win.send-files")
        header.pack_start(send_button)

        menu = Gio.Menu()
        primary = Gio.Menu()
        primary.append("Send Files…", "win.send-files")
        primary.append("Look for Devices Again", "win.look-again")
        primary.append("Preferences", "app.preferences")
        menu.append_section(None, primary)
        secondary = Gio.Menu()
        secondary.append("Setup and Right-Click Menu", "win.show-setup")
        secondary.append("About NearShare", "app.about")
        secondary.append("Quit", "app.quit")
        menu.append_section(None, secondary)
        menu_button = Gtk.MenuButton(
            icon_name="open-menu-symbolic", menu_model=menu,
            tooltip_text="Main Menu", primary=True)
        header.pack_end(menu_button)
        toolbar_view.add_top_bar(header)

        self.toast_overlay = Adw.ToastOverlay()
        toolbar_view.set_content(self.toast_overlay)

        # Three parts, put together by _arrange: one column that scrolls
        # as a whole, or, with room beside each other, the devices on the
        # left and everything else on the right.
        self._visibility_part = self._build_visibility_group()
        self._build_field()
        self._rest_part = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                  spacing=20)
        for group in (self._build_transfers_group(), self._build_setup_group(),
                      self._build_direct_mode_group()):
            self._rest_part.append(group)

        def column() -> Gtk.Box:
            return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                           margin_top=14, margin_bottom=18, margin_start=12,
                           margin_end=12)

        def scroller(child: Gtk.Widget) -> Gtk.ScrolledWindow:
            return Gtk.ScrolledWindow(
                child=child, hscrollbar_policy=Gtk.PolicyType.NEVER)

        self._one, self._left, self._right = column(), column(), column()
        self._one_page = scroller(Adw.Clamp(child=self._one, maximum_size=640))
        left = scroller(self._left)
        left.set_hexpand(True)
        right = scroller(self._right)
        right.set_size_request(340, -1)
        # Lists get no better by being wider; the devices take the rest.
        right = Adw.Clamp(child=right, maximum_size=400, hexpand=False)
        self._two_page = Gtk.Box()
        for widget in (left, Gtk.Separator(
                orientation=Gtk.Orientation.VERTICAL), right):
            self._two_page.append(widget)
        # The switch above the devices, and the margins.
        self.field.follow(self._one_page, lambda: 40 + self._visibility_part
                          .measure(Gtk.Orientation.VERTICAL, -1)[1])
        self.field.follow(left, lambda: 32)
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
        """One column, or two beside each other."""
        if wide == self._wide:
            return False
        self._wide = wide
        focus = self.get_focus()
        parts = (self._visibility_part, self.field, self._rest_part)
        for part in parts:
            if part.get_parent() is not None:
                part.get_parent().remove(part)
        for part in parts:
            (self._one if not wide else self._left if part is self.field
             else self._right).append(part)
        self.field.set_vexpand(wide)
        self.toast_overlay.set_child(self._two_page if wide else self._one_page)
        self.field.refit()
        if focus is not None and focus.get_root() is self:
            focus.grab_focus()
        return False

    def _build_setup_group(self) -> Adw.PreferencesGroup:
        """The setup tips: whatever desktop integration isn't done yet
        (launcher on PATH, desktop entries, Nautilus integration,
        keyboard shortcut, and under snap the interfaces snapd leaves
        unconnected), with one button that runs `nearshare install`'s
        logic to fix everything fixable here.

        One collapsed row, so optional housekeeping never pushes the
        device list off the first screen. It starts hidden and is filled
        in by refresh_setup_status once the checks have run off the main
        thread. The user can hide it for good; "Setup Tips" in the menu
        brings it back."""
        self.setup_group = Adw.PreferencesGroup(visible=False)
        self.setup_expander = Adw.ExpanderRow(title="Finish setting up")
        self.setup_expander.add_prefix(
            Gtk.Image.new_from_icon_name("emblem-system-symbolic"))
        self.setup_group.add(self.setup_expander)

        self._setup_rows: dict[str, Adw.ActionRow] = {}
        self._setup_row_icons: dict[str, Gtk.Image] = {}
        for key, title in (
            ("launcher_on_path", "Command-line launcher on PATH"),
            ("desktop_entries", "Desktop app entries (app grid, search)"),
            ("nautilus", "“Send with NearShare” in the right-click menu"),
        ):
            row = Adw.ActionRow(title=title, selectable=False)
            icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
            row.add_prefix(icon)
            self.setup_expander.add_row(row)
            self._setup_rows[key] = row
            self._setup_row_icons[key] = icon

        # One row per snap interface that is not connected yet, each with
        # the exact command and a copy button: a confined app cannot
        # connect its own interfaces, so the best it can do is make the
        # one command needed impossible to get wrong.
        self._snap_interface_rows: dict[str, Adw.ActionRow] = {}
        for name, title, why in _SNAP_INTERFACES:
            command = f"sudo snap connect nearshare:{name}"
            row = Adw.ActionRow(
                title=f"{title} needs one command",
                subtitle=f"{why} Run in a terminal: {command}",
                selectable=False, visible=False)
            row.set_subtitle_lines(0)
            row.add_prefix(
                Gtk.Image.new_from_icon_name("dialog-information-symbolic"))
            row.add_suffix(_copy_row_button(
                lambda command=command: command, self._copy_to_clipboard))
            self.setup_expander.add_row(row)
            self._snap_interface_rows[name] = row

        # The shortcut row stays visible even once bound (unlike the
        # three above, which just disappear when done) so it always
        # shows the actual accelerator in human-readable form (e.g.
        # "Ctrl+Alt+N") rather than gsettings' raw "<Control><Alt>n" --
        # see _apply_setup_status.
        self._shortcut_row = Adw.ActionRow(title="Keyboard shortcut",
                                           selectable=False)
        self._shortcut_row.set_subtitle_lines(0)
        self._shortcut_icon = Gtk.Image.new_from_icon_name(
            "dialog-warning-symbolic")
        self._shortcut_row.add_prefix(self._shortcut_icon)
        self.setup_expander.add_row(self._shortcut_row)

        # A sandboxed app cannot add to a file manager's menu. One command
        # in a terminal can, and leaves a note for refresh_setup_status.
        self._menu_command = ""
        self._setup_menu_row = Adw.ActionRow(
            title="“Send with NearShare” in the right-click menu",
            selectable=False, visible=False)
        self._setup_menu_row.set_subtitle_lines(0)
        self._setup_menu_row.add_prefix(
            Gtk.Image.new_from_icon_name("dialog-information-symbolic"))
        self._setup_menu_row.add_suffix(_copy_row_button(
            lambda: self._menu_command, self._copy_to_clipboard))
        self.setup_expander.add_row(self._setup_menu_row)

        # Below each other: side by side they would not fit a narrow window
        # with large text.
        buttons = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                          margin_top=10, margin_bottom=10, margin_start=12,
                          margin_end=12)
        self._setup_button = Gtk.Button(
            label="Finish Setup", css_classes=["suggested-action"])
        self._setup_button.connect("clicked", self._on_finish_setup_clicked)
        buttons.append(self._setup_button)
        hide_button = Gtk.Button(label="Don't Show Again",
                                 css_classes=["flat"])
        hide_button.connect("clicked", self._on_hide_setup_clicked)
        buttons.append(hide_button)
        self.setup_expander.add_row(
            Adw.PreferencesRow(child=buttons, activatable=False,
                               selectable=False))

        return self.setup_group

    def _on_active_changed(self, *_args) -> None:
        # Back from the terminal, perhaps: tick off what was done there.
        if self.is_active() and self.setup_group.get_visible():
            self.refresh_setup_status()

    def refresh_setup_status(self) -> None:
        """Re-check the desktop integration and update the setup group.

        cli.integration_status() shells out to gsettings (and snapctl
        under snap) several times. Run on the GTK thread, as it used to
        be, that delayed the window's first frame; it now runs on a
        worker thread and the group appears when the answer is in.
        """
        self.app.asyncio_thread.run_coroutine(
            asyncio.to_thread(cli.integration_status),
            lambda status, exc: (
                log.warning("setup status check failed: %s", exc)
                if exc is not None else self._apply_setup_status(status)))

    def _apply_setup_status(self, status: dict[str, Any]) -> None:
        # A row is hidden when done. When it is not done but also cannot
        # be fixed from here (snap confinement), it stays visible as
        # information -- an "unavailable" icon and a reason -- rather
        # than a warning the button silently fails to clear.
        fixable_for = {"launcher_on_path": status["home_fixable"],
                       "desktop_entries": status["home_fixable"],
                       "nautilus": status["nautilus_fixable"]}
        reason_for = {
            "launcher_on_path": "Provided by the snap as `nearshare`",
            "desktop_entries": "Installed by the snap itself",
        }
        for key, row in self._setup_rows.items():
            done = status[key] or (key == "nautilus"
                                   and status["menu_command"] is not None)
            row.set_visible(not done)
            if done:
                continue
            if fixable_for[key]:
                row.set_subtitle("")
                self._setup_row_icons[key].set_from_icon_name(
                    "dialog-warning-symbolic")
            else:
                row.set_subtitle(reason_for[key])
                self._setup_row_icons[key].set_from_icon_name(
                    "dialog-information-symbolic")

        interfaces = status.get("snap_interfaces") or {}
        missing_interface = False
        for name, row in self._snap_interface_rows.items():
            missing = interfaces.get(name) is False
            row.set_visible(missing)
            missing_interface = missing_interface or missing

        if status["shortcut"] and status["shortcut_accel"]:
            label = cli.accelerator_label(status["shortcut_accel"])
            self._shortcut_row.set_subtitle(
                f"{label} shows or hides this computer")
            self._shortcut_icon.set_from_icon_name("emblem-ok-symbolic")
        elif status["shortcut_fixable"]:
            default_label = cli.accelerator_label(cli.DEFAULT_SHORTCUT_BINDING)
            self._shortcut_row.set_subtitle(
                f"Not set yet — Finish setup will use {default_label}")
            self._shortcut_icon.set_from_icon_name("dialog-warning-symbolic")
        else:
            self._shortcut_row.set_subtitle(
                "Not available in the snap. Add one yourself in Settings ▸ "
                "Keyboard ▸ Custom Shortcuts with the command "
                "`nearshare toggle`.")
            self._shortcut_icon.set_from_icon_name(
                "dialog-information-symbolic")

        self._menu_command = status["menu_command"] or ""
        menu_missing = bool(self._menu_command) and not status["nautilus"]
        self._setup_menu_row.set_visible(menu_missing)
        self._setup_menu_row.set_subtitle(_esc(
            "NearShare's sandbox keeps it from adding this itself. Run in "
            f"a terminal: {self._menu_command}"))
        # Nothing to press when nothing here is actually fixable.
        self._setup_button.set_visible(status["anything_fixable"])
        needs_attention = (not status["complete"] or missing_interface
                           or menu_missing)
        # Count what is actually outstanding, not rows that only inform.
        todo = sum(1 for key in self._setup_rows
                   if not status[key] and fixable_for[key])
        todo += 1 if menu_missing else 0
        todo += sum(1 for row in self._snap_interface_rows.values()
                    if row.get_visible())
        todo += 1 if (not status["shortcut"]
                      and status["shortcut_fixable"]) else 0
        self.setup_expander.set_subtitle(
            f"{todo} optional step{'' if todo == 1 else 's'} left"
            if todo else "Notes about this install")
        self.setup_group.set_visible(self._setup_asked_for or (
            needs_attention and not prefs.setup_dismissed()))

    def _on_hide_setup_clicked(self, _button: Gtk.Button) -> None:
        prefs.set_setup_dismissed(True)
        self._setup_asked_for = False
        self.setup_group.set_visible(False)
        self.toast("Setup tips hidden — find them again in the menu")

    def _show_setup_again(self) -> None:
        prefs.set_setup_dismissed(False)
        self._setup_asked_for = True
        self.setup_expander.set_expanded(True)
        self.refresh_setup_status()

    def _on_finish_setup_clicked(self, _button: Gtk.Button) -> None:
        self._setup_button.set_sensitive(False)
        self._setup_button.set_label("Working…")

        async def _do() -> dict[str, Any]:
            await asyncio.to_thread(cli.run_install)
            return await asyncio.to_thread(cli.integration_status)

        def after(status: dict[str, Any] | None,
                  exc: BaseException | None) -> None:
            self._setup_button.set_sensitive(True)
            self._setup_button.set_label("Finish Setup")
            if exc is not None or status is None:
                self.toast(f"Setup couldn't finish: {exc}")
                return
            # Report what actually changed. Claiming success while
            # rows still show warnings is how this looked broken.
            if status["complete"]:
                self.toast("Setup finished")
            elif status["anything_fixable"]:
                self.toast("Setup partly finished — see remaining items")
            else:
                self.toast("Done — the rest needs a command, see the list")
            self._apply_setup_status(status)

        self.app.asyncio_thread.run_coroutine(_do(), after)

    def _build_visibility_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        self.visibility_row = Adw.SwitchRow(
            title="Visible to nearby devices",
            subtitle=_esc(self.app.service.device_name))
        self.visibility_row.set_subtitle_lines(0)
        self.visibility_row.add_prefix(
            Gtk.Image.new_from_icon_name("network-wireless-symbolic"))
        self.visibility_row.set_tooltip_text(
            "When on, nearby phones and laptops with Quick Share open "
            "can see this device and send you files. You can always "
            "send to others, visible or not.")
        self.visibility_row.connect(
            "notify::active", self._on_visibility_switch_toggled)
        group.add(self.visibility_row)

        # Health of our own BLE trigger-advertising, surfaced right next
        # to the switch it affects instead of as a separate banner
        # elsewhere in the window -- see update_ble_status. Hidden
        # unless service.ble_status actually degrades.
        self._ble_health_row = Adw.ActionRow(
            title="Bluetooth discovery unavailable",
            selectable=False, visible=False)
        self._ble_health_row.set_subtitle_lines(0)
        self._ble_health_row.add_prefix(
            Gtk.Image.new_from_icon_name("dialog-warning-symbolic"))
        group.add(self._ble_health_row)
        return group

    def _build_field(self) -> None:
        self.tray = Tray(self._choose_files_to_stage,
                         lambda: self._set_staged([]), self._show_qr)
        self.field = NearbyField(self.tray)
        # Discovery has no "I've started looking and found nothing yet"
        # event (mdns.Browser only calls back on an actual change), so the
        # difference between searching and nobody there is a few seconds.
        placeholder, self._set_searching = empty_state(self._look_again,
                                                       self._show_qr)
        self.field.set_placeholder(placeholder)
        self.devices = DeviceList(self.field, self._on_peer_activated,
                                  self._send_chosen, self._trust_device)
        self._settle_source = settle(8, self._on_search_settled)

    def _on_search_settled(self) -> None:
        self._settle_source = 0
        self._set_searching(False)

    def _look_again(self) -> None:
        if self._settle_source:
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
        degraded = ble_status.startswith("unavailable")
        self._ble_health_row.set_visible(degraded)
        if degraded:
            reason = (ble_status.split(":", 1)[1].strip()
                      if ":" in ble_status else ble_status)
            self._ble_health_row.set_subtitle(_esc(
                f"{reason} — phones may need Quick Share open on their "
                "screen to see this device."))

    def _build_direct_mode_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title="No shared Wi-Fi?")
        self.direct_expander = Adw.ExpanderRow(
            title="Direct mode",
            subtitle="Experimental. Turns this computer into a temporary "
                     "Wi-Fi hotspot; it leaves its current network while "
                     "this is on.",
            show_enable_switch=True, enable_expansion=False)
        self.direct_expander.set_subtitle_lines(0)
        self.direct_expander.add_prefix(
            Gtk.Image.new_from_icon_name("network-wireless-hotspot-symbolic"))
        self.direct_expander.connect(
            "notify::enable-expansion", self._on_direct_mode_toggled)
        group.add(self.direct_expander)

        self.hotspot_ssid_row = Adw.ActionRow(title="Network name")
        self.hotspot_password_row = Adw.ActionRow(title="Password")
        self.hotspot_status_row = Adw.ActionRow(
            title="Status", subtitle="Off", selectable=False)
        self.hotspot_ssid_row.add_suffix(_copy_row_button(
            lambda: self.app.hotspot.ssid, self._copy_to_clipboard))
        self.hotspot_password_row.add_suffix(_copy_row_button(
            lambda: self.app.hotspot.password, self._copy_to_clipboard))

        self.qr_area = QrCodeArea()
        qr_box = Gtk.Box(halign=Gtk.Align.CENTER, margin_top=12,
                         margin_bottom=12)
        qr_box.append(self.qr_area)

        self.direct_expander.add_row(self.hotspot_status_row)
        self.direct_expander.add_row(self.hotspot_ssid_row)
        self.direct_expander.add_row(self.hotspot_password_row)
        self.direct_expander.add_row(qr_box)
        return group

    # ---------------------------------------------------------- lifecycle

    def _on_close_request(self, _window: Adw.ApplicationWindow) -> bool:
        if not prefs.has_seen_background_explainer():
            self._show_background_explainer()
        else:
            self._hide_to_background()
        return True  # keep the window (and app.hold()) alive, don't destroy

    def _show_background_explainer(self) -> None:
        """First-ever close: explain that NearShare keeps running so it
        can keep receiving, and give an explicit way out, before ever
        hiding the window. Remembered via prefs so this shows exactly
        once regardless of which button the user picks."""
        dialog = Adw.AlertDialog.new(
            "NearShare Keeps Running in the Background",
            "Closing this window doesn't quit NearShare — it keeps "
            "running so nearby devices can still send you files. "
            "You can quit any time from the menu (≡) or with Ctrl+Q.")
        dialog.add_response("keep-running", "Keep Running")
        dialog.add_response("quit", "Quit Now")
        dialog.set_response_appearance(
            "quit", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("keep-running")
        dialog.set_close_response("keep-running")

        def on_response(source: Adw.AlertDialog, result: Gio.AsyncResult) -> None:
            response = source.choose_finish(result)
            prefs.mark_background_explainer_seen()
            if response == "quit":
                self.app.quit()
            else:
                self._hide_to_background()

        dialog.choose(self, None, on_response)

    def _hide_to_background(self) -> None:
        self.set_visible(False)
        if self._background_notice_sent:
            return
        self._background_notice_sent = True
        # No system tray on GNOME, so a low-priority desktop notification
        # is the only affordance that survives the window disappearing --
        # shown once per run, not on every close.
        notification = Gio.Notification.new("NearShare is still running")
        notification.set_body(
            "It's in the background so nearby devices can send you "
            "files. Reopen NearShare and use the menu to quit.")
        notification.set_priority(Gio.NotificationPriority.LOW)
        notification.set_default_action("app.present")
        self.app.send_notification("background-reminder", notification)

    # --------------------------------------------------------- visibility

    def update_visibility(self, visible: bool) -> None:
        self._updating_visibility_switch = True
        try:
            self.visibility_row.set_active(visible)
        finally:
            self._updating_visibility_switch = False
        name = announced_name(self.app.service.device_name)
        self.field.set_visible_to_others(visible)
        if visible:
            subtitle = f"As {name}"
        else:
            subtitle = "Hidden. You can still send, but nobody can send to you."
        self.visibility_row.set_subtitle(_esc(subtitle))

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
        if new and self.is_active():
            announce(self.field, f"{', '.join(new)} nearby")

    def _sync_devices(self) -> None:
        """Show on each device what is going on with it."""
        for key, button in self.devices.buttons.items():
            row = next((r for r in self._active.values()
                        if r.device == self.devices.peers[key].device_name),
                       None)
            if row is None:
                button.set_status(None)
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
            self._set_staged(self._staged + [f for f in files
                                             if f not in self._staged])

    def _set_staged(self, files: list[Path]) -> None:
        self._staged = files
        self.devices.set_files(files)
        self._sync_staged_hint()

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
        """For a phone that does not show up: it scans a code and then does."""
        if not self._staged:
            def chosen(paths: list[Path]) -> None:
                self.stage_files(paths)
                if self._staged:
                    self._show_qr()

            self._choose_files("Choose Files to Send", chosen)
            return
        files = self._staged
        service = self.app.service
        running: dict[str, Any] = {}

        def stop() -> None:
            running["invitation"].close()
            running["task"].cancel()

        def start() -> None:
            session = service.new_session_id()
            invitation = running["invitation"] = QrInvitation()
            dialog.show_code(invitation.url)

            def scanned(peer: Peer) -> None:
                dialog.finish()
                if self._staged == files:
                    self._set_staged([])
                self._add_send_row(session, peer, files)

            def after(_result, exc: BaseException | None) -> None:
                if exc is None or running["invitation"] is not invitation:
                    return
                if session in self._active:
                    self.on_transfer_error(
                        session, self._active[session].device,
                        describe_error(exc))
                elif isinstance(exc, QrError):
                    dialog.show_problem(str(exc))

            running["task"] = self.app.asyncio_thread.run_coroutine(
                service.send_by_code(invitation, files, session,
                                     lambda peer: idle(scanned, peer)), after)

        dialog = QrDialog(stop, start)
        start()
        dialog.present(self)

    def _add_send_row(self, session: str, peer: Peer,
                      files: list[Path]) -> None:
        def retry(row: _TransferRow) -> None:
            # The same device may be back under another address by now.
            now = next((p for p in self.devices.peers.values()
                        if p.device_name == peer.device_name), None)
            if now is None:
                self.toast(f"{peer.device_name} is no longer nearby")
                return
            still_there = self._sendable(files)
            if still_there:
                self._remove_row(row)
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
        self.transfers_group.set_visible(
            bool(self._active or self._completed))
        self._clear_button.set_visible(bool(self._completed))
        self._sync_devices()

    def on_progress(self, session: str, done: int, total: int) -> None:
        row = self._active.get(session)
        if row is None:
            return
        row.update_progress(done, total)
        if self._pins.pop(session, None):
            self._sync_pin()  # accepted: the PIN has done its work
        self._sync_devices()

    def on_transfer_complete(self, session: str, device: str,
                             paths: list[Path]) -> None:
        row = self._active.get(session)
        if row is None:
            return  # a text-only transfer: show_text already told the user
        row.mark_complete(paths)
        self._retire(session)
        summary = (f"Received {count_files(len(paths))} from {device}"
                   if row.receiving else
                   f"Sent {count_files(len(paths))} to {device}")
        announce(self, summary)
        # The window is usually hidden or behind something else when a
        # phone finishes sending: say so where it will be seen. And always
        # when nobody was asked.
        if (row.trusted and row.receiving) or not self.is_active():
            notification = Gio.Notification.new(summary)
            if row.receiving and paths:
                notification.set_body(f"Saved to {paths[0].parent}")
                notification.add_button_with_target(
                    "Show in Files", "app.open-folder",
                    GLib.Variant("s", str(paths[0].parent)))
            notification.set_default_action("app.present")
            self.app.send_notification("transfer-finished", notification)

    def on_transfer_error(self, session: str, device: str,
                          message: str) -> None:
        # The sender gave up (or the link dropped) while its request was
        # still waiting for an answer: an Accept would go nowhere.
        entry = self._requests.get(session)
        if entry is not None:
            self._finish_request(session, False)
            _take_down(entry[2])
            self.toast(f"{device}: {message}")
        question = self._questions.pop(session, None)
        if question is not None:
            question[0](False)
            _take_down(question[1])
        if question is not None or session in self._pairing:
            self._pairing.discard(session)
            if session not in self._active:
                self.toast(f"{device}: {message}")
        row = self._active.get(session)
        if row is not None:
            row.mark_error(message)
            self._retire(session)
            announce(self, f"{device}: {message}")
        # Anything else is a connection that never got as far as asking.
        # Reporting those would let anybody on the network put messages on
        # this screen.

    # --------------------------------------------------- trusted devices

    def _trust_device(self, key: str) -> None:
        peer = self.devices.peers.get(key)
        if peer is None:
            return
        if peer.device_type in (1, 2):
            self._explain("Phones Can't Be Trusted Automatically",
                          WHY_NOT_A_PHONE)
            return
        session = self.app.service.new_session_id()
        self._pairing.add(session)
        self.toast(f"Asking {peer.device_name}…")
        self.app.asyncio_thread.run_coroutine(
            self.app.service.pair(peer, session),
            lambda _result, _exc: None)  # reported through the events

    def _explain(self, title: str, text: str) -> None:
        dialog = Adw.AlertDialog.new(title, text)
        dialog.add_response("ok", "OK")
        dialog.set_close_response("ok")
        dialog.present(self)

    def _ask(self, session: str, dialog: Adw.AlertDialog, yes: str,
             set_result: Callable[[bool], None]) -> None:
        """A question about who the other side is. The answer that gives
        something away is never the default and works after a moment."""
        dialog.add_response("no", "Cancel")
        dialog.add_response("yes", yes)
        dialog.set_default_response("no")
        dialog.set_close_response("no")
        dialog.set_response_enabled("yes", False)

        def enable() -> bool:
            if session in self._questions:
                dialog.set_response_enabled("yes", True)
            return False

        def answered(source: Adw.AlertDialog, result: Gio.AsyncResult) -> None:
            answer = source.choose_finish(result) == "yes"
            if self._questions.pop(session, None) is not None:
                set_result(answer)

        GLib.timeout_add(ACCEPT_DELAY_MS, enable)
        self._questions[session] = (set_result, dialog)
        self.present()
        dialog.choose(self, None, answered)

    def show_pair_request(self, session: str, request: PairRequest,
                          set_result: Callable[[bool], None]) -> None:
        name = request.device_name
        dialog = Adw.AlertDialog.new(
            f"Trust {name}?",
            ("" if request.ours else f"{name} asks to be trusted. ")
            + "Go to the other computer and compare the PIN there. If it is "
            "the same, agree on both. From then on, files from it are saved "
            "without asking, and it saves yours. You can undo this in "
            "Preferences.")
        dialog.set_extra_child(PinDisplay(request.pin))

        def answer(agreed: bool) -> None:
            if agreed:
                self.toast(f"Waiting for {name} to agree as well")
            else:
                self._pairing.discard(session)
            set_result(agreed)

        self._ask(session, dialog, "Same PIN, Trust It", answer)
        dialog.set_response_appearance("yes", Adw.ResponseAppearance.SUGGESTED)

    def on_paired(self, session: str, device: TrustedDevice) -> None:
        self._pairing.discard(session)
        self.toast(f"{device.label} is now trusted")

    def show_unproven(self, session: str, device: str, pin: str,
                      set_result: Callable[[bool], None]) -> None:
        """Sending to a name on the list, but it is not that device, or not
        with the key it had."""
        dialog = Adw.AlertDialog.new(
            f"This May Not Be Your {device}",
            f"You trust a device called {device}, but this one could not "
            "prove to be it. It may have been set up anew, or be another "
            "device with the same name. Nothing has been sent. Send only if "
            "it shows this PIN:")
        dialog.set_extra_child(PinDisplay(pin))
        self._ask(session, dialog, "Send Anyway", set_result)
        dialog.set_response_appearance(
            "yes", Adw.ResponseAppearance.DESTRUCTIVE)

    def on_trusted(self, session: str) -> None:
        self._trusted.add(session)
        if session in self._active:
            self._active[session].trusted = True

    def on_auto_accept(self, session: str, request: TransferRequest) -> None:
        """A trusted device sends something: no question, only a row."""
        self._trusted.add(session)
        if request.files:
            self._receiving_row(session, request, request.trusted.label)
            self._active[session].trusted = True

    # ---------------------------------------------------- incoming request

    def show_transfer_request(self, session: str, request: TransferRequest,
                              set_result: Callable[[bool], None]) -> None:
        """Runs on the GTK thread (see app.py's Events wiring: the async
        core callback marshals here via idle()). `set_result(bool)` is
        the thread-safe setter from bridge_future_to_asyncio that resumes
        the awaiting coroutine on the asyncio thread."""
        device = request.device_name
        dialog = Adw.AlertDialog.new(f"{device} wants to send you something",
                                     None)
        dialog.set_extra_child(self._request_details(request))
        dialog.add_response("decline", "Decline")
        dialog.add_response("accept", "Accept")
        dialog.set_response_appearance(
            "accept", Adw.ResponseAppearance.SUGGESTED)
        # This dialog appears when somebody else wants it to, so a key
        # press or click meant for something else must not accept.
        dialog.set_default_response("decline")
        dialog.set_close_response("decline")
        dialog.set_response_enabled("accept", False)

        def enable() -> bool:
            if session in self._requests:
                dialog.set_response_enabled("accept", True)
            return False

        GLib.timeout_add(ACCEPT_DELAY_MS, enable)
        self._requests[session] = (request, set_result, dialog)

        def on_response(source: Adw.AlertDialog, result: Gio.AsyncResult) -> None:
            self._finish_request(session,
                                 source.choose_finish(result) == "accept")

        # Someone is waiting on the other device: bring the window up so
        # the PIN is on screen. Where the compositor refuses to raise a
        # window on its own, the notification's buttons answer instead.
        self.present()
        dialog.choose(self, None, on_response)
        self._notify_incoming(session, request)

    def _request_details(self, request: TransferRequest) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        kind = next((p.device_type for p in self.devices.peers.values()
                     if p.device_name == request.device_name), 0)
        box.append(Badge(request.device_name, kind, size=52))
        box.append(PinDisplay(request.pin))
        if request.unproven_name:
            box.append(Gtk.Label(
                label="You trust a device with this name, but this one could "
                      "not prove to be it. Compare the PIN carefully.",
                wrap=True, justify=Gtk.Justification.CENTER,
                max_width_chars=32, css_classes=["warning", "heading"]))
        box.append(Gtk.Label(
            label="Accept only if the other device shows the same PIN.",
            wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=32,
            css_classes=["caption"]))

        contents = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                               css_classes=["boxed-list"], margin_top=4)
        shown = 3 if len(request.files) > 4 else 4
        for offer in request.files[:shown]:
            contents.append(self._request_row(
                Gtk.Image.new_from_gicon(file_icon(offer.name)), offer.name,
                human_size(offer.size)))
        rest = request.files[shown:]
        if rest:
            contents.append(self._request_row(
                None, f"and {len(rest)} more",
                human_size(sum(f.size for f in rest))))
        if request.text_preview or not request.files:
            contents.append(self._request_row(
                Gtk.Image.new_from_icon_name("text-x-generic-symbolic"),
                request.text_preview or "A piece of text", ""))
        box.append(contents)
        if len(request.files) > 1:
            box.append(Gtk.Label(
                label=f"{count_files(len(request.files))}, "
                      f"{human_size(request.total_size)}",
                css_classes=["caption", "dim-label"]))
        return box

    @staticmethod
    def _request_row(image: Gtk.Image | None, name: str,
                     size: str) -> Gtk.Widget:
        line = Gtk.Box(spacing=8, margin_top=7, margin_bottom=7,
                       margin_start=10, margin_end=10)
        if image is not None:
            line.append(image)
        # Cut in the middle: the end of a file name says what it is.
        line.append(Gtk.Label(label=name, xalign=0, hexpand=True,
                              ellipsize=Pango.EllipsizeMode.MIDDLE,
                              max_width_chars=24, tooltip_text=name))
        line.append(Gtk.Label(label=size, css_classes=["caption", "dim-label"]))
        return Gtk.ListBoxRow(child=line, activatable=False)

    def _finish_request(self, session: str, accepted: bool) -> None:
        entry = self._requests.pop(session, None)
        if entry is None:
            return  # already answered from the other place
        request, set_result, _dialog = entry
        self.app.withdraw_notification(f"transfer-request-{session}")
        self._answer_tokens = {t: s for t, s in self._answer_tokens.items()
                               if s != session}
        if accepted and request.files:
            self._receiving_row(session, request, request.device_name)
        set_result(accepted)

    def _receiving_row(self, session: str, request: TransferRequest,
                       name: str) -> None:
        kind = next((p.device_type for p in self.devices.peers.values()
                     if p.device_name == request.device_name), 0)
        self._add_row(session, _TransferRow(
            self.transfers_group, name, True,
            [f.name for f in request.files], request.total_size,
            lambda _r: self._cancel(session), self._remove_row,
            device_type=kind))

    def answer_request(self, token: str, accepted: bool) -> None:
        """Accept/Decline pressed on the notification rather than in the
        dialog: resolve the request and take the dialog down."""
        session = self._answer_tokens.pop(token, None)
        entry = self._requests.get(session) if session else None
        if entry is None:
            return
        self._finish_request(session, accepted)
        _take_down(entry[2])

    def _notify_incoming(self, session: str, request: TransferRequest) -> None:
        """Desktop notification so the request can be seen and answered
        even if the window is hidden or behind another one."""
        count = len(request.files)
        what = count_files(count) if count else "text"
        notification = Gio.Notification.new(
            f"{request.device_name} wants to share {what}")
        notification.set_body(f"PIN {request.pin}. Accept only if the other "
                              "device shows the same.")
        notification.set_priority(Gio.NotificationPriority.URGENT)
        notification.set_default_action("app.present")
        # The buttons are D-Bus actions other programs can see. A random
        # token means only the notification itself can answer.
        token = secrets.token_hex(16)
        self._answer_tokens[token] = session
        for label, verb in (("Accept", "accept"), ("Decline", "decline")):
            notification.add_button_with_target(
                label, "app.respond-transfer",
                GLib.Variant("s", f"{verb}:{token}"))
        self.app.send_notification(f"transfer-request-{session}", notification)

    # ------------------------------------------------------------- text

    def show_text(self, session: str, device: str, text: str) -> None:
        dialog = Adw.AlertDialog.new(f"Text from {device}", "")
        # GTK's text cannot hold NUL, and ends at the first one.
        text = text.replace("\0", "")
        buffer = Gtk.TextBuffer(text=text)
        text_view = Gtk.TextView(
            buffer=buffer, editable=False, cursor_visible=False,
            wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=8, bottom_margin=8,
            left_margin=8, right_margin=8,
            css_classes=["card"], margin_top=6, margin_bottom=6)
        scroller = Gtk.ScrolledWindow(
            child=text_view, min_content_height=120, max_content_height=300)
        dialog.set_extra_child(scroller)
        dialog.add_response("close", "Close")
        link = text.strip()
        is_link = (link.startswith(("http://", "https://"))
                   and not any(c.isspace() for c in link))
        if is_link:
            dialog.add_response("open", "Open Link")
        dialog.add_response("copy", "Copy")
        dialog.set_response_appearance("copy", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("copy")
        dialog.set_close_response("close")

        def on_response(source: Adw.AlertDialog, result: Gio.AsyncResult) -> None:
            response = source.choose_finish(result)
            if response == "copy":
                self._copy_to_clipboard(text)
            elif response == "open":
                Gtk.UriLauncher.new(link).launch(self, None, None)

        if session in self._trusted:
            # Nobody was asked, so do not push the window in front either.
            self._trusted.discard(session)
            notification = Gio.Notification.new(f"Text from {device}")
            notification.set_default_action("app.present")
            self.app.send_notification("text-received", notification)
        else:
            self.present()
        dialog.choose(self, None, on_response)

    def _copy_to_clipboard(self, text: str) -> None:
        display = self.get_display()
        if display is not None:
            display.get_clipboard().set(text)
            self.toast("Copied to clipboard")

    # --------------------------------------------------------- direct mode

    def _on_direct_mode_toggled(self, expander: Adw.ExpanderRow, _pspec) -> None:
        if self._updating_hotspot_switch:
            return  # programmatic reset below, not a user click
        if expander.get_enable_expansion():
            self._start_hotspot()
        else:
            self._stop_hotspot()

    def _set_hotspot_switch(self, enabled: bool) -> None:
        """Change the switch without re-triggering _on_direct_mode_toggled
        (used when a failed start needs to snap the switch back off)."""
        self._updating_hotspot_switch = True
        try:
            self.direct_expander.set_enable_expansion(enabled)
        finally:
            self._updating_hotspot_switch = False

    def _start_hotspot(self) -> None:
        self.hotspot_status_row.set_subtitle("Starting…")

        def after(result, exc: BaseException | None) -> None:
            if exc is not None:
                message = (str(exc) if isinstance(exc, HotspotError)
                          else f"unexpected error: {exc}")
                self.hotspot_status_row.set_subtitle("Off")
                self._set_hotspot_switch(False)
                self._show_hotspot_error(message)
                return
            ssid, password = result
            self.hotspot_status_row.set_subtitle(
                "On — join this network from the other device")
            self.hotspot_ssid_row.set_subtitle(_esc(ssid))
            self.hotspot_password_row.set_subtitle(_esc(password))
            self.qr_area.set_text(wifi_qr_payload(ssid, password))

        self.app.asyncio_thread.run_coroutine(
            self.app.hotspot.start(), after)

    def _stop_hotspot(self) -> None:
        self.hotspot_status_row.set_subtitle("Stopping…")

        def after(_result, exc: BaseException | None) -> None:
            self.hotspot_status_row.set_subtitle("Off")
            self.hotspot_ssid_row.set_subtitle("")
            self.hotspot_password_row.set_subtitle("")
            self.qr_area.set_text("")
            if exc is not None:
                self.toast(f"Direct mode teardown reported: {exc}")

        self.app.asyncio_thread.run_coroutine(self.app.hotspot.stop(), after)

    def _show_hotspot_error(self, message: str) -> None:
        if os.environ.get("SNAP"):
            message += ("\n\nIn the snap, Direct mode needs this once:\n"
                        "sudo snap connect nearshare:network-manager")
        dialog = Adw.AlertDialog.new("Direct Mode Couldn't Start", message)
        dialog.add_response("ok", "OK")
        dialog.set_close_response("ok")
        dialog.choose(self, None, lambda *_: None)

    # -------------------------------------------------------------- misc

    def toast(self, message: str) -> None:
        # Messages carry device and file names, which are not markup.
        self.toast_overlay.add_toast(Adw.Toast(title=message,
                                               use_markup=False))


class PreferencesDialog(Adw.PreferencesDialog):
    """Device name, download folder and start-at-login."""

    def __init__(self, app: "NearShareApplication") -> None:
        super().__init__(title="Preferences", content_width=460,
                         content_height=620)
        self.app = app
        page = Adw.PreferencesPage()
        self.add(page)

        device = Adw.PreferencesGroup(
            title="This device",
            description="The name other devices see when this computer "
                        "is visible.")
        self.name_row = Adw.EntryRow(title="Device name",
                                     show_apply_button=True)
        self.name_row.set_text(announced_name(app.service.device_name))
        self.name_row.connect("apply", self._on_name_applied)
        self.name_row.connect("changed", self._on_name_typed)
        reset = Gtk.Button(icon_name="edit-undo-symbolic",
                           valign=Gtk.Align.CENTER, css_classes=["flat"],
                           tooltip_text="Use the default name")
        reset.connect("clicked", self._on_name_reset)
        self.name_row.add_suffix(reset)
        device.add(self.name_row)
        self.preview_row = Adw.ActionRow(title="On a phone")
        device.add(self.preview_row)
        self._on_name_typed(self.name_row)
        page.add(device)

        receiving = Adw.PreferencesGroup(title="Receiving")
        self.folder_row = Adw.ActionRow(
            title="Save received files to", activatable=True)
        self.folder_row.set_subtitle_lines(1)
        self.folder_row.add_suffix(
            Gtk.Image.new_from_icon_name("folder-open-symbolic"))
        self.folder_row.connect("activated", self._on_choose_folder)
        self._show_folder()
        receiving.add(self.folder_row)
        page.add(receiving)

        self._trusted_page = page
        self._trusted_group: Adw.PreferencesGroup | None = None
        self._show_trusted()

        if autostart.supported():
            startup = Adw.PreferencesGroup(title="Startup")
            self.autostart_row = Adw.SwitchRow(
                title="Start at login",
                subtitle="Starts hidden, so this computer is ready to "
                         "receive without opening NearShare first")
            self.autostart_row.set_subtitle_lines(0)
            self.autostart_row.set_active(autostart.enabled())
            self.autostart_row.connect(
                "notify::active", self._on_autostart_toggled)
            startup.add(self.autostart_row)
            page.add(startup)

    def _show_trusted(self) -> None:
        """The trusted devices, each with a name to change and a button to
        remove it."""
        store = self.app.service.trust
        devices = store.devices()
        if self._trusted_group is None:
            self._trusted_group = Adw.PreferencesGroup(title="Trusted devices")
            self._trusted_page.add(self._trusted_group)
            self._trusted_rows: list[Gtk.Widget] = []
        for row in self._trusted_rows:
            self._trusted_group.remove(row)
        self._trusted_rows = []
        self._trusted_group.set_description(
            "The list was damaged and nobody is trusted now. Pair your "
            "computers again." if store.damaged else
            "Files from these computers are saved without asking. To add one, "
            "right-click it in the window. Phones can't be added.")
        for device in devices:
            row = Adw.EntryRow(title=f"Paired as {_esc(device.name)}",
                               show_apply_button=True)
            row.set_text(device.label)
            row.connect("apply", lambda r, key=device.key: store.rename(
                key, r.get_text().strip() or device.name))
            remove = Gtk.Button(icon_name="user-trash-symbolic",
                                valign=Gtk.Align.CENTER, css_classes=["flat"],
                                tooltip_text="Stop trusting this device")
            label_widget(remove, f"Stop trusting {device.label}")

            def on_remove(_button, key=device.key) -> None:
                store.remove(key)
                self._show_trusted()

            remove.connect("clicked", on_remove)
            row.add_suffix(remove)
            self._trusted_group.add(row)
            self._trusted_rows.append(row)
        why = Adw.ActionRow(title="Why not phones?", activatable=True)
        why.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        why.connect("activated", lambda _r: self.app.window._explain(
            "Phones Can't Be Trusted Automatically", WHY_NOT_A_PHONE))
        self._trusted_group.add(why)
        self._trusted_rows.append(why)

    def _on_name_typed(self, row: Adw.EntryRow) -> None:
        """Phones ignore a computer with a longer name, so there is no
        typing one."""
        text = row.get_text()
        used = len(text.encode())
        if used > MAX_ANNOUNCED_BYTES:
            # Not from inside the signal: the entry is still changing.
            idle(lambda: row.set_text(shorten(row.get_text())))
        self.preview_row.set_subtitle(_esc(announced_name(text)))
        self.preview_row.set_tooltip_text(
            f"{min(used, MAX_ANNOUNCED_BYTES)} of {MAX_ANNOUNCED_BYTES} bytes. "
            "Letters outside the Latin alphabet and emoji take several.")

    def _on_name_applied(self, row: Adw.EntryRow) -> None:
        name = shorten(row.get_text())
        if not name:
            self._on_name_reset(None)
            return
        prefs.set_device_name(name)
        self.app.rename_device(name)
        self.add_toast(Adw.Toast(title=f"Now visible as {name}",
                                 use_markup=False))

    def _on_name_reset(self, _button: Gtk.Button | None) -> None:
        name = default_device_name()
        prefs.set_device_name(None)
        self.name_row.set_text(name)
        self.app.rename_device(name)

    def _show_folder(self) -> None:
        folder = str(self.app.service.download_dir)
        home = str(Path.home())
        if folder == home or folder.startswith(home + os.sep):
            folder = "~" + folder[len(home):]
        self.folder_row.set_subtitle(_esc(folder))

    def _on_choose_folder(self, _row: Adw.ActionRow) -> None:
        dialog = Gtk.FileDialog(title="Save Received Files To", modal=True)
        current = self.app.service.download_dir
        if current.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(current)))

        def on_chosen(source: Gtk.FileDialog, result: Gio.AsyncResult,
                      _data=None) -> None:
            try:
                folder = source.select_folder_finish(result)
            except GLib.Error:
                return  # cancelled
            path = folder.get_path() if folder else None
            if not path:
                return
            if not os.access(path, os.W_OK):
                self.add_toast(Adw.Toast.new("NearShare can't write to "
                                             "that folder"))
                return
            prefs.set_download_dir(Path(path))
            self.app.service.download_dir = Path(path)
            self._show_folder()

        dialog.select_folder(self.app.window, None, on_chosen)

    def _on_autostart_toggled(self, row: Adw.SwitchRow, _pspec) -> None:
        try:
            autostart.set_enabled(row.get_active())
        except OSError as exc:
            self.add_toast(Adw.Toast(title=f"Couldn't change that: {exc}",
                                     use_markup=False))


class NearShareApplication(Adw.Application):
    """Owns the service, the asyncio background thread, and the hotspot;
    the window is created lazily and hidden (not destroyed) on close so
    the service keeps running -- `app.hold()` is what keeps the process
    alive with zero windows open."""

    def __init__(self) -> None:
        super().__init__(application_id=BUS_ID,
                         flags=Gio.ApplicationFlags.HANDLES_OPEN)
        self.asyncio_thread = AsyncioThread()
        self.hotspot = Hotspot()
        self.service: NearShareService | None = None
        self.window: NearShareWindow | None = None
        self._start_hidden = False
        self._start_error = ""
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
            ("preferences", None, lambda *_: self._show_preferences()),
            ("about", None, lambda *_: self._show_about()),
            ("respond-transfer", "s", self._on_respond_transfer),
            ("open-folder", "s",
             lambda _a, target: _open_folder(Path(target.get_string()))),
        ):
            action = Gio.SimpleAction.new(
                name, GLib.VariantType.new(param) if param else None)
            action.connect("activate", handler)
            self.add_action(action)
        self.set_accels_for_action("app.quit", ["<primary>q"])
        self.set_accels_for_action("app.preferences", ["<primary>comma"])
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
            self._start_hidden = True
        return -1  # carry on with normal startup

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        self.asyncio_thread.start()

        self.service = NearShareService(
            device_name=prefs.device_name(),
            download_dir=prefs.download_dir())
        self.service.events_for = self._events_for
        self.service.on_visibility_changed = lambda visible: idle(
            self._with_window(lambda w: w.update_visibility(visible)))
        self.service.on_peers_changed = lambda peers: idle(
            self._with_window(lambda w: w.update_peers(peers)))

        def after_start(_result, exc: BaseException | None) -> None:
            self.starting_visible = False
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

        self.asyncio_thread.run_coroutine(
            self.service.start(visible=True), after_start)
        # Keep the process alive even with zero windows open (window
        # close hides rather than destroys; the service must keep
        # serving the control socket for the CLI regardless).
        self.hold()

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

    def do_shutdown(self) -> None:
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

    def _show_preferences(self) -> None:
        self.activate()
        PreferencesDialog(self).present(self.window)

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

    def _on_respond_transfer(self, _action: Gio.SimpleAction,
                             target: GLib.Variant) -> None:
        verb, _, token = target.get_string().partition(":")
        if self.window is not None:
            self.window.answer_request(token, verb == "accept")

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


def main() -> int:
    app = NearShareApplication()
    return app.run(sys.argv)
