"""NearShare's icon in the top bar or system tray.

A StatusNotifierItem with its menu (com.canonical.dbusmenu), spoken
directly over D-Bus: the protocol that Ubuntu's top bar, KDE, Xfce, MATE
and Cinnamon understand. Plain GNOME, as in Fedora, has no place for such
icons; then nobody owns the watcher's name, and `available` says so.

Nothing here runs by itself. The desktop asks for what it wants to show,
and is told when that changes. If the panel is restarted, the watcher's
name comes back and the icon is registered again, once.

A strict snap may do all of this through the `desktop-legacy` interface,
which is connected by itself, but only with these object paths, and without
a bus name of its own; the connection's unique name does as well.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib  # noqa: E402

from .notify import session_bus  # noqa: E402

log = logging.getLogger("nearshare.ui.topbar")

WATCHER = "org.kde.StatusNotifierWatcher"
ITEM_PATH = "/StatusNotifierItem"
MENU_PATH = "/StatusNotifierItem/menu"
# The panel reads the icons itself. It cannot look into a Flatpak, which
# therefore exports them to the desktop's icon theme (see its manifest).
ICONS = "" if Path("/.flatpak-info").exists() \
    else str(Path(__file__).resolve().parent / "icons")

_ITEM_XML = """<node><interface name="org.kde.StatusNotifierItem">
<property name="Category" type="s" access="read"/>
<property name="Id" type="s" access="read"/>
<property name="Title" type="s" access="read"/>
<property name="Status" type="s" access="read"/>
<property name="IconName" type="s" access="read"/>
<property name="IconThemePath" type="s" access="read"/>
<property name="IconAccessibleDesc" type="s" access="read"/>
<property name="AttentionIconName" type="s" access="read"/>
<property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
<property name="ItemIsMenu" type="b" access="read"/>
<property name="Menu" type="o" access="read"/>
<method name="Activate"><arg name="x" type="i" direction="in"/>
<arg name="y" type="i" direction="in"/></method>
<method name="SecondaryActivate"><arg name="x" type="i" direction="in"/>
<arg name="y" type="i" direction="in"/></method>
<method name="ContextMenu"><arg name="x" type="i" direction="in"/>
<arg name="y" type="i" direction="in"/></method>
<method name="Scroll"><arg name="delta" type="i" direction="in"/>
<arg name="orientation" type="s" direction="in"/></method>
<method name="ProvideXdgActivationToken">
<arg name="token" type="s" direction="in"/></method>
<signal name="NewIcon"/><signal name="NewToolTip"/>
<signal name="NewAttentionIcon"/>
<signal name="NewStatus"><arg name="status" type="s"/></signal>
</interface></node>"""

_MENU_XML = """<node><interface name="com.canonical.dbusmenu">
<property name="Version" type="u" access="read"/>
<property name="TextDirection" type="s" access="read"/>
<property name="Status" type="s" access="read"/>
<property name="IconThemePath" type="as" access="read"/>
<method name="GetLayout"><arg type="i" name="parentId" direction="in"/>
<arg type="i" name="recursionDepth" direction="in"/>
<arg type="as" name="propertyNames" direction="in"/>
<arg type="u" name="revision" direction="out"/>
<arg type="(ia{sv}av)" name="layout" direction="out"/></method>
<method name="GetGroupProperties"><arg type="ai" name="ids" direction="in"/>
<arg type="as" name="propertyNames" direction="in"/>
<arg type="a(ia{sv})" name="properties" direction="out"/></method>
<method name="GetProperty"><arg type="i" name="id" direction="in"/>
<arg type="s" name="name" direction="in"/>
<arg type="v" name="value" direction="out"/></method>
<method name="Event"><arg type="i" name="id" direction="in"/>
<arg type="s" name="eventId" direction="in"/>
<arg type="v" name="data" direction="in"/>
<arg type="u" name="timestamp" direction="in"/></method>
<method name="EventGroup"><arg type="a(isvu)" name="events" direction="in"/>
<arg type="ai" name="idErrors" direction="out"/></method>
<method name="AboutToShow"><arg type="i" name="id" direction="in"/>
<arg type="b" name="needUpdate" direction="out"/></method>
<method name="AboutToShowGroup"><arg type="ai" name="ids" direction="in"/>
<arg type="ai" name="updatesNeeded" direction="out"/>
<arg type="ai" name="idErrors" direction="out"/></method>
<signal name="LayoutUpdated"><arg type="u" name="revision"/>
<arg type="i" name="parent"/></signal>
<signal name="ItemsPropertiesUpdated">
<arg type="a(ia{sv})" name="updatedProps"/>
<arg type="a(ias)" name="removedProps"/></signal>
</interface></node>"""


@dataclass(frozen=True)
class State:
    visible: bool = False
    busy: bool = False       # something is being sent or received
    waiting: str = ""        # a question for the person, in a few words

    @property
    def icon(self) -> str:
        return "dev.dhivalabs.nearshare-" + ("waiting" if self.waiting else "busy" if self.busy
                               else "visible" if self.visible else "hidden") \
            + "-symbolic"

    @property
    def words(self) -> str:
        return self.waiting or (
            "Sharing files" if self.busy else
            "Visible to nearby devices" if self.visible else "Hidden")


# id, action, label; the ids stay the same for as long as we run.
_ITEMS = ((1, "waiting", ""), (2, "", ""),
          (3, "visible", "Visible to Nearby Devices"), (4, "", ""),
          (5, "send", "Send Files…"), (6, "open", "Open NearShare"),
          (7, "received", "Received Files"), (8, "settings", "Settings"),
          (9, "", ""), (10, "quit", "Quit"))


class TopBarIcon:
    def __init__(self, on_action: Callable[[str], None],
                 on_available: Callable[[bool], None],
                 bus: Gio.DBusConnection | None = None,
                 icons: str = ICONS) -> None:
        self._on_action, self._on_available = on_action, on_available
        self._bus = bus or session_bus()
        self._icons = icons
        self.state = State()
        self.available = False
        self._revision = 1
        self._objects: list[int] = []
        self._watch = 0

    # ---------------------------------------------------------- lifetime

    def start(self) -> None:
        if self._bus is None or self._watch:
            return
        item = Gio.DBusNodeInfo.new_for_xml(_ITEM_XML).interfaces[0]
        menu = Gio.DBusNodeInfo.new_for_xml(_MENU_XML).interfaces[0]
        try:
            self._objects = [
                self._bus.register_object(ITEM_PATH, item, self._item_call,
                                          self._item_get, None),
                self._bus.register_object(MENU_PATH, menu, self._menu_call,
                                          self._menu_get, None)]
        except GLib.Error as exc:
            log.info("no icon in the top bar: %s", exc.message)
            return
        self._watch = Gio.bus_watch_name_on_connection(
            self._bus, WATCHER, Gio.BusNameWatcherFlags.NONE,
            lambda *_: self._register(), lambda *_: self._set_available(False))

    def stop(self) -> None:
        if self._watch:
            Gio.bus_unwatch_name(self._watch)
            self._watch = 0
        for number in self._objects:
            self._bus.unregister_object(number)
        self._objects = []
        self.available = False

    def desktop_has_place(self) -> bool:
        if self._watch or self._bus is None:
            return self.available
        try:
            return self._bus.call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus",
                "org.freedesktop.DBus", "NameHasOwner",
                GLib.Variant("(s)", (WATCHER,)), None,
                Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
        except GLib.Error:
            return False

    def _register(self) -> None:
        def done(bus: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
            try:
                bus.call_finish(result)
            except GLib.Error as exc:
                log.info("the panel took no icon: %s", exc.message)
                self._set_available(False)
            else:
                self._set_available(True)

        self._bus.call(
            WATCHER, "/StatusNotifierWatcher", WATCHER,
            "RegisterStatusNotifierItem",
            GLib.Variant("(s)", (self._bus.get_unique_name(),)), None,
            Gio.DBusCallFlags.NONE, -1, None, done)

    def _set_available(self, available: bool) -> None:
        if available != self.available:
            self.available = available
            self._on_available(available)

    def update(self, state: State) -> None:
        old, self.state = self.state, state
        if state == old or not self._objects:
            return

        def tell(path: str, interface: str, signal: str,
                 value: GLib.Variant | None = None) -> None:
            self._bus.emit_signal(None, path, interface, signal, value)

        item = "org.kde.StatusNotifierItem"
        if state.icon != old.icon:
            tell(ITEM_PATH, item, "NewIcon")
        tell(ITEM_PATH, item, "NewToolTip")
        if (state.visible, state.waiting) != (old.visible, old.waiting):
            self._revision += 1
            tell(MENU_PATH, "com.canonical.dbusmenu", "LayoutUpdated",
                 GLib.Variant("(ui)", (self._revision, 0)))

    # -------------------------------------------------------------- item

    def _item_get(self, _bus, _sender, _path, _interface, name) -> GLib.Variant:
        return {
            "Category": GLib.Variant("s", "Communications"),
            "Id": GLib.Variant("s", "nearshare"),
            "Title": GLib.Variant("s", "NearShare"),
            "Status": GLib.Variant("s", "Active"),
            "IconName": GLib.Variant("s", self.state.icon),
            "IconThemePath": GLib.Variant("s", self._icons),
            "IconAccessibleDesc": GLib.Variant(
                "s", f"NearShare: {self.state.words}"),
            "AttentionIconName": GLib.Variant("s", self.state.icon),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", (
                "", [], "NearShare", self.state.words)),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_PATH),
        }.get(name)

    def _item_call(self, _bus, _sender, _path, _interface, method, params,
                   invocation) -> None:
        invocation.return_value(None)
        if method in ("Activate", "SecondaryActivate"):
            self._on_action("open")
        elif method == "ProvideXdgActivationToken":
            self._on_action("token:" + params.unpack()[0])

    # -------------------------------------------------------------- menu

    def _properties(self, number: int) -> dict[str, GLib.Variant]:
        if number == 0:
            return {"children-display": GLib.Variant("s", "submenu")}
        entry = next((e for e in _ITEMS if e[0] == number), None)
        if entry is None:
            return {}
        _id, action, label = entry
        if not action:
            shown = bool(self.state.waiting) if number == 2 else True
            return {"type": GLib.Variant("s", "separator"),
                    "visible": GLib.Variant("b", shown)}
        props = {"label": GLib.Variant(
            "s", (label or self.state.waiting).replace("_", "__")),
            "enabled": GLib.Variant("b", True),
            "visible": GLib.Variant(
                "b", action != "waiting" or bool(self.state.waiting))}
        if action == "visible":
            props["toggle-type"] = GLib.Variant("s", "checkmark")
            props["toggle-state"] = GLib.Variant("i", int(self.state.visible))
        return props

    def _layout(self, parent: int) -> GLib.Variant:
        children = [GLib.Variant("(ia{sv}av)", (e[0], self._properties(e[0]), []))
                    for e in _ITEMS] if parent == 0 else []
        return GLib.Variant("(ia{sv}av)",
                            (parent, self._properties(parent), children))

    def _menu_get(self, _bus, _sender, _path, _interface, name) -> GLib.Variant:
        return {"Version": GLib.Variant("u", 3),
                "TextDirection": GLib.Variant("s", "ltr"),
                "Status": GLib.Variant("s", "normal"),
                "IconThemePath": GLib.Variant("as", [])}.get(name)

    def _menu_call(self, _bus, _sender, _path, _interface, method, params,
                   invocation) -> None:
        args: Any = params.unpack()
        if method == "GetLayout":
            invocation.return_value(GLib.Variant.new_tuple(
                GLib.Variant("u", self._revision), self._layout(args[0])))
        elif method == "GetGroupProperties":
            numbers = args[0] or [0, *(e[0] for e in _ITEMS)]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (
                [(n, self._properties(n)) for n in numbers],)))
        elif method == "GetProperty":
            value = self._properties(args[0]).get(args[1])
            invocation.return_value(GLib.Variant(
                "(v)", (value or GLib.Variant("s", ""),)))
        elif method == "Event":
            invocation.return_value(None)
            self._event(args[0], args[1])
        elif method == "EventGroup":
            invocation.return_value(GLib.Variant("(ai)", ([],)))
            for number, event, _data, _time in args[0]:
                self._event(number, event)
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))

    def _event(self, number: int, event: str) -> None:
        action = next((e[1] for e in _ITEMS if e[0] == number), "")
        if event == "clicked" and action:
            self._on_action("open" if action == "waiting" else action)
