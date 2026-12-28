"""The background portal: how a Flatpak asks to go on without a window and
to be started at login. GNOME then lists it under Background Apps in the
quick settings, with a button to quit it."""

from __future__ import annotations

import logging
import secrets
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib  # noqa: E402

log = logging.getLogger("nearshare.ui.portal")

_NAME = "org.freedesktop.portal.Desktop"
_PATH = "/org/freedesktop/portal/desktop"


def request_background(bus: Gio.DBusConnection | None, at_login: bool,
                       done: Callable[[bool, bool], None]) -> None:
    """done(may run in the background, starts at login)."""
    if bus is None:
        done(False, False)
        return
    token = "nearshare" + secrets.token_hex(8)
    sender = bus.get_unique_name()[1:].replace(".", "_")
    subscription = 0

    def finish(background: bool, login: bool) -> None:
        nonlocal subscription
        if subscription:
            bus.signal_unsubscribe(subscription)
            subscription = 0
            done(background, login)

    def on_response(*args) -> None:
        code, results = args[5].unpack()
        finish(code == 0 and bool(results.get("background")),
               code == 0 and bool(results.get("autostart")))

    def called(_bus, result: Gio.AsyncResult) -> None:
        try:
            bus.call_finish(result)
        except GLib.Error as exc:
            log.info("no background portal: %s", exc.message)
            finish(False, False)

    subscription = bus.signal_subscribe(
        _NAME, "org.freedesktop.portal.Request", "Response",
        f"{_PATH}/request/{sender}/{token}", None, Gio.DBusSignalFlags.NONE,
        on_response)
    bus.call(_NAME, _PATH, "org.freedesktop.portal.Background",
             "RequestBackground", GLib.Variant("(sa{sv})", ("", {
                 "handle_token": GLib.Variant("s", token),
                 "reason": GLib.Variant(
                     "s", "Receive files from nearby devices"),
                 "autostart": GLib.Variant("b", at_login),
                 "commandline": GLib.Variant(
                     "as", ["nearshare", "gui", "--background"]),
             })), None, Gio.DBusCallFlags.NONE, -1, None, called)
