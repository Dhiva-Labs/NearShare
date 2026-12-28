"""The parts of a desktop that NearShare talks to over the session bus: a
notification service and a panel with a place for icons. For the tests, on
a private bus."""

from __future__ import annotations

from typing import Any

from gi.repository import Gio, GLib

NOTIFY, WATCHER = "org.freedesktop.Notifications", "org.kde.StatusNotifierWatcher"

_NOTIFY_XML = """<node><interface name="org.freedesktop.Notifications">
<method name="Notify"><arg type="s" direction="in"/><arg type="u" direction="in"/>
<arg type="s" direction="in"/><arg type="s" direction="in"/>
<arg type="s" direction="in"/><arg type="as" direction="in"/>
<arg type="a{sv}" direction="in"/><arg type="i" direction="in"/>
<arg type="u" direction="out"/></method>
<method name="CloseNotification"><arg type="u" direction="in"/></method>
<signal name="ActionInvoked"><arg type="u"/><arg type="s"/></signal>
<signal name="NotificationClosed"><arg type="u"/><arg type="u"/></signal>
</interface></node>"""

_WATCHER_XML = """<node><interface name="org.kde.StatusNotifierWatcher">
<method name="RegisterStatusNotifierItem"><arg type="s" direction="in"/></method>
</interface></node>"""


def connect() -> Gio.DBusConnection:
    """A connection of its own, as another program has."""
    return Gio.DBusConnection.new_for_address_sync(
        Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None),
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
        | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)


class _Service:
    name = path = xml = ""

    def __init__(self) -> None:
        self.bus = connect()
        self.bus.register_object(
            self.path, Gio.DBusNodeInfo.new_for_xml(self.xml).interfaces[0],
            self.call, None, None)
        self.appear()

    def _bus_call(self, method: str, args: GLib.Variant) -> None:
        self.bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                           "org.freedesktop.DBus", method, args, None,
                           Gio.DBusCallFlags.NONE, 5000, None)

    def appear(self) -> None:
        self._bus_call("RequestName", GLib.Variant("(su)", (self.name, 4)))

    def vanish(self) -> None:
        self._bus_call("ReleaseName", GLib.Variant("(s)", (self.name,)))


class Notifications(_Service):
    name, path, xml = NOTIFY, "/org/freedesktop/Notifications", _NOTIFY_XML

    def __init__(self) -> None:
        self.shown: dict[int, dict[str, Any]] = {}
        self.calls = 0
        self._last = 0
        super().__init__()

    def call(self, _bus, _sender, _path, _iface, method, params, invocation):
        args = params.unpack()
        if method == "CloseNotification":
            invocation.return_value(None)
            self.close(args[0])
            return
        self.calls += 1
        number = args[1] or self._last + 1
        self._last = max(self._last, number)
        flat = args[5]
        self.shown[number] = {
            "app": args[0], "title": args[3], "body": args[4],
            "actions": dict(zip(flat[::2], flat[1::2])),
            "urgency": args[6]["urgency"], "expires": args[7]}
        invocation.return_value(GLib.Variant("(u)", (number,)))

    def close(self, number: int) -> None:
        if self.shown.pop(number, None) is not None:
            self._signal("NotificationClosed",
                         GLib.Variant("(uu)", (number, 3)))

    def _signal(self, name: str, args: GLib.Variant) -> None:
        self.bus.emit_signal(None, self.path, self.name, name, args)

    def press(self, action: str) -> None:
        """On the newest one; it goes away, as on real desktops."""
        number = max(self.shown)
        assert action in self.shown[number]["actions"], self.shown[number]
        self._signal("ActionInvoked", GLib.Variant("(us)", (number, action)))
        self.close(number)


class Panel(_Service):
    name, path, xml = WATCHER, "/StatusNotifierWatcher", _WATCHER_XML

    def __init__(self) -> None:
        self.items: list[str] = []
        self.signals: list[str] = []
        super().__init__()

    def call(self, _bus, _sender, _path, _iface, _method, params, invocation):
        self.items.append(params.unpack()[0])
        invocation.return_value(None)

    def restart(self) -> None:
        self.vanish()
        self.items.clear()
        self.appear()

    def listen(self) -> None:
        self.bus.signal_subscribe(
            None, None, None, None, None, Gio.DBusSignalFlags.NONE,
            lambda _b, _s, path, _i, name, _p: path.startswith(
                "/StatusNotifierItem") and self.signals.append(name))
