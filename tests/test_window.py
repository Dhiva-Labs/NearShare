"""The real application, driven the way a person and a phone would.

Needs PyGObject, GTK 4 and libadwaita, a display and a session bus of its
own; without them it says so and passes, because the plain test job in CI
has none of these. The .deb job runs it under Xvfb:

    GDK_BACKEND=x11 GSK_RENDERER=cairo xvfb-run -a dbus-run-session -- \\
        .venv/bin/python -m tests.test_window
"""

from __future__ import annotations

import asyncio
import gc
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock


def _unavailable() -> str | None:
    if not os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return "no X display of its own"
    try:
        import nearshare.__main__  # noqa: F401
        from gi.repository import Gdk
    except (ImportError, ValueError, SystemExit) as exc:
        return f"GTK is not importable: {str(exc).splitlines()[0]}"
    return None if Gdk.Display.get_default() else "cannot open the display"


SKIP = _unavailable()
if SKIP is None:
    from gi.repository import Adw, Gio, GLib, Gtk

    from nearshare.core.connection import Events, FileOffer, TransferRequest
    from nearshare.core.mdns import Peer
    from nearshare.core.service import NearShareService
    from nearshare.proto import wire_format_pb2 as wf
    from nearshare.ui import app as app_mod, picker
    from nearshare.ui.nearby import identity
    from tests.fake_desktop import Notifications
    from tests.test_hostile_peer import introduction
    from nearshare.core.trust import TrustStore
    from tests.test_payload_routing import FakeSender
    from tests.test_qr import Phone as ScanningPhone
    from tests.test_trust import Laptop

TMP = Path(tempfile.mkdtemp(prefix="ns-window-"))


