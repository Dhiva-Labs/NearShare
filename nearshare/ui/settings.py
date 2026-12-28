"""The settings, as pages of the main window.

Every change applies at once. The pages are pushed onto the window's
navigation, so the devices (in a wide window), transfers and requests stay
where they are, and the back button, Alt+Left, Escape and a swipe lead
back.

  settings   this computer, receiving, running in the background
  trusted    the computers whose files are saved without asking
  setup      the right-click menu and the other optional steps
  direct     the hotspot for when there is no shared Wi-Fi
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gio, GLib, Gtk, Pango  # noqa: E402

from .. import cli  # noqa: E402
from ..core.connection import announced_name  # noqa: E402
from ..core.hotspot import HotspotError  # noqa: E402
from ..core.names import MAX_ANNOUNCED_BYTES, shorten  # noqa: E402
from ..core.service import default_device_name  # noqa: E402
from . import prefs  # noqa: E402
from .asyncio_glue import idle  # noqa: E402
from .fmt import WHY_NOT_A_PHONE  # noqa: E402
from .nearby import Badge, label_widget  # noqa: E402
from .qrcode import QrCodeArea, wifi_qr_payload  # noqa: E402

if TYPE_CHECKING:
    from .app import NearShareWindow

log = logging.getLogger("nearshare.ui.settings")

# The snap interfaces snapd does not connect on its own, and what each one
# is for.
SNAP_INTERFACES = (
    ("bluez", "Let phones find this computer sooner",
     "With Bluetooth, a phone need not have Quick Share open first."),
    ("network-manager", "Direct mode",
     "Needed for the hotspot when there is no shared Wi-Fi."),
)

# Minutes to stay visible after being switched on; 0 is for good.
VISIBLE_CHOICES = ((0, "Always"), (10, "For 10 minutes"), (60, "For an hour"))


def esc(text: str) -> str:
    """Row titles and subtitles are Pango markup: a device called
    "Tom & Ana's phone" must not be parsed as a broken entity."""
    return GLib.markup_escape_text(text)


def wrapping(row: Adw.ActionRow) -> Adw.ActionRow:
    """Rows cut nothing off: every line of the text is shown."""
    row.set_title_lines(0)
    row.set_subtitle_lines(0)
    return row


def ago(moment: int) -> str:
    days = int((time.time() - moment) // 86400)
    return ("today" if days <= 0 else "yesterday" if days == 1
            else f"{days} days ago")


class Page(Adw.NavigationPage):
    """A header with a back button over a scrolling column of groups."""

    def __init__(self, window: "NearShareWindow", title: str, tag: str) -> None:
        super().__init__(title=title, tag=tag)
        self.window, self.app = window, window.app
        self.header = Adw.HeaderBar()
        view = Adw.ToolbarView()
        view.add_top_bar(self.header)
        self.set_child(view)
        self.column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22,
                              margin_top=12, margin_bottom=24, margin_start=12,
                              margin_end=12)
        view.set_content(Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            child=Adw.Clamp(child=self.column, maximum_size=600)))
        self.build()
        self.connect("showing", lambda _p: self.refresh())

    def build(self) -> None:
        raise NotImplementedError

    def refresh(self) -> None:
        """Called whenever the page comes into view."""

    def group(self, title: str = "", description: str = "",
              ) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title=esc(title),
                                     description=esc(description))
        self.column.append(group)
        return group

    def link(self, group: Adw.PreferencesGroup, title: str, tag: str,
             subtitle: str = "") -> Adw.ActionRow:
        row = wrapping(Adw.ActionRow(title=title, subtitle=subtitle,
                                     activatable=True))
        row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        row.connect("activated", lambda _r: self.window.open_page(tag))
        group.add(row)
        return row


# --------------------------------------------------------------- settings

class SettingsPage(Page):
    def build(self) -> None:
        self._loading = True
        self._build_computer()
        self._build_receiving()
        self._build_background()
        more = self.group()
        self.setup_link = self.link(more, "Right-click menu and setup", "setup")
        if not cli._in_flatpak():  # no way to a hotspot from in there
            self.link(more, "Direct mode", "direct",
                      "A hotspot for when there is no shared Wi-Fi")
        self._loading = False

    def _build_computer(self) -> None:
        group = self.group("This computer")
        # How it looks to somebody else, as it is being typed.
        preview = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                          margin_top=14, margin_bottom=14, margin_start=12,
                          margin_end=12)
        self.badge = Badge("", 3, size=64)
        self.preview = Gtk.Label(css_classes=["title-4"], wrap=True,
                                 wrap_mode=Pango.WrapMode.WORD_CHAR,
                                 justify=Gtk.Justification.CENTER)
        for widget in (self.badge, self.preview, Gtk.Label(
                label="How others see it", wrap=True,
                css_classes=["caption", "dim-label"])):
            preview.append(widget)
        group.add(Adw.PreferencesRow(child=preview, activatable=False,
                                     focusable=False))

        self.name_row = Adw.EntryRow(title="Name")
        self.name_row.set_text(announced_name(self.app.service.device_name))
        self.name_row.connect("changed", self._on_name_typed)
        self.name_row.connect("entry-activated", lambda _r: self.apply_name())
        leave = Gtk.EventControllerFocus()
        leave.connect("leave", lambda _c: self.apply_name())
        self.name_row.add_controller(leave)
        reset = Gtk.Button(icon_name="edit-undo-symbolic",
                           valign=Gtk.Align.CENTER, css_classes=["flat"],
                           tooltip_text="Use the computer's own name")
        reset.connect("clicked", lambda _b: (
            self.name_row.set_text(default_device_name()), self.apply_name()))
        self.name_row.add_suffix(reset)
        group.add(self.name_row)
        self._on_name_typed(self.name_row)

        self.visible_row = wrapping(Adw.SwitchRow(
            title="Visible to nearby devices",
            subtitle="While hidden you can still send"))
        self.visible_row.connect("notify::active", self._on_visible)
        group.add(self.visible_row)
        self.duration_row = Adw.ComboRow(title="Stay visible")
        self.duration_row.set_model(Gtk.StringList.new(
            [text for _minutes, text in VISIBLE_CHOICES]))
        self.duration_row.connect("notify::selected", self._on_duration)
        group.add(self.duration_row)

    def _build_receiving(self) -> None:
        group = self.group("Receiving")
        self.folder_row = wrapping(Adw.ActionRow(title="Save files to",
                                                 activatable=True))
        self.folder_row.add_suffix(
            Gtk.Image.new_from_icon_name("folder-open-symbolic"))
        self.folder_row.connect("activated", self._on_choose_folder)
        group.add(self.folder_row)
        self.trusted_link = self.link(group, "Trusted devices", "trusted")

    def _build_background(self) -> None:
        group = self.group("In the background")
        self.keep_row = wrapping(Adw.SwitchRow(
            title="Keep running in the background",
            subtitle="Receive files also after the window is closed"))
        self.keep_row.connect("notify::active", self._on_keep)
        group.add(self.keep_row)
        self.login_row = wrapping(Adw.SwitchRow(
            title="Start when I log in", subtitle="Without a window"))
        self.login_row.connect("notify::active", self._on_login)
        group.add(self.login_row)
        self.topbar_row = wrapping(Adw.ActionRow(selectable=False))
        self.topbar_row.add_prefix(
            Gtk.Image.new_from_icon_name("dialog-information-symbolic"))
        group.add(self.topbar_row)

    # ---------------------------------------------------------- showing

    def refresh(self) -> None:
        self._loading = True
        try:
            service = self.app.service
            if self.window.get_focus() is None or not self.window.get_focus(
                    ).is_ancestor(self.name_row):
                self.name_row.set_text(announced_name(service.device_name))
            self.show_visible(self.window.visibility_row.get_active())
            minutes = prefs.visible_minutes()
            self.duration_row.set_selected(next(
                (i for i, (m, _t) in enumerate(VISIBLE_CHOICES)
                 if m == minutes), 0))
            folder, home = str(service.download_dir), str(Path.home())
            if folder == home or folder.startswith(home + os.sep):
                folder = "~" + folder[len(home):]
            self.folder_row.set_subtitle(esc(folder))
            count = len(service.trust.devices())
            self.trusted_link.set_subtitle(
                "Ask every time" if not count else
                "1 computer may send without asking" if count == 1 else
                f"{count} computers may send without asking")
            keep = bool(prefs.keep_running())
            self.keep_row.set_active(keep)
            self.login_row.set_active(keep and self.app.starts_at_login())
            self.login_row.set_sensitive(keep)
            self.topbar_row.set_visible(keep)
            self.topbar_row.set_title(self.app.background_note())
            self.setup_link.set_subtitle(self.window.setup_summary)
        finally:
            self._loading = False

    def show_visible(self, visible: bool) -> None:
        loading, self._loading = self._loading, True
        self.visible_row.set_active(visible)
        self._loading = loading

    # ---------------------------------------------------------- changing

    def _on_name_typed(self, row: Adw.EntryRow) -> None:
        """Phones ignore a computer with a longer name, so there is no
        typing one."""
        text = row.get_text()
        if len(text.encode()) > MAX_ANNOUNCED_BYTES:
            # Not from inside the signal: the entry is still changing.
            idle(lambda: row.set_text(shorten(row.get_text())))
        name = announced_name(text)
        self.preview.set_label(name)
        self.badge.set_device(name, 3)

    def apply_name(self) -> None:
        name = shorten(self.name_row.get_text()) or default_device_name()
        if self.name_row.get_text() != name:
            self.name_row.set_text(name)
        if name == announced_name(self.app.service.device_name):
            return
        prefs.set_device_name(None if name == default_device_name() else name)
        self.app.rename_device(name)

    def _on_visible(self, row: Adw.SwitchRow, _pspec) -> None:
        if not self._loading:
            self.window.visibility_row.set_active(row.get_active())

    def _on_duration(self, row: Adw.ComboRow, _pspec) -> None:
        if not self._loading:
            prefs.set_visible_minutes(VISIBLE_CHOICES[row.get_selected()][0])
            self.app.plan_hiding()

    def _on_choose_folder(self, _row: Adw.ActionRow) -> None:
        dialog = Gtk.FileDialog(title="Save Received Files To", modal=True)
        current = self.app.service.download_dir
        if current.is_dir():
            dialog.set_initial_folder(Gio.File.new_for_path(str(current)))

        def on_chosen(source: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            try:
                folder = source.select_folder_finish(result)
            except GLib.Error:
                return  # cancelled
            path = folder.get_path() if folder else None
            if path:
                self.use_folder(Path(path))

        dialog.select_folder(self.window, None, on_chosen)

    def use_folder(self, path: Path) -> None:
        if not os.access(path, os.W_OK):
            self.window.toast("NearShare can't save files in that folder. "
                              "Choose another one")
            return
        prefs.set_download_dir(path)
        self.app.service.download_dir = path
        self.refresh()

    def _on_keep(self, row: Adw.SwitchRow, _pspec) -> None:
        if not self._loading:
            self.app.set_keep_running(row.get_active())
            self.refresh()

    def _on_login(self, row: Adw.SwitchRow, _pspec) -> None:
        if self._loading:
            return
        try:
            self.app.set_start_at_login(row.get_active())
        except OSError as exc:
            self.window.toast(f"Couldn't change that: {exc.strerror or exc}")
            self.refresh()


# --------------------------------------------------------------- trusted

class TrustedPage(Page):
    def build(self) -> None:
        self.list = self.group()
        self._rows: list[Gtk.Widget] = []
        self.group(
            "Add a computer",
            "Open NearShare on both computers. In the window, right-click the "
            "other computer and choose Trust This Device. Both show a PIN: if "
            "it is the same, agree on both.")
        self.group("Why not phones?", WHY_NOT_A_PHONE)

    def refresh(self) -> None:
        store = self.app.service.trust
        devices = store.devices()
        for row in self._rows:
            self.list.remove(row)
        self._rows = []
        if not devices:
            empty = wrapping(Adw.ActionRow(
                title="The list was damaged" if store.damaged
                else "Nobody yet",
                subtitle="Nobody is trusted now. Add your computers again."
                if store.damaged else
                "NearShare asks before it saves anything. Only computers "
                "with NearShare can be trusted.", selectable=False))
            self._add(empty)
            return
        for device in devices:
            row = Adw.ExpanderRow(title=esc(device.label), subtitle=esc(
                f"Last used {ago(device.last_used)}" if device.last_used
                else f"Added {ago(device.added)}"))
            row.set_title_lines(0)
            row.set_subtitle_lines(0)
            row.add_prefix(Badge(device.name, 3, size=32))
            name = Adw.EntryRow(title="Name")
            name.set_text(device.label)

            def rename(_source, entry=name, device=device, row=row) -> None:
                label = entry.get_text().strip() or device.name
                if row.get_title() != esc(label):
                    store.rename(device.key, label)
                    row.set_title(esc(label))

            name.connect("entry-activated", rename)
            leave = Gtk.EventControllerFocus()
            leave.connect("leave", rename)
            name.add_controller(leave)
            row.add_row(name)
            remove = Gtk.Button(label="Stop Trusting", margin_top=8,
                                margin_bottom=8, margin_start=12, margin_end=12,
                                css_classes=["destructive-action"])
            label_widget(remove, f"Stop trusting {device.label}")

            def on_remove(_button, device=device) -> None:
                store.remove(device.key)
                self.refresh()
                self.window.toast(f"{device.label} has to ask again")

            remove.connect("clicked", on_remove)
            row.add_row(Adw.PreferencesRow(child=remove, activatable=False,
                                           focusable=False))
            self._add(row)

    def _add(self, row: Gtk.Widget) -> None:
        self.list.add(row)
        self._rows.append(row)


# ----------------------------------------------------------------- setup

def copy_button(get_text: Callable[[], str], window: "NearShareWindow",
                ) -> Gtk.Button:
    button = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy",
                        valign=Gtk.Align.CENTER, css_classes=["flat"])
    button.connect("clicked", lambda _b: window.copy(get_text()))
    return button


class SetupPage(Page):
    """What is not set up yet. A step that is done says so; one that only
    a command in a terminal can do shows that command."""

    def build(self) -> None:
        group = self.group("Right-click menu")
        self.menu_row = wrapping(Adw.ActionRow(
            title="“Send with NearShare”", selectable=False))
        self.menu_icon = Gtk.Image()
        self.menu_row.add_prefix(self.menu_icon)
        self._command = ""
        self.menu_copy = copy_button(lambda: self._command, self.window)
        self.menu_row.add_suffix(self.menu_copy)
        group.add(self.menu_row)

        self.more = self.group("Optional")
        self.shortcut_row = wrapping(Adw.ActionRow(
            title="Keyboard shortcut to show or hide this computer",
            selectable=False))
        self.shortcut_icon = Gtk.Image()
        self.shortcut_row.add_prefix(self.shortcut_icon)
        self.more.add(self.shortcut_row)
        self.interface_rows: dict[str, Adw.ActionRow] = {}
        for name, title, why in SNAP_INTERFACES:
            command = f"sudo snap connect nearshare:{name}"
            row = wrapping(Adw.ActionRow(
                title=title, visible=False, selectable=False,
                subtitle=f"{why} Run in a terminal: {command}"))
            row.add_prefix(
                Gtk.Image.new_from_icon_name("dialog-information-symbolic"))
            row.add_suffix(copy_button(lambda command=command: command,
                                       self.window))
            self.more.add(row)
            self.interface_rows[name] = row

        self.button = Gtk.Button(label="Set Up Now", halign=Gtk.Align.CENTER,
                                 css_classes=["pill", "suggested-action"],
                                 visible=False)
        self.button.connect("clicked", self._on_clicked)
        self.column.append(self.button)

    def refresh(self) -> None:
        self.window.refresh_setup_status()

    def show_status(self, status: dict[str, Any]) -> str:
        """Fill the page; a few words for the link to it."""
        def mark(image: Gtk.Image, done: bool) -> None:
            image.set_from_icon_name("object-select-symbolic" if done
                                     else "dialog-information-symbolic")

        self._command = status["menu_command"] or ""
        done = status["nautilus"]
        mark(self.menu_icon, done)
        self.menu_copy.set_visible(bool(self._command) and not done)
        self.menu_row.set_subtitle(esc(
            "Ready: right-click a file in your file manager" if done else
            "NearShare's sandbox keeps it from adding this itself. Run in a "
            f"terminal: {self._command}" if self._command else
            "Not there yet"))

        shortcut = status["shortcut"] and status["shortcut_accel"]
        mark(self.shortcut_icon, bool(shortcut))
        self.shortcut_row.set_subtitle(esc(
            cli.accelerator_label(status["shortcut_accel"]) if shortcut else
            "Not set. Set Up Now uses "
            + cli.accelerator_label(cli.DEFAULT_SHORTCUT_BINDING)
            if status["shortcut_fixable"] else
            "Add one in the system settings under Keyboard, with the command "
            "nearshare toggle"))
        missing = 0
        for name, row in self.interface_rows.items():
            absent = (status.get("snap_interfaces") or {}).get(name) is False
            row.set_visible(absent)
            missing += absent
        self.button.set_visible(status["anything_fixable"])
        todo = missing + (not done) + bool(
            not shortcut and status["shortcut_fixable"])
        self.todo = todo
        return ("Everything is set up" if not todo else
                "1 optional step left" if todo == 1 else
                f"{todo} optional steps left")

    def _on_clicked(self, _button: Gtk.Button) -> None:
        self.button.set_sensitive(False)
        self.button.set_label("Working…")

        async def work() -> None:
            await asyncio.to_thread(cli.run_install)

        def after(_result, exc: BaseException | None) -> None:
            self.button.set_sensitive(True)
            self.button.set_label("Set Up Now")
            if exc is not None:
                self.window.toast(f"Setup couldn't finish: {exc}")
            self.refresh()

        self.app.asyncio_thread.run_coroutine(work(), after)


# ---------------------------------------------------------------- direct

class DirectPage(Page):
    def build(self) -> None:
        self._loading = False
        group = self.group("", (
            "This computer becomes a small Wi-Fi network of its own. The "
            "other device joins it, and both can share files. Until you "
            "switch it off, this computer leaves its present Wi-Fi."))
        self.switch = wrapping(Adw.SwitchRow(title="Direct mode",
                                             subtitle="Experimental"))
        self.switch.connect("notify::active", self._on_switched)
        group.add(self.switch)
        self.problem = wrapping(Adw.ActionRow(visible=False, selectable=False))
        self.problem.add_prefix(
            Gtk.Image.new_from_icon_name("dialog-warning-symbolic"))
        self.problem_copy = copy_button(
            lambda: "sudo snap connect nearshare:network-manager", self.window)
        self.problem_copy.set_visible(bool(os.environ.get("SNAP")))
        self.problem.add_suffix(self.problem_copy)
        group.add(self.problem)

        self.join = self.group("Join with the other device",
                               "Scan the code, or choose the network by hand.")
        self.join.set_visible(False)
        self.code = QrCodeArea(size=232)
        box = Gtk.Box(halign=Gtk.Align.CENTER, margin_top=12, margin_bottom=12)
        box.append(self.code)
        self.join.add(Adw.PreferencesRow(child=box, activatable=False,
                                         focusable=False))
        self.network_row = wrapping(Adw.ActionRow(title="Network"))
        self.password_row = wrapping(Adw.ActionRow(title="Password"))
        self.password_row.add_suffix(copy_button(
            lambda: self.app.hotspot.password or "", self.window))
        self.join.add(self.network_row)
        self.join.add(self.password_row)

    def refresh(self) -> None:
        self._show(self.app.hotspot.active)

    def _show(self, on: bool, problem: str = "") -> None:
        self._loading = True
        self.switch.set_active(on)
        self._loading = False
        self.switch.set_sensitive(True)
        self.switch.set_subtitle("On" if on else "Experimental")
        self.problem.set_visible(bool(problem))
        self.problem.set_title(esc(problem))
        hotspot = self.app.hotspot
        self.join.set_visible(on)
        self.network_row.set_subtitle(esc(hotspot.ssid or ""))
        self.password_row.set_subtitle(esc(hotspot.password or ""))
        self.code.set_text(wifi_qr_payload(hotspot.ssid, hotspot.password)
                           if on else "")

    def _on_switched(self, row: Adw.SwitchRow, _pspec) -> None:
        if self._loading:
            return
        on = row.get_active()
        row.set_sensitive(False)
        row.set_subtitle("Starting…" if on else "Stopping…")
        self.problem.set_visible(False)

        def after(_result, exc: BaseException | None) -> None:
            if exc is None:
                self._show(self.app.hotspot.active)
                return
            message = (str(exc) if isinstance(exc, HotspotError)
                       else f"Something unexpected went wrong: {exc}")
            if os.environ.get("SNAP"):
                message += (". The snap needs this once, in a terminal: sudo "
                            "snap connect nearshare:network-manager")
            self._show(self.app.hotspot.active,
                       message[:1].upper() + message[1:])

        hotspot = self.app.hotspot
        self.app.asyncio_thread.run_coroutine(
            hotspot.start() if on else hotspot.stop(), after)
