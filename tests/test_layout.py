"""The window at the sizes people tile it to: nothing overlaps, nothing is
cut off, and no minimum size stops the tiling.

Needs a display, like tests.test_window, and passes without one:

    GDK_BACKEND=x11 GSK_RENDERER=cairo \\
        xvfb-run -a -s '-screen 0 2100x1200x24' dbus-run-session -- \\
        .venv/bin/python -m tests.test_layout [FOLDER_FOR_PICTURES]
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from tests.test_window import SKIP

if SKIP is None:
    from gi.repository import Adw, Graphene, Gsk, Gtk

    from nearshare.core.mdns import Peer
    from nearshare.core.service import NearShareService
    from nearshare.ui import app as app_mod, picker
    from nearshare.ui.nearby import NearbyField
    from tests.test_window import pump, wait_for

SIZES = ((360, 400), (480, 360), (640, 500), (760, 480), (768, 1030),
         (960, 540), (1920, 1080))
NAMES = ("Pixel 9 Pro", "Living room tablet", "meera@framework",
         "Ravi's Galaxy S26 Ultra with a very long name indeed",
         "Donaudampfschifffahrtsgesellschaftskapitän", "விடுமுறை கணினி")


def peers(count: int) -> dict:
    return {str(i): Peer(str(i), "", NAMES[i % len(NAMES)] + " " * (i // 6), 1,
                         f"192.168.0.{i}", 1) for i in range(count)}


def bounds(widget, inside) -> tuple[float, float, float, float]:
    ok, rect = widget.compute_bounds(inside)
    assert ok
    return (rect.get_x(), rect.get_y(), rect.get_x() + rect.get_width(),
            rect.get_y() + rect.get_height())


def descendants(widget):
    child = widget.get_first_child()
    while child is not None:
        if child.get_mapped():
            yield child
            yield from descendants(child)
        child = child.get_next_sibling()


def check(window, field: "NearbyField", what: str) -> None:
    width = window.get_width()
    boxes = [(b.get_tooltip_text() or "device", bounds(b, field))
             for b in field._devices]
    boxes.append(("tray", bounds(field.tray, field)))
    if field._placeholder is not None and field._placeholder.get_mapped():
        boxes.append(("placeholder", bounds(field._placeholder, field)))
    for i, (name, (x0, y0, x1, y1)) in enumerate(boxes):
        assert x0 >= -1 and x1 <= field.get_width() + 1 and y0 >= -1 \
            and y1 <= field.get_height() + 1, (
                what, name, "leaves the picture", (x0, y0, x1, y1),
                (field.get_width(), field.get_height()))
        for other, (a0, b0, a1, b1) in boxes[i + 1:]:
            # Room between them, not only no overlap.
            assert x1 + 4 <= a0 or a1 + 4 <= x0 or y1 + 4 <= b0 or b1 + 4 <= y0, \
                (what, name, "touches", other, (x0, y0, x1, y1), (a0, b0, a1, b1))
    for button in field._devices:
        inside = button.get_child()
        need = inside.measure(Gtk.Orientation.VERTICAL, inside.get_width())[0]
        assert inside.get_height() >= need, (what, "a name is cut off")
    for widget in descendants(window):
        if isinstance(widget, (Gtk.Button, Gtk.Switch, Gtk.Label)):
            x0, _y0, x1, _y1 = bounds(widget, window)
            assert x0 >= -1 and x1 <= width + 1, (
                what, type(widget).__name__, "is cut off at the side", x0, x1,
                width, widget.get_tooltip_text())


def picture(window, path: Path) -> None:
    pump(1.0)  # after any animation
    width, height = window.get_width(), window.get_height()
    snapshot = Gtk.Snapshot.new()
    Gtk.WidgetPaintable.new(window).snapshot(snapshot, width, height)
    renderer = Gsk.CairoRenderer.new()
    renderer.realize(None)
    renderer.render_texture(snapshot.to_node(), Graphene.Rect().init(
        0, 0, width, height)).save_to_png(str(path))
    renderer.unrealize()


def resize(window, width: int, height: int) -> None:
    """No window manager here: what the window agrees to is what it gets.
    Its shadow or frame may take a few pixels."""
    window.set_default_size(width, height)
    pump(0.12)
    got = window.get_width(), window.get_height()
    assert width - 60 <= got[0] <= width and height - 60 <= got[1] <= height, \
        f"asked for {width}x{height}, the window insists on {got}"


def set_text_scale(factor: float) -> None:
    Gtk.Settings.get_default().set_property(
        "gtk-xft-dpi", int(96 * 1024 * factor))
    pump(0.1)


def test_main_window(app, pictures: Path | None) -> None:
    window, checked = app.window, 0
    files = [Path("/usr/bin/env"), Path("/bin/sh"), Path("/bin/ls")]
    looks = set()
    for scale in (1.0, 1.5):
        set_text_scale(scale)
        for size in SIZES:
            resize(window, *size)
            if window._wide:
                assert window.field.get_width() > window.get_width() * 0.4, \
                    f"{size}: the devices get too little of the window"
            for count in (0, 1, 4, 12):
                window.update_peers(peers(count))
                what = f"{size[0]}x{size[1]}, text {scale:.0%}, {count} devices"
                pump(0.06)
                check(window, window.field, what)
                window.stage_files(files)
                pump(0.06)
                check(window, window.field, f"{what}, files ready")
                window._set_staged([])
                checked += 2
                if not count:
                    continue
                peer = window.devices.peers["0"]
                window._start_send(peer, files)
                session = next(iter(window._active))
                window.on_pin(session, peer.device_name, "4821")
                pump(0.06)
                check(window, window.field, f"{what}, PIN shown")
                window.on_progress(session, 5, 10)
                pump(0.06)
                check(window, window.field, f"{what}, sending")
                window.on_transfer_error(session, peer.device_name,
                                         "the connection was lost")
                pump(0.06)
                check(window, window.field, f"{what}, failed")
                window._clear_finished()
                looks.add((window._wide, window.field.compact))
                checked += 3
    assert looks == {(False, False), (False, True), (True, False),
                     (True, True)}, looks
    print(f"main window: {checked} combinations of size, text, devices and "
          "state")
    set_text_scale(1.0)
    if pictures is None:
        return
    for label, size, count, ready in (
            ("half", (768, 1030), 4, True), ("quarter", (760, 480), 4, True),
            ("quarter-many", (760, 480), 12, False),
            ("smallest", (360, 400), 4, True),
            ("full-screen", (1920, 1080), 4, True),
            ("full-screen-many", (1920, 1080), 12, False)):
        resize(window, *size)
        window.update_peers(peers(count))
        if ready:
            window.stage_files(files)
        picture(window, pictures / f"tile-{label}.png")
        window._set_staged([])
    set_text_scale(1.5)
    resize(window, 768, 1030)
    window.update_peers(peers(6))
    picture(window, pictures / "tile-half-large-text.png")
    set_text_scale(1.0)


def test_send_window() -> None:
    app = picker.PickerApplication([Path("/usr/bin/env")])
    app._detect_mode = lambda: None
    app.start_send = lambda _peer, _files: None
    app.register(None)
    app.activate()
    window = app.window
    for scale in (1.0, 1.5):
        set_text_scale(scale)
        for size in SIZES:
            resize(window, *size)
            for count in (0, 1, 4, 12):
                window.update_peers(peers(count))
                pump(0.06)
                check(window, window.field, f"send window {size} {scale} {count}")
    set_text_scale(1.0)
    window.destroy()
    print("send window: the same sizes")


def main() -> int:
    if SKIP is not None:
        print(f"LAYOUT TESTS SKIPPED: {SKIP}")
        return 0
    for name in ("XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        os.environ[name] = tempfile.mkdtemp(prefix="ns-lay-")

    # Only the window matters here: nothing goes on the network.
    async def nothing(self, *_args, **_kw) -> None:
        self.port = 1

    NearShareService.start = nothing
    NearShareService.send_files = nothing
    app = app_mod.NearShareApplication()
    app.register(None)
    app.activate()
    Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
    wait_for(lambda: app.window.get_mapped())
    pump(0.3)
    pictures = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if pictures is not None:
        pictures.mkdir(parents=True, exist_ok=True)
    test_main_window(app, pictures)
    app.window.set_visible(False)
    test_send_window()
    print("\nLAYOUT TESTS PASSED")
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
