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
    from gi.repository import Gio, GLib, Gtk

    from nearshare.core.connection import Events, FileOffer, TransferRequest
    from nearshare.core.mdns import Peer
    from nearshare.core.service import NearShareService
    from nearshare.proto import wire_format_pb2 as wf
    from nearshare.ui import app as app_mod, picker
    from nearshare.ui.nearby import identity
    from nearshare.ui.qrdialog import QrDialog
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


def press(dialog, label: str) -> None:
    def find(widget):
        child = widget.get_first_child()
        while child is not None:
            if isinstance(child, Gtk.Button) and child.get_label() == label:
                return child
            if (found := find(child)) is not None:
                return found
            child = child.get_next_sibling()
        return None

    pump(0.3)
    find(dialog).emit("clicked")


def test_receive(app, outside: Outside) -> None:
    port = app.service.port
    name = "Tom & Ana's <b>phone</b>"
    sender = outside.do(phone(port, name, "127.0.0.2"))
    pump(0.1)
    assert app.window is None, "a connection alone must not show anything"
    outside.do(sender.send_sharing_frame(introduction(files=[("a.txt", 5, 10)])))
    wait_for(lambda: app.window is not None)
    window = app.window
    wait_for(lambda: window._requests)
    (session, (request, _set, dialog)), = window._requests.items()
    assert request.device_name == name and request.pin == sender.pin
    assert dialog.get_default_response() == "decline"
    assert not dialog.get_response_enabled("accept"), \
        "Accept must not work the moment the dialog appears"
    wait_for(lambda: dialog.get_response_enabled("accept"))

    # Another program on the session bus guessing at the notification's
    # action gets nowhere.
    for guess in ("accept:1", f"accept:{session}", "accept:"):
        app.activate_action("respond-transfer", GLib.Variant("s", guess))
    pump(0.1)
    assert window._requests
    token = next(iter(window._answer_tokens))
    app.activate_action("respond-transfer", GLib.Variant("s", f"accept:{token}"))
    assert outside.do(answer(sender)) == wf.ConnectionResponseFrame.ACCEPT
    row = window._active[session]
    assert name in row.title_label.get_label()

    outside.do(sender.send_file_chunk(5, 10, 0, b"01234", "a.txt", False))
    wait_for(lambda: row.done == 5)
    assert row.fraction == 0.5
    outside.do(sender.send_file_chunk(5, 10, 5, b"56789", "a.txt", True))
    wait_for(lambda: row.finished)
    assert (app.service.download_dir / "a.txt").read_bytes() == b"0123456789"
    assert row.open_button.get_visible() and row.folder_button.get_visible()
    window.toast(f"{name} & more")  # must not be taken for markup
    pump(0.2)
    print("receive: asked, accepted from the notification, saved")


def test_receive_stopped_by_sender(app, outside: Outside) -> None:
    window = app.window
    # Gave up before the answer.
    sender = outside.do(phone(app.service.port, "Pixel", "127.0.0.3"))
    outside.do(sender.send_sharing_frame(introduction(files=[("b", 5, 10)])))
    wait_for(lambda: window._requests)
    outside.loop.call_soon_threadsafe(sender.writer.close)
    wait_for(lambda: not window._requests)
    assert not window._active

    # Cancelled half-way, while another device of the same name goes on.
    senders, sessions = [], []
    for source in ("127.0.0.4", "127.0.0.5"):
        sender = outside.do(phone(app.service.port, "Pixel", source))
        outside.do(sender.send_sharing_frame(introduction(files=[("c", 5, 10)])))
        wait_for(lambda: window._requests)
        sessions.append(next(iter(window._requests)))
        window.answer_request(next(iter(window._answer_tokens)), True)
        assert outside.do(answer(sender)) == wf.ConnectionResponseFrame.ACCEPT
        senders.append(sender)
    first, second = (window._active[s] for s in sessions)
    outside.do(senders[0].send_file_chunk(5, 10, 0, b"01234", "c", False))
    cancel = wf.Frame(version=wf.Frame.V1)
    cancel.v1.type = wf.V1Frame.CANCEL
    outside.do(senders[0].send_sharing_frame(cancel))
    wait_for(lambda: first.finished)
    assert "cancelled" in first.subtitle_label.get_label()
    assert not second.finished
    outside.do(senders[1].send_file_chunk(5, 10, 0, b"0123456789", "c", True))
    wait_for(lambda: second.finished)
    assert second.paths and not window._active
    print("receive: a cancelled one ends its own row and no other")


def test_text(app, outside: Outside) -> None:
    window = app.window
    sender = outside.do(phone(app.service.port, "Pixel", "127.0.0.6"))
    outside.do(sender.send_sharing_frame(introduction(texts=[("hi", 9)])))
    wait_for(lambda: window._requests)
    window.answer_request(next(iter(window._answer_tokens)), True)
    outside.do(answer(sender))
    wait_for(lambda: window.get_visible_dialog() is None)
    outside.do(sender.send_bytes_payload(9, b"https://example.org/\0x"))
    wait_for(lambda: window.get_visible_dialog() is not None)
    dialog = window.get_visible_dialog()
    assert dialog.has_response("copy") and dialog.has_response("open")
    pump(0.3)  # libadwaita 1.5 cannot close what is just opening
    dialog.force_close()
    wait_for(lambda: window.get_visible_dialog() is None)
    print("text: shown, NUL and all, with Copy and Open Link")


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
    assert not window._active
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

    def shown() -> str:
        wait_for(lambda: isinstance(window.get_visible_dialog(), QrDialog))
        pump(0.3)
        return window.get_visible_dialog()._code.text

    target = outside.do(start_target("Pixel"))
    window.stage_files([path])
    window._show_qr()
    announce(ScanningPhone(shown()).token, target.port)
    wait_for(lambda: window._completed)
    row = window._completed[-1]
    wait_for(lambda: window.get_visible_dialog() is None)
    assert not window._staged
    assert row.subtitle_label.get_label().startswith("Sent"), \
        row.subtitle_label.get_label()

    # Two devices answer: said in the dialog, and a new code is one click.
    window.stage_files([path])
    window._show_qr()
    first = shown()
    phone = ScanningPhone(first)
    announce(phone.token, target.port)
    announce(phone.token, target.port, host="127.0.0.2")
    dialog = window.get_visible_dialog()
    wait_for(lambda: dialog._again.get_visible())
    assert not dialog._code.get_visible()
    press(dialog, "Show a New Code")
    assert shown() != first
    # Closed: the key is gone, a late answer changes nothing.
    phone = ScanningPhone(shown())
    dialog.force_close()
    wait_for(lambda: not service._watchers)
    announce(phone.token, target.port)
    pump(0.3)
    assert not window._active and window._staged
    window._set_staged([])
    window._clear_finished()
    outside.do(target.stop())
    print("QR code: scanned and sent, two answers refused, closed")


