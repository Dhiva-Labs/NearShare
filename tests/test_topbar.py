"""The icon in the top bar, against a panel of our own on a private bus.

Starts a session bus for itself, never touching the one of the desktop, and
passes without testing where that is not possible.

Run:  .venv/bin/python -m tests.test_topbar
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

SKIP = None
try:
    import nearshare.__main__  # noqa: F401  (makes gi importable)
    from gi.repository import GLib

    from nearshare.ui.topbar import ITEM_PATH, MENU_PATH, State, TopBarIcon
    from tests.fake_desktop import Panel, connect
except (ImportError, ValueError, SystemExit) as problem:
    # As in the CI job that only has Python; the one that installs the
    # package runs this with everything there.
    SKIP = str(problem).splitlines()[0]

ITEM, MENU = "org.kde.StatusNotifierItem", "com.canonical.dbusmenu"


def wait_for(condition, timeout: float = 10) -> None:
    context, end = GLib.MainContext.default(), time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out"
        context.iteration(False)
        time.sleep(0.002)


def ask(panel: "Panel", name: str, path: str, interface: str, method: str,
        args: "GLib.Variant | None" = None):
    """As a panel does; our side answers from the same main loop."""
    got: list = []

    def answered(bus, result) -> None:
        try:
            got.append(bus.call_finish(result))
        except GLib.Error as exc:
            got.append(exc)

    panel.bus.call(name, path, interface, method, args, None, 0, 5000, None,
                   answered)
    wait_for(lambda: got)
    if isinstance(got[0], GLib.Error):
        raise got[0]
    return got[0].unpack()


def properties(panel: Panel, icon: str) -> dict:
    return ask(panel, icon, ITEM_PATH, "org.freedesktop.DBus.Properties",
               "GetAll", GLib.Variant("(s)", (ITEM,)))[0]


def menu(panel: Panel, icon: str) -> dict:
    _revision, (_root, _props, children) = ask(
        panel, icon, MENU_PATH, MENU, "GetLayout",
        GLib.Variant("(iias)", (0, -1, [])))
    return {props["label"]: (number, props)
            for number, props, _none in children
            if props.get("visible") and "label" in props}


def main() -> int:
    if SKIP is not None:
        print(f"TOP BAR TESTS SKIPPED: GTK is not importable: {SKIP}")
        return 0
    if not os.environ.get("NEARSHARE_TEST_BUS"):
        if shutil.which("dbus-run-session") is None:
            print("TOP BAR TESTS SKIPPED: no dbus-run-session")
            return 0
        return subprocess.run(
            ["dbus-run-session", "--", sys.executable, "-m",
             "tests.test_topbar"],
            env={**os.environ, "NEARSHARE_TEST_BUS": "1"}).returncode
    actions: list[str] = []
    places: list[bool] = []
    icon = TopBarIcon(actions.append, places.append, bus=connect())

    # No panel: nothing happens, and it says so.
    assert not icon.desktop_has_place()
    icon.start()
    icon.update(State(visible=True))
    assert not icon.available
    print("no place for icons: known, and harmless")

    panel = Panel()
    panel.listen()
    wait_for(lambda: panel.items and icon.available)
    icon.start()  # twice is once
    wait_for(lambda: places == [True])
    (name,) = panel.items
    shown = properties(panel, name)
    assert shown["Title"] == "NearShare" and shown["Menu"] == MENU_PATH
    assert shown["IconName"].endswith("-visible-symbolic")
    assert os.path.isfile(os.path.join(shown["IconThemePath"],
                                       shown["IconName"] + ".svg"))

    seen = set()
    for state in (State(), State(visible=True), State(True, True),
                  State(True, True, "Pixel wants to send you 1 file")):
        panel.signals.clear()
        icon.update(state)
        wait_for(lambda: "NewIcon" in panel.signals)
        shown = properties(panel, name)
        assert os.path.isfile(os.path.join(shown["IconThemePath"],
                                           shown["IconName"] + ".svg"))
        assert state.words in shown["IconAccessibleDesc"]
        seen.add(shown["IconName"])
    assert len(seen) == 4, "every state looks different"
    icon.update(State())
    print("one icon; hidden, visible, busy and waiting differ")

    entries = menu(panel, name)
    assert list(entries) == ["Visible to Nearby Devices", "Send Files…",
                             "Open NearShare", "Received Files", "Settings",
                             "Quit"]
    assert entries["Visible to Nearby Devices"][1]["toggle-state"] == 0
    icon.update(State(visible=True, waiting="A_b wants to send"))
    entries = menu(panel, name)
    assert entries["Visible to Nearby Devices"][1]["toggle-state"] == 1
    assert "A__b wants to send" in entries  # an underscore, no shortcut
    for label, (number, _props) in entries.items():
        ask(panel, name, MENU_PATH, MENU, "Event", GLib.Variant(
            "(isvu)", (number, "clicked", GLib.Variant("i", 0), 0)))
    assert actions == ["open", "visible", "send", "open", "received",
                       "settings", "quit"], actions
    ask(panel, name, MENU_PATH, MENU, "Event", GLib.Variant(
        "(isvu)", (999, "clicked", GLib.Variant("i", 0), 0)))
    ask(panel, name, MENU_PATH, MENU, "Event", GLib.Variant(
        "(isvu)", (5, "hovered", GLib.Variant("i", 0), 0)))
    assert len(actions) == 7
    ask(panel, name, ITEM_PATH, ITEM, "Activate", GLib.Variant("(ii)", (0, 0)))
    assert actions[-1] == "open"
    print("menu: complete, and every entry does what it says")

    panel.restart()
    wait_for(lambda: panel.items)
    time.sleep(0.05)
    wait_for(lambda: icon.available)
    assert panel.items == [name], "again, and only once"
    panel.vanish()
    wait_for(lambda: not icon.available)
    panel.items.clear()
    panel.appear()
    wait_for(lambda: panel.items == [name])
    icon.stop()
    try:
        properties(panel, name)
        raise AssertionError("still there")
    except GLib.Error:
        pass
    panel.restart()
    end = time.monotonic() + 0.3
    wait_for(lambda: time.monotonic() > end)
    assert not panel.items
    print("panel restarted: back once; stopped: gone")
    print("\nTOP BAR TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
