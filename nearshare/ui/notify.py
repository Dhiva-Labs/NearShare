"""Desktop notifications that can be answered, changed and taken back.

Spoken directly to the desktop's notification service
(org.freedesktop.Notifications), not through GApplication: that needs a
name of its own on the session bus, which a strict snap cannot have, and
so the snap never showed a single notification. This service is one the
snap's `desktop` interface allows.

One notification per key: showing another one with the same key replaces
it in place. Only the notification service itself can say that a button was
pressed; the answers are matched to its address on the bus.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib  # noqa: E402

from .style import APP_ID  # noqa: E402

log = logging.getLogger("nearshare.ui.notify")

_NAME = "org.freedesktop.Notifications"
_PATH = "/org/freedesktop/Notifications"
LOW, NORMAL, CRITICAL = 0, 1, 2


def session_bus() -> Gio.DBusConnection | None:
    try:
        return Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except GLib.Error as exc:
        log.info("no session bus: %s", exc.message)
        return None


def do_not_disturb(bus: Gio.DBusConnection | None = None) -> bool:
    """Whether the person has asked for quiet. GNOME shows critical
    notifications even then, and so does KDE by default, so we must not
    send any. KDE says so in a property that others do not have."""
    if bus is not None:
        try:
            if bus.call_sync(
                    _NAME, _PATH, "org.freedesktop.DBus.Properties", "Get",
                    GLib.Variant("(ss)", (_NAME, "Inhibited")), None,
                    Gio.DBusCallFlags.NO_AUTO_START, 300, None).unpack()[0]:
                return True
        except GLib.Error:
            pass
    source = Gio.SettingsSchemaSource.get_default()
    schema = source and source.lookup("org.gnome.desktop.notifications", True)
    if not schema or not schema.has_key("show-banners"):
        return False
    return not Gio.Settings.new_full(schema, None, None).get_boolean(
        "show-banners")


class Notifier:
    def __init__(self, on_action: Callable[[str, str, str], None],
                 bus: Gio.DBusConnection | None = None) -> None:
        """on_action(key, action, activation token); the action "default"
        is a click on the notification itself."""
        self._bus = bus or session_bus()
        self._on_action = on_action
        self._ids: dict[str, int] = {}       # key: the service's number
        self._waiting: dict[str, tuple] = {}  # not sent yet, by key
        self._sending: set[str] = set()
        self._tokens: dict[int, str] = {}
        if self._bus is not None:
            for signal, handler in (("ActionInvoked", self._on_invoked),
                                    ("NotificationClosed", self._on_closed),
                                    ("ActivationToken", self._on_token)):
                self._bus.signal_subscribe(
                    _NAME, _NAME, signal, _PATH, None,
                    Gio.DBusSignalFlags.NONE, handler)

    def quiet(self) -> bool:
        return do_not_disturb(self._bus)

    def show(self, key: str, title: str, body: str,
             actions: list[tuple[str, str]] = (), urgency: int = NORMAL,
             stays: bool = False) -> None:
        """stays: on screen until answered or withdrawn, where the desktop
        offers that; elsewhere it waits in the list."""
        if self._bus is None:
            return
        self._waiting[key] = (title, body, tuple(actions), urgency, stays)
        self._send(key)

    def withdraw(self, key: str) -> None:
        self._waiting.pop(key, None)
        number = self._ids.pop(key, None)
        if number is not None and self._bus is not None:
            self._bus.call(_NAME, _PATH, _NAME, "CloseNotification",
                           GLib.Variant("(u)", (number,)), None,
                           Gio.DBusCallFlags.NONE, -1, None, None)
        elif key in self._sending:
            self._waiting[key] = None  # as soon as it has a number

    def withdraw_all(self) -> None:
        """On the way out: also what is only just being sent."""
        for key in {*self._ids, *self._waiting, *self._sending}:
            self.withdraw(key)
        if self._bus is not None:
            try:
                self._bus.flush_sync(None)
            except GLib.Error as exc:
                log.debug("flush: %s", exc.message)

    def _send(self, key: str) -> None:
        # One call at a time per key: its answer has the number that the
        # next one replaces.
        if key in self._sending or key not in self._waiting:
            return
        entry = self._waiting.pop(key)
        if entry is None:
            self.withdraw(key)
            return
        title, body, actions, urgency, stays = entry
        flat = ["default", "Open NearShare"]
        for action, label in actions:
            flat += [action, label]
        hints: dict[str, Any] = {
            "urgency": GLib.Variant("y", urgency),
            "desktop-entry": GLib.Variant(
                "s", f"{os.environ.get('SNAP_INSTANCE_NAME', 'nearshare')}_gui"
                if os.environ.get("SNAP") else APP_ID),
            "category": GLib.Variant("s", "transfer"),
        }
        self._sending.add(key)
        self._bus.call(
            _NAME, _PATH, _NAME, "Notify",
            GLib.Variant("(susssasa{sv}i)", (
                "NearShare", self._ids.get(key, 0), APP_ID, title,
                # Some desktops take markup in the text.
                GLib.markup_escape_text(body), flat, hints,
                0 if stays else -1)),
            GLib.VariantType("(u)"), Gio.DBusCallFlags.NONE, -1, None,
            lambda bus, result: self._sent(key, bus, result))

    def _sent(self, key: str, bus: Gio.DBusConnection,
              result: Gio.AsyncResult) -> None:
        self._sending.discard(key)
        try:
            self._ids[key] = bus.call_finish(result).unpack()[0]
        except GLib.Error as exc:
            log.info("no notification: %s", exc.message)
        self._send(key)

    def _key(self, number: int) -> str | None:
        return next((k for k, n in self._ids.items() if n == number), None)

    def _on_token(self, *args) -> None:
        number, token = args[5].unpack()
        if self._key(number) is not None:
            self._tokens[number] = token

    def _on_invoked(self, *args) -> None:
        number, action = args[5].unpack()
        key = self._key(number)
        if key is not None:
            self._on_action(key, action, self._tokens.pop(number, ""))

    def _on_closed(self, *args) -> None:
        number, _reason = args[5].unpack()
        self._tokens.pop(number, None)
        key = self._key(number)
        if key is not None:
            del self._ids[key]