def test_trusted_device(app, outside: Outside) -> None:
    window, port = app.window, app.service.port
    laptop = Laptop("Asha's laptop")
    sent = []
    app.send_notification = lambda _id, n: sent.append(n)
    try:
        # Pairing: the dialog shows the PIN and does not agree by itself.
        task = asyncio.run_coroutine_threadsafe(
            laptop.connect(port, pair=True, peer="desk"), outside.loop)
        wait_for(lambda: window._questions)
        (_set, dialog), = window._questions.values()
        assert dialog.get_default_response() == "no"
        assert not dialog.get_response_enabled("yes")
        wait_for(lambda: dialog.get_response_enabled("yes"))
        pin = "".join(d.get_label() for d in dialog.get_extra_child()._digits)
        assert pin == laptop.pins[0]
        press(dialog, "Same PIN, Trust It")
        wait_for(task.done)
        wait_for(lambda: app.service.trust.devices())

        # No question from now on; a row and a notification instead.
        path = TMP / "trusted.txt"
        path.write_text("hello")
        assert outside.do(laptop.connect(port, [path])), laptop.errors
        wait_for(lambda: window._completed)
        assert not window._requests and not window._questions
        assert window._completed[-1].paths[0].read_text() == "hello"
        wait_for(lambda: sent)
        window._clear_finished()

        # In Preferences it can be renamed and removed.
        dialog = app_mod.PreferencesDialog(app)
        dialog.present(window)
        pump(0.3)
        row = dialog._trusted_rows[0]
        assert row.get_text() == "Asha's laptop"
        row.set_text("Asha")
        row.emit("apply")
        assert app.service.trust.devices()[0].label == "Asha"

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
        window._start_send(Peer("i", "", "Asha", 3, "127.0.0.1", fake.port),
                           [path])
        (transfer,) = window._active.values()
        wait_for(lambda: window._questions)
        (_set, question), = window._questions.values()
        press(question, "Cancel")
        wait_for(lambda: transfer.finished)
        assert "nothing was sent" in transfer.subtitle_label.get_label()
        outside.do(fake.stop())
        window._clear_finished()

        remove = dialog._trusted_rows[0]
        app.service.trust.remove(app.service.trust.devices()[0].key)
        dialog._show_trusted()
        assert remove not in dialog._trusted_rows
        assert len(dialog._trusted_rows) == 1  # "Why not phones?"
        dialog.force_close()
    finally:
        del app.send_notification
    # Phones: an explanation instead of a promise.
    window.update_peers({"p": Peer("p", "", "Pixel", 1, "127.0.0.1", 1)})
    window._trust_device("p")
    wait_for(lambda: window.get_visible_dialog() is not None)
    assert not window._pairing
    pump(0.3)
    window.get_visible_dialog().force_close()
    pump(0.4)
    window.update_peers({})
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
        window.answer_request(next(iter(window._answer_tokens)), True)
        window.on_transfer_complete(session, "Pixel", [TMP / "one.txt"])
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
    print("second start: passes its files on, and --background stays quiet")


def test_hidden_window_and_quit(app, outside: Outside) -> None:
    window = app.window
    assert not window.get_visible()
    sender = outside.do(phone(app.service.port, "Pixel", "127.0.0.8"))
    outside.do(sender.send_sharing_frame(introduction(files=[("d", 5, 10)])))
    wait_for(lambda: window._requests)
    assert window.get_visible(), "the PIN has to be on screen"
    socket_path = Path(os.environ["XDG_RUNTIME_DIR"]) / "nearshare.sock"
    assert socket_path.exists()
    started = time.monotonic()
    app.do_shutdown()
    took = time.monotonic() - started
    assert took < 4 and not socket_path.exists(), took
    print("hidden window: comes up for a request; quitting then is quick")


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
    app = app_mod.NearShareApplication()
    app.register(None)
    app.service.download_dir = TMP / "mine"
    app.service.accept_while_hidden = True
    # Started hidden: no window until something needs one.
    app._start_hidden = True
    app.activate()
    assert app.window is None
    wait_for(lambda: app.service.browser.active and app.service.port)
    outside = Outside()
    test_receive(app, outside)
    test_receive_stopped_by_sender(app, outside)
    test_text(app, outside)
    test_send(app, outside)
    test_qr_code(app, outside)
    test_trusted_device(app, outside)
    test_many_devices_and_sizes(app)
    test_nothing_piles_up(app)
    test_send_window()
    test_second_start(app)
    assert isinstance(app.window, Gtk.Window)
    test_hidden_window_and_quit(app, outside)
    assert not problems, problems
    print("\nWINDOW TESTS PASSED")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
