#!/usr/bin/env python3
"""Render the real windows, with made-up devices, to PNG files.

    tools/screenshot.py OUTPUT_DIR [--width N] [--name PREFIX]
    tools/screenshot.py OUTPUT_DIR --frames    (one transfer, frame by frame;
                                               tools/make-gif.sh uses it)

Runs the application's own classes without starting the service, so nothing
is advertised and no network is touched. Use a virtual display and a
session bus of its own, for example:

    GDK_BACKEND=x11 GSK_RENDERER=cairo xvfb-run -a dbus-run-session -- \\
        .venv/bin/python tools/screenshot.py /tmp/shots
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for variable in ("XDG_CONFIG_HOME", "XDG_RUNTIME_DIR"):
    os.environ[variable] = tempfile.mkdtemp(prefix="ns-shot-")

import nearshare.__main__  # noqa: E402,F401  (makes gi importable)
from gi.repository import Adw, GLib, Graphene, Gsk, Gtk  # noqa: E402

from nearshare.core import service as service_mod  # noqa: E402
from nearshare.core.connection import (FileOffer, PairRequest,  # noqa: E402
                                       TransferRequest)
from nearshare.core.mdns import Peer  # noqa: E402
from nearshare.ui import app as app_mod, picker  # noqa: E402

ME = "asha@thinkpad"
PEERS = [("Pixel 9 Pro", 1, "192.168.0.131"), ("Ravi's Galaxy", 1, "192.168.0.107"),
         ("Living room tablet", 2, "192.168.0.140"), ("meera@framework", 3, "192.168.0.22")]


async def _nothing(self, *_args, **_kw) -> None:
    self.port = 40000


service_mod.NearShareService.start = _nothing
service_mod.NearShareService.stop = _nothing
service_mod.default_device_name = app_mod.default_device_name = lambda: ME
STATUS = {"snap": False, "snap_interfaces": {}, "launcher_on_path": True,
          "desktop_entries": True, "nautilus": True, "shortcut": True,
          "shortcut_accel": "<Control><Alt>n", "shortcut_fixable": True,
          "home_fixable": True, "nautilus_fixable": True, "menu_command": None,
          "anything_fixable": False, "complete": True}
app_mod.cli.integration_status = lambda: STATUS


def peers(count: int = 4) -> dict[str, Peer]:
    found = [*PEERS, *[(f"Phone ({n}{n}{n}{n})", 1, f"192.168.0.{50 + i}")
                       for i, n in enumerate("ABCDEF")]][:count]
    return {str(i): Peer(str(i), "AAAA", name, kind, host, 1)
            for i, (name, kind, host) in enumerate(found)}


def spin(milliseconds: int) -> None:
    context, done = GLib.MainContext.default(), []
    GLib.timeout_add(milliseconds, lambda: done.append(1) or False)
    while not done:
        context.iteration(True)


class Camera:
    def __init__(self, out: Path, prefix: str) -> None:
        self.out, self.prefix = out, prefix

    def shoot(self, window: Gtk.Window, name: str, wait: int = 1100) -> None:
        spin(wait)
        width, height = window.get_width(), window.get_height()
        node = None
        while node is None:  # in the middle of an animation there is none
            snapshot = Gtk.Snapshot.new()
            Gtk.WidgetPaintable.new(window).snapshot(snapshot, width, height)
            node = snapshot.to_node()
            if node is None:
                spin(10)
        renderer = Gsk.CairoRenderer.new()
        renderer.realize(None)
        path = self.out / f"{self.prefix}{name}.png"
        renderer.render_texture(
            node,
            Graphene.Rect().init(0, 0, width, height)).save_to_png(str(path))
        renderer.unrealize()
        print(f"{path} ({width}x{height})")


def main_window(app, camera: Camera, files: list[Path], width: int) -> None:
    app.window = None
    app.activate()
    window = app.window
    window.set_default_size(width, 740)
    window.update_visibility(True)
    window._set_searching(False)
    camera.shoot(window, "1-nobody-nearby")
    window.update_peers(peers())
    camera.shoot(window, "2-devices")
    window.stage_files(files)
    camera.shoot(window, "3-files-ready")
    window._set_staged([])

    pixel, ravi = list(window.devices.peers.values())[:2]
    window._start_send(pixel, files[:1])
    sending = list(window._active)[0]
    window.on_pin(sending, pixel.device_name, "4821")
    camera.shoot(window, "4-compare-pin")
    window._active[sending].started_at -= 7
    window.on_progress(sending, 28_900_000, 47_300_000)
    request = TransferRequest(ravi.device_name, "7305", [
        FileOffer(1, "IMG_2041.jpg", 4_200_000, "image/jpeg"),
        FileOffer(2, "IMG_2042.jpg", 3_900_000, "image/jpeg"),
        FileOffer(3, "Goa itinerary, final version with trains.pdf", 220_000,
                  "application/pdf")])
    window.show_transfer_request("r", request, lambda _accepted: None)
    camera.shoot(window, "5-incoming")
    window.answer("r", True)
    window.on_progress("r", 5_300_000, 8_320_000)
    camera.shoot(window, "6-transfers")
    window.on_transfer_complete("r", ravi.device_name, [files[0]])
    window.on_transfer_error(sending, pixel.device_name, "the connection was lost")
    camera.shoot(window, "7-done-and-failed")
    window._offer_due = False
    for key in list(window.card.moments):
        window.card.drop(key)
    window._clear_finished()
    window.update_visibility(False)
    window.update_peers(peers(9))
    camera.shoot(window, "8-hidden-many-devices")
    window.update_visibility(True)
    window.update_peers(peers())
    window.show_pair_request("p", PairRequest("meera@framework", "4821",
                                              ours=True), lambda _agreed: None)
    camera.shoot(window, "11-trust-a-computer")
    window.answer("p", False)
    if not app.service.trust.devices():
        app.service.trust.add(b"\1" * 32, "meera@framework")
    for number, tag in enumerate(("settings", "trusted", "setup", "direct"), 12):
        window.nav.pop_to_tag("home")
        window.open_page(tag)
        camera.shoot(window, f"{number}-{tag}")
    window.nav.pop_to_tag("home")
    window._show_qr()
    camera.shoot(window, "16-qr-code")
    code = window.pages["qr"]
    code.session._scanned(next(iter(code.session._runs)), pixel, lambda _f: None)
    camera.shoot(window, "17-qr-code-scanned")
    code.session.failed(code.session._chosen, "more than one device answered "
                        "to this code; nothing was sent. Show a new one and "
                        "let only one device scan it")
    camera.shoot(window, "18-qr-code-refused")
    window.destroy()


def transfer_frames(app, camera: Camera, files: list[Path]) -> None:
    """Files ready, PIN, progress, done; five frames are one second."""
    app.window = None
    app.activate()
    window = app.window
    window._set_searching(False)
    window.update_peers(peers())
    spin(1500)
    number = 0

    def hold(frames: int) -> None:
        nonlocal number
        for _ in range(frames):
            camera.shoot(window, f"{number:03d}", 200)
            number += 1

    hold(4)
    window.stage_files(files[:1])
    hold(7)
    pixel = window.devices.peers["0"]
    window._set_staged([])
    window._start_send(pixel, files[:1])
    session = next(iter(window._active))
    window.on_pin(session, pixel.device_name, "4821")
    hold(10)
    total, speed = 47_300_000, 6_800_000
    window.on_progress(session, 1, total)
    row = window._active[session]
    for step in range(1, 36):
        row.started_at = time.monotonic() - step * 0.2
        window.on_progress(session, min(total, int(speed * step * 0.2)), total)
        hold(1)
    window.on_transfer_complete(session, pixel.device_name, files[:1])
    hold(10)


def picker_window(app, camera: Camera, files: list[Path]) -> None:
    window = picker.PickerWindow(app, files)
    window.present()
    window.update_peers(peers())
    camera.shoot(window, "9-send-window")
    window._on_device_clicked("0")
    window.show_pin("4821")
    camera.shoot(window, "10-send-window-pin")
    window.destroy()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", type=Path)
    parser.add_argument("--width", type=int, default=500)
    parser.add_argument("--name", default="")
    parser.add_argument("--frames", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    files = []
    for name, size in (("holiday.mp4", 47_300_000), ("menu.pdf", 310_000),
                       ("photo.jpg", 2_800_000)):
        files.append(Path(tempfile.mkdtemp(prefix="ns-shot-")) / name)
        with open(files[-1], "wb") as fh:
            fh.truncate(size)

    app = app_mod.NearShareApplication()
    app.register(None)

    async def wait_for_ever(*_args) -> None:
        await asyncio.Event().wait()

    async def wait_by_code(*_args) -> None:
        await asyncio.Event().wait()

    app.service.send_files = wait_for_ever
    app.service.send_by_code = wait_by_code
    send_app = picker.PickerApplication(files)
    send_app.start_send = lambda _peer, _files: None
    send_app.register(None)
    schemes = {"light": Adw.ColorScheme.FORCE_LIGHT,
               "dark": Adw.ColorScheme.FORCE_DARK}
    if args.frames:
        Adw.StyleManager.get_default().set_color_scheme(schemes["light"])
        transfer_frames(app, Camera(args.out, "frame-"), files)
        sys.stdout.flush()
        os._exit(0)
    for mode, scheme in schemes.items():
        Adw.StyleManager.get_default().set_color_scheme(scheme)
        camera = Camera(args.out, f"{args.name}{mode}-")
        main_window(app, camera, files, args.width)
        picker_window(send_app, camera, files)
    sys.stdout.flush()
    os._exit(0)  # nothing was started that would need stopping


if __name__ == "__main__":
    main()