class Outside:
    """The other devices: an event loop in a thread of its own."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def do(self, coroutine, timeout: float = 20):
        """Run it there while the window keeps working here."""
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        wait_for(future.done, timeout)
        return future.result()


def wait_for(condition, timeout: float = 20) -> None:
    context, end = GLib.MainContext.default(), time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "timed out waiting for the window"
        while context.pending():
            context.iteration(False)
        time.sleep(0.005)


def pump(seconds: float) -> None:
    end = time.monotonic() + seconds
    wait_for(lambda: time.monotonic() > end)


async def phone(port: int, name: str, source: str) -> "FakeSender":
    sender = FakeSender(*await asyncio.open_connection(
        "127.0.0.1", port, local_addr=(source, 0)))
    await sender.handshake(name)
    return sender


async def answer(sender: "FakeSender") -> int:
    return (await sender.recv_sharing_frame()).v1.connection_response.status


def find(widget, wanted):
    child = widget.get_first_child()
    while child is not None:
        if wanted(child):
            return child
        if (found := find(child, wanted)) is not None:
            return found
        child = child.get_next_sibling()
    return None


def press(dialog, label: str) -> None:
    pump(0.3)
    find(dialog, lambda w: isinstance(w, Gtk.Button)
         and w.get_label() == label).emit("clicked")


def card_button(window, label: str) -> "Gtk.Button":
    wait_for(lambda: window.card.button(label) is not None)
    return window.card.button(label)


def click(window, label: str) -> None:
    """Press a button on the card, once it works."""
    wait_for(card_button(window, label).get_sensitive)
    window.card.button(label).emit("clicked")


def test_receive(app, outside: Outside, desk: "Notifications") -> None:
    port = app.service.port
    name = "Tom & Ana's <b>phone</b>"
    sender = outside.do(phone(port, name, "127.0.0.2"))
    pump(0.1)
    assert app.window is None, "a connection alone must not show anything"
    outside.do(sender.send_sharing_frame(introduction(files=[("a.txt", 5, 10)])))
    wait_for(lambda: desk.shown)
    window = app.window
    assert not window.get_visible(), "nothing may jump in front"
    (note,) = desk.shown.values()
    assert note["title"] == f"{name} wants to send you 1 file (10\u00a0B)"
    assert sender.pin in note["body"] and note["app"] == "NearShare"
    assert note["urgency"] == 2 and note["expires"] == 0
    assert [note["actions"][a] for a in ("yes", "no")] == ["Accept", "Decline"]
    (session,) = window._questions
    # The same question is in the window, and not to be accepted by accident.
    app.show([])
    assert window.card.current == session and window.card.get_reveal_child()
    accept = card_button(window, "Accept")
    assert not accept.get_sensitive(), \
        "Accept must not work the moment it appears"
    assert not window.get_focus() or \
        not window.get_focus().is_ancestor(window.card), "took the keyboard"
    assert not accept.has_css_class("default")

    desk.press("yes")
    assert outside.do(answer(sender)) == wf.ConnectionResponseFrame.ACCEPT
    row = window._active[session]
    assert name in row.title_label.get_label()
    window.set_visible(False)
    outside.do(sender.send_file_chunk(5, 10, 0, b"01234", "a.txt", False))
    wait_for(lambda: row.done == 5)
    # In the same place: progress, then the result.
    moment = window.card.moments[session]
    assert moment.title == "Receiving 1 file" and moment.fraction == 0.5
    outside.do(sender.send_file_chunk(5, 10, 5, b"56789", "a.txt", True))
    wait_for(lambda: row.finished)
    assert (app.service.download_dir / "a.txt").read_bytes() == b"0123456789"
    moment = window.card.moments[session]
    assert moment.title == "Saved in mine", moment.title
    assert [b.label for b in moment.buttons] == ["_Open", "_Show in Files", "Done"]
    wait_for(lambda: desk.shown)
    (note,) = desk.shown.values()
    assert note["title"] == "Saved in mine" and note["urgency"] == 1
    assert "folder" in note["actions"]
    desk.close(next(iter(desk.shown)))
    app.show([])
    click(window, "Done")
    # Offered once, and off until somebody says so.
    from nearshare.ui import prefs
    assert prefs.keep_running() is None
    wait_for(lambda: window.card.current == "background")
    click(window, "Keep Running")
    assert prefs.keep_running() is True
    assert not window.card.moments and not window._offer_due
    assert row.open_button.get_visible() and row.folder_button.get_visible()
    window.toast(f"{name} & more")  # must not be taken for markup
    pump(0.2)
    print("receive: notified, accepted there, progress and result in one place")


def test_queue(app, outside: Outside, desk: "Notifications") -> None:
    """Several at once come one after the other, in one card."""
    window, senders = app.window, []
    window.set_visible(False)
    for i, source in enumerate(("127.0.0.21", "127.0.0.22", "127.0.0.23")):
        sender = outside.do(phone(app.service.port, f"Phone {i}", source))
        outside.do(sender.send_sharing_frame(introduction(files=[("q", 5, 10)])))
        wait_for(lambda: len(window._questions) == i + 1)
        senders.append(sender)
    wait_for(lambda: len(desk.shown) == 3)
    app.show([])
    assert window.card._title.get_label().startswith("Phone 0 wants")
    assert window.card._more.get_label() == "2 more waiting"
    # The first one gives up: its question and its notification go.
    outside.loop.call_soon_threadsafe(senders[0].writer.close)
    wait_for(lambda: len(window._questions) == 2)
    wait_for(lambda: not any(n["title"].startswith("Phone 0 wants")
                             for n in desk.shown.values()))
    assert window.card._title.get_label().startswith("Phone 1 wants")
    click(window, "Decline")
    assert outside.do(answer(senders[1])) == wf.ConnectionResponseFrame.REJECT
    assert window.card._title.get_label().startswith("Phone 2 wants")
    click(window, "Decline")
    assert outside.do(answer(senders[2])) == wf.ConnectionResponseFrame.REJECT
    wait_for(lambda: not desk.shown)
    assert not window._questions and not window._active
    for key in list(window.card.moments):
        window.card.drop(key)
    print("several requests: a queue, and withdrawn when the sender leaves")


def test_quiet(app, outside: Outside, desk: "Notifications") -> None:
    """Do Not Disturb: into the list, not over it."""
    app.window.set_visible(False)
    with mock.patch.object(app.notifier, "quiet", return_value=True):
        sender = outside.do(phone(app.service.port, "Pixel", "127.0.0.24"))
        outside.do(sender.send_sharing_frame(introduction(files=[("q", 5, 10)])))
        wait_for(lambda: desk.shown)
    assert next(iter(desk.shown.values()))["urgency"] == 1
    desk.press("no")
    assert outside.do(answer(sender)) == wf.ConnectionResponseFrame.REJECT
    app.show([])
    print("do not disturb: respected")


def test_receive_stopped_by_sender(app, outside: Outside) -> None:
    window = app.window
    # Gave up before the answer.
    sender = outside.do(phone(app.service.port, "Pixel", "127.0.0.3"))
    outside.do(sender.send_sharing_frame(introduction(files=[("b", 5, 10)])))
    wait_for(lambda: window._questions)
    outside.loop.call_soon_threadsafe(sender.writer.close)
    wait_for(lambda: not window._questions)
    assert not window._active

    # Cancelled half-way, while another device of the same name goes on.
    senders, sessions = [], []
    for source in ("127.0.0.4", "127.0.0.5"):
        sender = outside.do(phone(app.service.port, "Pixel", source))
        outside.do(sender.send_sharing_frame(introduction(files=[("c", 5, 10)])))
        wait_for(lambda: window._questions)
        sessions.append(next(iter(window._questions)))
        click(window, "Accept")
        assert outside.do(answer(sender)) == wf.ConnectionResponseFrame.ACCEPT
        senders.append(sender)
    first, second = (window._active[s] for s in sessions)
    outside.do(senders[0].send_file_chunk(5, 10, 0, b"01234", "c", False))
    cancel = wf.Frame(version=wf.Frame.V1)
    cancel.v1.type = wf.V1Frame.CANCEL
    outside.do(senders[0].send_sharing_frame(cancel))
    wait_for(lambda: first.finished)
    assert "cancelled" in first.subtitle_label.get_label()
    assert window.card.moments[sessions[0]].title == \
        "Couldn't receive from Pixel"
    assert not second.finished
    outside.do(senders[1].send_file_chunk(5, 10, 0, b"0123456789", "c", True))
    wait_for(lambda: second.finished)
    assert second.paths and not window._active
    for key in list(window.card.moments):
        window.card.drop(key)
    print("receive: a cancelled one ends its own row and no other")


def test_text(app, outside: Outside) -> None:
    window = app.window
    sender = outside.do(phone(app.service.port, "Pixel", "127.0.0.6"))
    outside.do(sender.send_sharing_frame(introduction(texts=[("hi", 9)])))
    wait_for(lambda: window._questions)
    assert "a piece of text" in window.card._title.get_label()
    click(window, "Accept")
    outside.do(answer(sender))
    outside.do(sender.send_bytes_payload(9, b"https://example.org/\0x"))
    wait_for(lambda: window.card.moments)
    assert window.card._text.get_label() == "https://example.org/x"
    assert card_button(window, "Open Link")
    click(window, "Copy")
    assert not window.card.moments
    print("text: shown, NUL and all, with Copy and Open Link")


def test_pages(app, outside: Outside) -> None:
    (TMP / "a file.txt").write_text("x")
    """Settings are part of the window, and what goes on stays in view."""
    from nearshare.ui import prefs
    window = app.window
    window.set_default_size(500, 700)
    pump(0.3)
    window.edit_name()
    page = window.pages["settings"]
    wait_for(lambda: page.name_row.is_ancestor(window))
    assert window.away and window.get_visible_dialog() is None
    page.name_row.set_text("x" * 40)
    pump(0.1)
    assert page.name_row.get_text() == "x" * 32
    page.name_row.set_text("Desk & <chair>")
    assert page.preview.get_label() == "Desk & <chair>"
    page.apply_name()
    wait_for(lambda: app.service.device_name == "Desk & <chair>")
    wait_for(lambda: "Desk" in window.visibility_row.get_subtitle())
    page.name_row.set_text("")
    page.apply_name()
    assert prefs.device_name() is None and page.name_row.get_text()

    # Visible: one thing, wherever it is switched.
    page.visible_row.set_active(False)
    wait_for(lambda: not app.service.visible)
    assert not window.visibility_row.get_active()
    page.duration_row.set_selected(1)
    assert prefs.visible_minutes() == 10 and not app._hide_timer
    window.visibility_row.set_active(True)
    wait_for(lambda: app.service.visible and app._hide_timer)
    wait_for(page.visible_row.get_active)
    page.duration_row.set_selected(0)
    assert not app._hide_timer

    folder = TMP / "elsewhere"
    folder.mkdir()
    page.use_folder(folder)
    assert app.service.download_dir == folder == prefs.download_dir()
    page.use_folder(Path("/proc"))
    assert app.service.download_dir == folder
    assert page.keep_row.get_active() and page.login_row.get_sensitive()
    page.login_row.set_active(True)
    assert app.starts_at_login()
    page.keep_row.set_active(False)
    assert not app.starts_at_login() and not prefs.keep_running()
    app._in_background = True  # as this test started it
    page.keep_row.set_active(True)

    # A request comes up on this page as on any other.
    sender = outside.do(phone(app.service.port, "Pixel", "127.0.0.31"))
    outside.do(sender.send_sharing_frame(introduction(files=[("d", 5, 10)])))
    wait_for(lambda: window._questions)
    pump(0.5)
    assert window.away and card_button(window, "Decline").get_mapped()
    click(window, "Decline")
    outside.do(answer(sender))

    # Two steps in, two steps back; never the same page twice.
    window.open_page("trusted")
    window.open_page("settings")
    assert window.nav.get_visible_page() is page
    for tag in ("setup", "direct", "trusted", "settings"):
        window.open_page(tag)
    window.nav.pop()
    assert not window.away
    # From another page, these two lead to where their effect is.
    window.set_default_size(500, 700)
    window.open_page("settings")
    window.stage_files([TMP / "a file.txt"])
    assert not window.away and window._staged
    window._set_staged([])
    window.open_page("settings")
    window.activate_action("win.look-again", None)
    assert not window.away
    app.service.download_dir = TMP / "new" / "folder"
    with mock.patch.object(app_mod, "_open_folder") as opened:
        app._on_top_bar("received")
    assert opened.call_args.args[0].is_dir()
    app.service.download_dir = folder
    window._show_shortcuts()
    app._show_about()
    pump(0.5)
    help_window = next(w for w in Gtk.Window.list_toplevels()
                       if isinstance(w, Gtk.ShortcutsWindow))
    assert help_window.get_mapped()
    help_window.destroy()
    window.get_visible_dialog().force_close()
    pump(0.4)
    print("pages: applied at once, requests stay in view, back leads back")


def test_send(app, outside: Outside) -> None:
    window = app.window
    files = [TMP / "one.txt", TMP / "எழுத்து.bin"]
    files[0].write_bytes(b"")  # empty files are files
    files[1].write_bytes(os.urandom(700_000))
    asked: list[TransferRequest] = []
    accept = [False]

    async def ask(request: TransferRequest) -> bool:
        asked.append(request)
        await asyncio.sleep(0.3)
        return accept[0]

    async def start() -> NearShareService:
        # A second one on this computer needs a runtime folder of its own.
        mine = os.environ["XDG_RUNTIME_DIR"]
        os.environ["XDG_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="ns-peer-")
        try:
            target = NearShareService("Ravi's laptop", TMP / "theirs",
                                      Events(on_transfer_request=ask))
            target.accept_while_hidden = True
            await target.start(visible=False)
        finally:
            os.environ["XDG_RUNTIME_DIR"] = mine
        return target

    target = outside.do(start())
    window.update_peers({"r": Peer("r", "", "Ravi's laptop", 3, "127.0.0.1",
                                   target.port)})
    # Files opened with NearShare wait, even with one device around.
    app.open([Gio.File.new_for_path(str(f)) for f in [*files, TMP]], "")
    wait_for(lambda: window._staged)
    pump(0.3)
    assert window._staged == files and not window._active and not asked
    button = window.devices.buttons["r"]
    assert button.has_css_class("ready")

    button.emit("clicked")
    assert not window._staged and not button.has_css_class("ready")
    (session, row), = window._active.items()
    wait_for(lambda: window.tray.pin_shown)
    wait_for(lambda: asked)
    assert "".join(d.get_label() for d in window.tray._pin._digits) == asked[0].pin
    wait_for(lambda: row.finished)
    assert "declined" in row.subtitle_label.get_label()
    assert not window.tray.pin_shown and row.retry_button.get_visible()

    accept[0] = True
    row.retry_button.emit("clicked")
    (row,) = window._active.values()
    wait_for(lambda: row.finished, 40)
    assert row.subtitle_label.get_label().startswith("Sent one.txt and"), \
        row.subtitle_label.get_label()
    for f in files:
        assert (TMP / "theirs" / f.name).read_bytes() == f.read_bytes()

    # Cancelled here, while the other side is still being asked.
    window._send_chosen("r", files[:1])
    (row,) = window._active.values()
    wait_for(lambda: len(asked) == 3)
    row.close_button.emit("clicked")
    assert row.finished and not window._active
    wait_for(lambda: not app.service._transfers)
    outside.do(target.stop())

    # Gone, but still in the list.
    window._send_chosen("r", files[:1])
    (row,) = window._active.values()
    wait_for(lambda: row.finished)
    assert "refused" in row.subtitle_label.get_label()
    window.update_peers({})
    row.retry_button.emit("clicked")
    pump(0.1)
    # Out of sight: the files are kept, and a code is the next step.
    assert not window._active and window._staged == files[:1]
    assert window.nav.get_visible_page() is window.pages["qr"]
    window.nav.pop()
    window._set_staged([])
    window._clear_finished()
    assert not window.transfers_group.get_visible()
    print("send: PIN, declined, tried again, cancelled, unreachable")


async def start_target(name: str, answer: bool = True) -> "NearShareService":
    """Another device on this computer, with a runtime folder of its own."""
    async def ask(_request) -> bool:
        return answer

    mine = os.environ["XDG_RUNTIME_DIR"]
    os.environ["XDG_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="ns-peer-")
    try:
        target = NearShareService(name, Path(tempfile.mkdtemp()),
                                  Events(on_transfer_request=ask))
        target.accept_while_hidden = True
        await target.start(visible=False)
        return target
    finally:
        os.environ["XDG_RUNTIME_DIR"] = mine


def test_qr_code(app, outside: Outside) -> None:
    window, service = app.window, app.service
    path = TMP / "for the phone.txt"
    path.write_text("hello")

    def announce(record: bytes, port: int, host: str = "127.0.0.1") -> None:
        peer = Peer("scan", "", "Pixel", 1, host, port, record)
        app.asyncio_thread.loop.call_soon_threadsafe(
            service._peers_changed, {f"scan-{host}": peer})

    page = window.pages["qr"]
    view = page.view

    def shown() -> str:
        wait_for(lambda: view.state == "waiting" and view.code.get_mapped())
        pump(0.05)
        return view.code.text

    def chooser(paths: list[Path] | None):
        """In place of the file dialog: what is chosen, or None for closing
        it without a choice."""
        def choose(_title, on_files) -> None:
            asked.append(1)
            if paths:
                on_files(paths)
        return mock.patch.object(window, "_choose_files", choose)

    asked: list[int] = []
    target = outside.do(start_target("Pixel"))

    # No files: the code is there at once, without any question.
    with chooser(None):
        window.activate_action("win.show-qr", None)
        code = shown()
        assert not asked and window.get_visible_dialog() is None
        assert view.early_button.get_mapped()
        announce(ScanningPhone(code).token, target.port)
        wait_for(lambda: view.state == "ready")
        assert view._title.get_label() == "Pixel is ready"
        assert not view.code.get_visible() and not window._active
        # The file dialog closed without a choice: still ready.
        view.main_button.emit("clicked")
        pump(0.1)
        assert asked and view.state == "ready"
    with chooser([path]):
        view.main_button.emit("clicked")
    wait_for(lambda: window._completed)
    row = window._completed[-1]
    assert row.subtitle_label.get_label().startswith("Sent"), \
        row.subtitle_label.get_label()
    wait_for(lambda: not window.away)
    assert not window._staged

    # Files chosen on the page before anybody scans, and dropped on it.
    window._show_qr()
    code = shown()
    with chooser([path]):
        view.early_button.emit("clicked")
    assert "for the phone.txt" in view._files.get_label()
    assert shown() == code, "the code stays"
    # A new one comes before this one runs out; both are good for a while.
    page.session._new_code()
    assert shown() != code
    done = len(window._completed)
    announce(ScanningPhone(code).token, target.port)
    wait_for(lambda: len(window._completed) > done)
    wait_for(lambda: not window.away and not service._watchers)

    # The phone gives up before files are chosen: a new code, and the files
    # chosen meanwhile are kept for it.
    window._show_qr()
    code = shown()
    announce(ScanningPhone(code).token, target.port)
    wait_for(lambda: view.state == "ready")
    app.asyncio_thread.loop.call_soon_threadsafe(service._peers_changed, {})
    wait_for(lambda: view.state == "waiting")
    assert shown() != code and "Pixel stopped waiting" in view._title.get_label()
    with chooser([path]):
        view.early_button.emit("clicked")
    done = len(window._completed)
    announce(ScanningPhone(shown()).token, target.port)
    wait_for(lambda: len(window._completed) > done)
    wait_for(lambda: not window.away and not service._watchers)

    # Two devices answer: said on the page, and a new code is one click.
    window._show_qr()
    first = shown()
    phone = ScanningPhone(first)
    announce(phone.token, target.port)
    wait_for(lambda: view.state == "ready")
    announce(phone.token, target.port, host="127.0.0.2")
    wait_for(lambda: view.state == "problem")
    assert not window._active and not view.code.get_visible()
    view.again_button.emit("clicked")
    assert shown() != first
    # Left: the key is gone, a late answer changes nothing.
    phone = ScanningPhone(shown())
    window.nav.pop()
    wait_for(lambda: not service._watchers)
    announce(phone.token, target.port)
    pump(0.3)
    assert not window._active and page.session is None
    # The window closed over it: the same.
    window._show_qr()
    shown()
    window.close()
    wait_for(lambda: not service._watchers)
    app.show([])
    assert not window.away
    window._clear_finished()
    for key in list(window.card.moments):
        window.card.drop(key)
    outside.do(target.stop())
    print("QR code: at once, files before or after, two answers refused, left")


def test_trusted_device(app, outside: Outside, desk: "Notifications") -> None:
    window, port = app.window, app.service.port
    laptop = Laptop("Asha's laptop")
    page = window.pages["trusted"]
    window.open_page("trusted")
    assert page._rows[0].get_title() == "Nobody yet"
    # Pairing: the card shows the PIN and does not agree by itself.
    task = asyncio.run_coroutine_threadsafe(
        laptop.connect(port, pair=True, peer="desk"), outside.loop)
    wait_for(lambda: window._questions)
    assert not card_button(window, "Trust").get_sensitive()
    pin = "".join(d.get_label() for d in window.card._pin._digits)
    assert pin == laptop.pins[0]
    click(window, "Trust")
    wait_for(task.done)
    wait_for(lambda: app.service.trust.devices())
    wait_for(lambda: page._rows[0].get_title().startswith("Asha"))
    click(window, "Done")

    # No question from now on; the result and a notification instead.
    window.set_visible(False)
    path = TMP / "trusted.txt"
    path.write_text("hello")
    assert outside.do(laptop.connect(port, [path])), laptop.errors
    wait_for(lambda: window._completed and window._completed[-1].paths)
    assert not window._questions
    assert window._completed[-1].paths[0].read_text() == "hello"
    wait_for(lambda: desk.shown)
    assert next(iter(desk.shown.values()))["title"].startswith("Saved in")
    assert app.service.trust.devices()[0].last_used
    app.show([])
    window._clear_finished()
    for key in list(window.card.moments):
        window.card.drop(key)

    # On its page it can be renamed and removed.
    page.refresh()
    expander = page._rows[0]
    entry = find(expander, lambda w: isinstance(w, Adw.EntryRow))
    entry.set_text("Asha")
    entry.emit("entry-activated")
    assert app.service.trust.devices()[0].label == "Asha"
    assert expander.get_title() == "Asha"
    window.nav.pop_to_tag("home")

    # Somebody else with that name: a warning before anything is sent.
    async def impostor() -> NearShareService:
        mine = os.environ["XDG_RUNTIME_DIR"]
        os.environ["XDG_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="ns-peer-")
        try:
            fake = NearShareService("Asha", TMP / "impostor", Events())
            fake.trust = TrustStore(TMP / "impostor.json")
            fake.accept_while_hidden = True
            await fake.start(visible=False)
        finally:
            os.environ["XDG_RUNTIME_DIR"] = mine
        return fake

    fake = outside.do(impostor())
    window._start_send(Peer("i", "", "Asha", 3, "127.0.0.1", fake.port), [path])
    (transfer,) = window._active.values()
    wait_for(lambda: window._questions)
    assert "could not prove" in window.card._detail.get_label()
    click(window, "Cancel")
    wait_for(lambda: transfer.finished)
    assert "nothing was sent" in transfer.subtitle_label.get_label()
    outside.do(fake.stop())
    window._clear_finished()
    for key in list(window.card.moments):
        window.card.drop(key)

    window.open_page("trusted")
    page.refresh()
    find(page._rows[0], lambda w: isinstance(w, Gtk.Button)
         and w.get_label() == "Stop Trusting").emit("clicked")
    assert not app.service.trust.devices()
    assert page._rows[0].get_title() == "Nobody yet"
    window.nav.pop_to_tag("home")
    # Phones: an explanation instead of a promise.
    window.update_peers({"p": Peer("p", "", "Pixel", 1, "127.0.0.1", 1)})
    window._trust_device("p")
    assert not window._pairing
    assert window.nav.get_visible_page() is page
    window.nav.pop_to_tag("home")
    window.update_peers({})
    pump(0.4)
    print("trusted device: paired, accepted unasked, renamed, copied, removed")


def test_many_devices_and_sizes(app) -> None:
    window = app.window
    for count in (1, 3, 40, 2, 0):
        window.update_peers({str(i): Peer(
            str(i), "", "Very long device name " * 4 if i % 2 else "x", 1,
            f"10.0.0.{i}", 1) for i in range(count)})
        window.stage_files([TMP / "one.txt"])
        for width in (360, 900):
            window.set_default_size(width, 500)
            pump(0.15)
        window._set_staged([])
        assert len(window.devices.buttons) == count
    assert identity("Pixel 9") == identity("Pixel 9")
    print("devices: any number, any width")


def test_nothing_piles_up(app) -> None:
    """NearShare runs for weeks: devices that come and go, and transfers
    removed from the list, must not leave their widgets behind."""
    window = app.window

    def alive() -> dict[str, int]:
        pump(0.1)
        gc.collect()
        names = [type(o).__name__ for o in gc.get_objects()]
        return {n: names.count(n) for n in ("DeviceButton", "_TransferRow",
                                            "PreferencesRow", "AlertDialog")}

    def round_(number: int) -> None:
        window.update_peers({str(number * 10 + i): Peer(
            str(i), "", f"Device {i}", 1, "10.0.0.1", 1) for i in range(4)})
        session = f"round-{number}"
        request = TransferRequest("Pixel", "1234", [FileOffer(1, "a", 1, "")])
        window.show_transfer_request(session, request, lambda _yes: None)
        window.answer(session, True)
        window.on_transfer_complete(session, "Pixel", [TMP / "one.txt"])
        window.card.drop(session)
        window._clear_finished()
        window.update_peers({})

    for i in range(3):
        round_(i)
    pump(1.0)
    before = alive()
    for i in range(3, 15):
        round_(i)
    pump(1.0)
    after = alive()
    assert all(after[n] <= before[n] + 2 for n in after), (before, after)
    print("weeks of use: nothing piles up")


def test_second_start(app) -> None:
    """Opening a file while NearShare runs hands it to the running one."""
    window = app.window
    window.set_visible(False)
    second = subprocess.Popen([sys.executable, "-m", "nearshare", "--",
                               str(TMP / "one.txt")])
    wait_for(lambda: second.poll() is not None, 30)
    assert second.returncode == 0
    wait_for(lambda: window._staged)
    assert window._staged == [TMP / "one.txt"] and window.get_visible()
    window._set_staged([])
    hidden = subprocess.Popen([sys.executable, "-m", "nearshare", "--background"])
    window.set_visible(False)
    wait_for(lambda: hidden.poll() is not None, 30)
    assert hidden.returncode == 0 and not window.get_visible()
    # The snap has no name on the bus; the control socket does the same.
    snap = {**os.environ, "SNAP": "/snap/nearshare/x1"}
    for extra, shown in (["--background"], False), ([str(TMP / "one.txt")], True):
        other = subprocess.Popen([sys.executable, "-m", "nearshare", *extra],
                                 env=snap)
        wait_for(lambda: other.poll() is not None, 30)
        pump(0.2)
        assert other.returncode == 0 and window.get_visible() is shown
    assert window._staged == [TMP / "one.txt"]
    window._set_staged([])
    window.set_visible(False)
    print("second start: passes its files on, and --background stays quiet")


def test_hidden_window_and_quit(app, outside: Outside,
                                desk: "Notifications") -> None:
    window = app.window
    assert not window.get_visible()
    sender = outside.do(phone(app.service.port, "Pixel", "127.0.0.8"))
    outside.do(sender.send_sharing_frame(introduction(files=[("d", 5, 10)])))
    wait_for(lambda: desk.shown and window._questions)
    assert not window.get_visible()
    socket_path = Path(os.environ["XDG_RUNTIME_DIR"]) / "nearshare.sock"
    assert socket_path.exists()
    started = time.monotonic()
    app.do_shutdown()
    took = time.monotonic() - started
    assert took < 4 and not socket_path.exists(), took
    pump(1)
    assert not desk.shown, (desk.shown, app.notifier._ids)
    print("hidden window: stays hidden for a request; quitting is quick")


def test_send_window() -> None:
    app = picker.PickerApplication([TMP / "one.txt", TMP])
    app._detect_mode = lambda: None
    app.start_send = lambda peer, files: None
    app.register(None)
    app.activate()
    window = app.window
    assert window.files == [TMP / "one.txt"]
    window.update_peers({"p": Peer("p", "", "Pixel", 1, "127.0.0.1", 1)})
    window._on_device_clicked("p")
    window.show_pin("0042")
    window.on_progress(5, 10)
    assert not window.pin_display.get_visible()
    window.show_result(False, "the connection was lost")
    assert window.back_button.get_visible()
    window._back_to_peers()
    window._on_device_clicked("p")
    window.show_result(True, None)
    assert not window.back_button.get_visible()

    # The code is a page of this window too. Back and Escape leave it.
    window._back_to_peers()
    window._show_qr()
    assert window.stack.get_visible_child_name() == "code"
    assert window.code_view.state == "waiting" and window._back.get_visible()
    assert "one.txt" in window.code_view._files.get_label()
    assert not window.code_view.early_button.get_visible()
    session = window._session
    window._back.emit("clicked")
    assert session.closed and window.stack.get_visible_child_name() == "peers"
    window._show_qr()
    session = window._session
    peer = Peer("p", "", "Pixel", 1, "127.0.0.1", 1)
    given: list = []
    session._scanned(next(iter(session._runs)), peer, given.append)
    assert given == [[TMP / "one.txt"]] and window._sending()
    pump(0.2)
    window.close()

    nothing = picker.PickerWindow(app, [TMP])
    assert nothing.stack.get_visible_child_name() == "nothing"
    nothing.destroy()
    print("send window: pick, PIN, progress, failure, another try")


def test_open_only_what_is_harmless() -> None:
    for name in ("a.pdf", "b.jpg", "c.mp4", "d.odt", "e.txt", "f.zip"):
        assert app_mod.can_open(Path(name)), name
    for name in ("a.desktop", "b.sh", "c.AppImage", "d.deb", "e.jar", "f.py",
                 "g.html", "h.exe", "i.rpm", "j.svg"):
        assert not app_mod.can_open(Path(name)), name
    print("Open is offered for documents and media, not for programs")


def main() -> int:
    if SKIP is not None:
        print(f"WINDOW TESTS SKIPPED: {SKIP}")
        return 0
    for name in ("XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        os.environ[name] = tempfile.mkdtemp(prefix="ns-win-")
    # Anything that goes wrong inside a callback is only printed by
    # PyGObject; here it has to fail the test.
    problems: list = []
    sys.excepthook = lambda *error: (problems.append(error),
                                     sys.__excepthook__(*error))
    test_open_only_what_is_harmless()
    desk = Notifications()
    app = app_mod.NearShareApplication()
    app.register(None)
    app.service.download_dir = TMP / "mine"
    app.service.accept_while_hidden = True
    # Started hidden: no window until something needs one.
    app._start_hidden = app._in_background = True
    app.activate()
    assert app.window is None
    wait_for(lambda: app.service.browser.active and app.service.port)
    outside = Outside()
    test_receive(app, outside, desk)
    test_queue(app, outside, desk)
    test_quiet(app, outside, desk)
    test_receive_stopped_by_sender(app, outside)
    test_text(app, outside)
    test_pages(app, outside)
    test_send(app, outside)
    test_qr_code(app, outside)
    test_trusted_device(app, outside, desk)
    test_many_devices_and_sizes(app)
    test_nothing_piles_up(app)
    test_send_window()
    test_second_start(app)
    assert isinstance(app.window, Gtk.Window)
    test_hidden_window_and_quit(app, outside, desk)
    assert not problems, problems
    print("\nWINDOW TESTS PASSED")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
