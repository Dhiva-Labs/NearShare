"""The picture both windows are built around: this computer in front, with
the files to hand over, and the devices nearby sitting around it.

  * NearbyField lays the devices out in curved rows, over rings that start
    at this computer. The rings are lit while it is visible to others and
    dashed while it is hidden.
  * DeviceButton is one device: click it to send, or drop files on it. Its
    badge has a shape and a colour derived from the device's name, so the
    same phone looks the same every day. That is a memory aid and not an
    identity: names are free to choose, and the PIN is what counts.
  * Tray is what lies in front of this computer: a place to drop files,
    the files chosen, or the PIN to compare.

Everything is drawn with GTK's own scene graph (no pycairo), nothing moves
unless something happened, and the animations follow the system setting
for reduced motion.
"""

from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Pango", "1.0")
from gi.repository import (Adw, Gdk, Gio, GLib, GObject, Graphene,  # noqa: E402
                           Gsk, Gtk, Pango)

from ..core.mdns import Peer  # noqa: E402
from .fmt import (count_files, describe_files, device_icon,  # noqa: E402
                  device_type_name, human_size, total_size)
from .style import BADGE_COLORS_LIGHT  # noqa: E402

BADGE_SIZE = 64
_LOBES = (0, 4, 5, 6, 8, 12)


def identity(name: str) -> tuple[int, int]:
    """(colour index, number of lobes) for a device name."""
    digest = hashlib.sha256(name.encode("utf-8", "replace")).digest()
    return (digest[0] % len(BADGE_COLORS_LIGHT), _LOBES[digest[1] % len(_LOBES)])


def label_widget(widget: Gtk.Widget, label: str,
                 description: str | None = None) -> None:
    """What a screen reader says for a widget."""
    widget.update_property([Gtk.AccessibleProperty.LABEL], [label])
    if description is not None:
        widget.update_property([Gtk.AccessibleProperty.DESCRIPTION],
                               [description])


def paths_from_drop(value: Any) -> list[Path]:
    """Local paths out of a Gdk.FileList (or a single Gio.File)."""
    files = value.get_files() if hasattr(value, "get_files") else [value]
    return [Path(f.get_path()) for f in files if f.get_path()]


def file_list(paths: list[Path]) -> Gdk.ContentProvider:
    files = Gdk.FileList.new_from_list(
        [Gio.File.new_for_path(str(p)) for p in paths])
    return Gdk.ContentProvider.new_for_value(GObject.Value(Gdk.FileList, files))


def file_icon(name: str) -> Gio.Icon:
    content_type, _uncertain = Gio.content_type_guess(name, None)
    return Gio.content_type_get_symbolic_icon(content_type)


def add_file_drop(widget: Gtk.Widget, on_files: Callable[[list[Path]], None],
                  highlight: Gtk.Widget | None = None) -> None:
    highlight = highlight or widget
    target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)

    def enter(_target, _x, _y) -> Gdk.DragAction:
        highlight.add_css_class("drop-highlight")
        return Gdk.DragAction.COPY

    def drop(_target, value, _x, _y) -> bool:
        highlight.remove_css_class("drop-highlight")
        on_files(paths_from_drop(value))
        return True

    target.connect("enter", enter)
    target.connect("leave",
                   lambda _t: highlight.remove_css_class("drop-highlight"))
    target.connect("drop", drop)
    widget.add_controller(target)


def add_file_drag(widget: Gtk.Widget, get_paths: Callable[[], list[Path]]) -> None:
    """Let files be dragged out of a widget, onto a device or a folder."""
    source = Gtk.DragSource(actions=Gdk.DragAction.COPY)

    def prepare(_source, _x, _y) -> Gdk.ContentProvider | None:
        paths = [p for p in get_paths() if p.exists()]
        return file_list(paths) if paths else None

    source.connect("prepare", prepare)
    source.connect("drag-begin", lambda s, _drag: s.set_icon(
        Gtk.WidgetPaintable.new(widget), 0, 0))
    widget.add_controller(source)


def _lobed(cx: float, cy: float, radius: float, lobes: int) -> Gsk.Path:
    """A circle with a wavy edge; 0 lobes is a plain circle."""
    builder = Gsk.PathBuilder.new()
    if not lobes:
        builder.add_circle(Graphene.Point().init(cx, cy), radius)
        return builder.to_path()
    depth = {4: 0.11, 5: 0.09, 6: 0.075, 8: 0.06}.get(lobes, 0.045)
    steps = 120
    for i in range(steps):
        angle = 2 * math.pi * i / steps
        r = radius * (1 - depth + depth * math.cos(lobes * angle))
        x, y = cx + r * math.sin(angle), cy - r * math.cos(angle)
        if i:
            builder.line_to(x, y)
        else:
            builder.move_to(x, y)
    builder.close()
    return builder.to_path()


def _with_alpha(color: Gdk.RGBA, alpha: float) -> Gdk.RGBA:
    out = Gdk.RGBA()
    out.red, out.green, out.blue = color.red, color.green, color.blue
    out.alpha = color.alpha * alpha
    return out


class Badge(Gtk.Box):
    """The shape that stands for a device, with its progress around it."""

    __gtype_name__ = "NearShareBadge"

    def __init__(self, name: str, device_type: int,
                 size: int = BADGE_SIZE) -> None:
        super().__init__(css_classes=["badge"], halign=Gtk.Align.CENTER,
                         hexpand=False,  # or the image's would count
                         valign=Gtk.Align.CENTER,
                         accessible_role=Gtk.AccessibleRole.PRESENTATION)
        self._size = size
        self._lobes = 0
        self._progress: float | None = None
        self._image = Gtk.Image(pixel_size=round(size * 0.42),
                                halign=Gtk.Align.CENTER, hexpand=True,
                                valign=Gtk.Align.CENTER)
        self.append(self._image)
        self.set_size_request(size + 12, size + 12)
        self.set_device(name, device_type)

    def set_device(self, name: str, device_type: int) -> None:
        color, self._lobes = identity(name)
        for i in range(len(BADGE_COLORS_LIGHT)):
            self.remove_css_class(f"id-{i}")
        self.add_css_class(f"id-{color}")
        self._image.set_from_icon_name(device_icon(device_type))
        self.queue_draw()

    def set_progress(self, fraction: float | None) -> None:
        """0 to 1 draws a ring; None removes it."""
        self._progress = fraction
        self.queue_draw()

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        width, height = self.get_width(), self.get_height()
        cx, cy, color = width / 2, height / 2, self.get_color()
        radius = self._size / 2
        if self._progress is not None:
            stroke = Gsk.Stroke.new(4)
            stroke.set_line_cap(Gsk.LineCap.ROUND)
            ring = radius + 3
            snapshot.append_stroke(_lobed(cx, cy, ring, 0), stroke,
                                   _with_alpha(color, 0.25))
            if self._progress > 0:
                stroke.set_dash([max(0.1, 2 * math.pi * ring * self._progress),
                                 1e4])
                snapshot.save()
                snapshot.translate(Graphene.Point().init(cx, cy))
                snapshot.rotate(-90)
                snapshot.append_stroke(_lobed(0, 0, ring, 0), stroke, color)
                snapshot.restore()
            radius -= 5
        snapshot.append_fill(_lobed(cx, cy, radius, self._lobes),
                             Gsk.FillRule.WINDING, color)
        self.snapshot_child(self._image, snapshot)


class PaperStack(Gtk.Box):
    """The chosen files: up to three sheets, the first one's type on top."""

    __gtype_name__ = "NearSharePaperStack"

    def __init__(self, names: list[str] | None = None) -> None:
        super().__init__(css_classes=["paper"], valign=Gtk.Align.CENTER,
                         hexpand=False,
                         accessible_role=Gtk.AccessibleRole.PRESENTATION)
        self._count = 0
        self._image = Gtk.Image(pixel_size=16, halign=Gtk.Align.CENTER,
                                hexpand=True, valign=Gtk.Align.CENTER)
        self.append(self._image)
        self.set_size_request(44, 48)
        self.set_names(names or [])

    def set_names(self, names: list[str]) -> None:
        self._count = min(3, len(names))
        if names:
            self._image.set_from_gicon(file_icon(names[0]))
        self.queue_draw()

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        cx, cy, color = self.get_width() / 2, self.get_height() / 2, self.get_color()
        ink = self._image.get_color()
        for angle in (-13, 9, 0)[3 - self._count:]:
            snapshot.save()
            snapshot.translate(Graphene.Point().init(cx, cy))
            snapshot.rotate(angle)
            sheet = Gsk.RoundedRect()
            sheet.init_from_rect(Graphene.Rect().init(-14, -18, 28, 36), 4)
            path = Gsk.PathBuilder.new()
            path.add_rounded_rect(sheet)
            path = path.to_path()
            snapshot.append_fill(path, Gsk.FillRule.WINDING, color)
            snapshot.append_stroke(path, Gsk.Stroke.new(1.2),
                                   _with_alpha(ink, 0.6))
            snapshot.restore()
        self.snapshot_child(self._image, snapshot)


class PinDisplay(Gtk.Box):
    """The PIN as four separate digits: they are compared one by one."""

    def __init__(self, pin: str = "") -> None:
        super().__init__(spacing=6, halign=Gtk.Align.CENTER,
                         accessible_role=Gtk.AccessibleRole.IMG)
        # Digits stay in this order in right-to-left languages too.
        self.set_direction(Gtk.TextDirection.LTR)
        self._digits = [Gtk.Label(
            css_classes=["pin-digit"],
            accessible_role=Gtk.AccessibleRole.PRESENTATION) for _ in range(4)]
        for label in self._digits:
            self.append(label)
        self.set_pin(pin)

    def set_pin(self, pin: str) -> None:
        for label, digit in zip(self._digits, pin.rjust(4)):
            label.set_label(digit)
        label_widget(self, f"PIN {' '.join(pin)}")


class DeviceButton(Gtk.Button):
    """One device in the field."""

    def __init__(self, peer: Peer, on_click: Callable[[], None],
                 on_files: Callable[[list[Path]], None] | None) -> None:
        super().__init__(css_classes=["flat", "device"])
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.set_child(box)
        self.badge = Badge(peer.device_name, peer.device_type)
        box.append(self.badge)
        # Names are arbitrarily long and up to anyone; two lines, then "…".
        self._name = Gtk.Label(
            wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, lines=2,
            ellipsize=Pango.EllipsizeMode.END, justify=Gtk.Justification.CENTER,
            width_chars=1, max_width_chars=13, css_classes=["caption-heading"])
        # No made-up hyphens: "frame-work" would be another name.
        attributes = Pango.AttrList()
        attributes.insert(Pango.attr_insert_hyphens_new(False))
        self._name.set_attributes(attributes)
        self._detail = Gtk.Label(
            ellipsize=Pango.EllipsizeMode.END, max_width_chars=14,
            css_classes=["caption", "dim-label"])
        box.append(self._name)
        box.append(self._detail)
        self._peer = peer
        self._status: str | None = None
        self._files: list[Path] = []
        self._ambiguous = False
        self.connect("clicked", lambda _b: on_click())
        if on_files is not None:
            add_file_drop(self, on_files)
        self._sync()

    def set_peer(self, peer: Peer, ambiguous: bool) -> None:
        """ambiguous: another device goes by the same name, so show where
        each of them is."""
        self._peer, self._ambiguous = peer, ambiguous
        self.badge.set_device(peer.device_name, peer.device_type)
        self._sync()

    def set_files(self, files: list[Path]) -> None:
        self._files = files
        if files:
            self.add_css_class("ready")
        else:
            self.remove_css_class("ready")
        self._sync()

    def set_status(self, text: str | None, progress: float | None = None) -> None:
        """What is going on with this device; None when nothing is."""
        self._status = text
        self.badge.set_progress(progress if text is not None else None)
        self._sync()

    def _sync(self) -> None:
        peer = self._peer
        kind = device_type_name(peer.device_type)
        self._name.set_label(peer.device_name)
        self._detail.set_label(
            self._status or (peer.host if self._ambiguous else kind))
        action = (f"Send {describe_files(self._files)}" if self._files
                  else "Choose files to send")
        self.set_tooltip_text(f"{action}\n{kind}, {peer.host}")
        label_widget(self, f"{peer.device_name}, {kind}",
                     self._status or action)


class Tray(Gtk.Stack):
    """What lies in front of this computer."""

    def __init__(self, on_choose: Callable[[], None] | None,
                 on_clear: Callable[[], None] | None) -> None:
        super().__init__(halign=Gtk.Align.CENTER, vhomogeneous=False,
                         hhomogeneous=False,
                         transition_type=Gtk.StackTransitionType.CROSSFADE)
        self._files: list[Path] = []
        self.pin_shown = False

        empty = Gtk.Button(css_classes=["tray", "empty"],
                           valign=Gtk.Align.CENTER)
        line = Gtk.Box(spacing=10)
        line.append(Gtk.Image.new_from_icon_name("list-add-symbolic"))
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        text.append(Gtk.Label(label="Drop files here", xalign=0,
                              css_classes=["heading"]))
        text.append(Gtk.Label(label="or click to choose them", xalign=0,
                              css_classes=["caption", "dim-label"]))
        line.append(text)
        empty.set_child(line)
        label_widget(empty, "Choose files to send")
        if on_choose is not None:
            empty.connect("clicked", lambda _b: on_choose())
        self.add_named(empty, "empty")

        card = Gtk.Box(spacing=12, css_classes=["tray"],
                       valign=Gtk.Align.CENTER)
        self._stack = PaperStack()
        card.append(self._stack)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                       valign=Gtk.Align.CENTER)
        self._title = Gtk.Label(xalign=0, css_classes=["heading"],
                                ellipsize=Pango.EllipsizeMode.MIDDLE,
                                max_width_chars=24)
        self._hint = Gtk.Label(xalign=0, wrap=True, max_width_chars=28,
                               css_classes=["caption", "dim-label"])
        text.append(self._title)
        text.append(self._hint)
        card.append(text)
        if on_clear is not None:
            clear = Gtk.Button(icon_name="window-close-symbolic",
                               tooltip_text="Put the files away (Esc)",
                               valign=Gtk.Align.CENTER,
                               css_classes=["flat", "circular"])
            clear.connect("clicked", lambda _b: on_clear())
            card.append(clear)
        add_file_drag(card, lambda: self._files)
        self.add_named(card, "files")

        ask = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      css_classes=["tray"], valign=Gtk.Align.CENTER)
        self._pin = PinDisplay()
        ask.append(self._pin)
        self._pin_text = Gtk.Label(
            wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=34,
            css_classes=["caption"])
        ask.append(self._pin_text)
        self.add_named(ask, "pin")

    def set_files(self, files: list[Path], hint: str = "") -> None:
        self._files = files
        self._stack.set_names([p.name for p in files])
        self._title.set_label(files[0].name if len(files) == 1
                              else count_files(len(files)))
        size = human_size(total_size(files))
        self._hint.set_label(f"{size} · {hint}" if hint else size)
        self._title.set_tooltip_text("\n".join(p.name for p in files[:20]))
        self._sync()

    def show_pin(self, pin: str, device: str) -> None:
        self._pin.set_pin(pin)
        self._pin_text.set_label(f"Does {device} show the same PIN?\n"
                                 "Then accept there.")
        self.pin_shown = True
        self._sync()
        announce(self, f"PIN {' '.join(pin)}. Check that {device} shows the "
                       "same.")

    def hide_pin(self) -> None:
        self.pin_shown = False
        self._sync()

    def _sync(self) -> None:
        self.set_visible_child_name(
            "pin" if self.pin_shown else "files" if self._files else "empty")


def announce(widget: Gtk.Widget, message: str) -> None:
    """Have a screen reader say something that just happened."""
    if hasattr(widget, "announce"):
        widget.announce(message, Gtk.AccessibleAnnouncementPriority.MEDIUM)


class NearbyField(Gtk.Box):
    """The devices in curved rows, the rings, and the tray at the front."""

    __gtype_name__ = "NearShareNearbyField"

    TILE = 116          # width of a device
    ROW = 128           # height of a row of devices, at least
    CURVE = 26          # how much lower the ends of a row are
    GAP = 18            # between the last row and the tray

    def __init__(self, tray: Tray) -> None:
        super().__init__(css_classes=["nearby"], hexpand=True,
                         accessible_role=Gtk.AccessibleRole.GROUP)
        # A box only for its care of the children: with its layout manager
        # gone, GTK asks do_measure and do_size_allocate below.
        self.set_layout_manager(None)
        self.set_overflow(Gtk.Overflow.HIDDEN)
        label_widget(self, "Nearby devices")
        self._devices: list[DeviceButton] = []
        self._visible = True
        self._placeholder: Gtk.Widget | None = None
        self.tray = tray
        tray.set_parent(self)
        self._ping = 0.0
        self._animation: Adw.TimedAnimation | None = None

    # ------------------------------------------------------------ content

    def set_visible_to_others(self, visible: bool) -> None:
        self._visible = visible
        if visible:
            self.add_css_class("visible-to-others")
        else:
            self.remove_css_class("visible-to-others")
        self.queue_draw()

    def set_placeholder(self, widget: Gtk.Widget) -> None:
        """Shown in place of the devices while there are none."""
        self._placeholder = widget
        widget.insert_before(self, self.tray)

    def add_device(self, button: DeviceButton) -> None:
        self._devices.append(button)
        button.insert_before(self, self.tray)  # Tab order: devices, then tray
        if self._placeholder is not None:
            self._placeholder.set_visible(False)
        self.ping()

    def remove_device(self, button: DeviceButton) -> None:
        self._devices.remove(button)
        button.unparent()
        if self._placeholder is not None:
            self._placeholder.set_visible(not self._devices)

    def ping(self, times: int = 1) -> None:
        """Send a ring outwards: someone arrived, or a search started."""
        if self._animation is not None:
            self._animation.skip()
        self._animation = Adw.TimedAnimation.new(
            self, 0.0, 1.0, 900, Adw.CallbackAnimationTarget.new(self._on_ping))
        self._animation.set_easing(Adw.Easing.EASE_OUT_CUBIC)
        self._animation.set_repeat_count(times)
        self._animation.play()

    def _on_ping(self, value: float) -> None:
        self._ping = value if value < 1.0 else 0.0
        self.queue_draw()

    # ------------------------------------------------------------- layout

    def _columns(self, width: int) -> int:
        return max(1, min(5, width // self.TILE))

    def _rows(self, width: int) -> list[list[DeviceButton]]:
        """Fullest row nearest to this computer, as around a table."""
        columns = self._columns(width)
        devices = self._devices
        first = len(devices) % columns
        rows = [devices[:first]] if first else []
        return rows + [devices[i:i + columns]
                       for i in range(first, len(devices), columns)]

    def _measured(self, widget: Gtk.Widget, width: int) -> tuple[int, int]:
        natural = min(width, widget.measure(Gtk.Orientation.HORIZONTAL, -1)[1])
        minimum = widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        natural = max(natural, minimum)
        return natural, widget.measure(Gtk.Orientation.VERTICAL, natural)[1]

    def _row_height(self) -> int:
        """Two-line names and large fonts need more than the usual."""
        return max(self.ROW, *(4 + d.measure(Gtk.Orientation.VERTICAL,
                                             self.TILE)[1]
                               for d in self._devices))

    def _upper_height(self, width: int) -> int:
        if self._devices:
            return len(self._rows(width)) * self._row_height() + self.CURVE
        if self._placeholder is not None:
            return max(150, self._measured(self._placeholder, width)[1] + 16)
        return self.ROW

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation: Gtk.Orientation,
                   for_size: int) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.HORIZONTAL:
            children = [self.tray, *([self._placeholder] if self._placeholder
                                     and not self._devices else [])]
            minimum = max(c.measure(orientation, -1)[0] for c in children)
            minimum = max(minimum, self.TILE * 2)
            return minimum, max(minimum, self.TILE * 4), -1, -1
        width = for_size if for_size > 0 else self.TILE * 3
        # Room for the tallest thing the tray shows, so that the devices do
        # not move under the pointer when it changes.
        tray = max(self._measured(child, width)[1]
                   for child in self._tray_pages())
        height = self._upper_height(width) + self.GAP + tray + 8
        return height, height, -1, -1

    def _tray_pages(self) -> list[Gtk.Widget]:
        pages, child = [], self.tray.get_first_child()
        while child is not None:
            pages.append(child)
            child = child.get_next_sibling()
        return pages

    @staticmethod
    def _place(widget: Gtk.Widget, x: float, y: float, width: int,
               height: int) -> None:
        widget.allocate(width, height, -1, Gsk.Transform.new().translate(
            Graphene.Point().init(round(x), round(y))))

    def do_size_allocate(self, width: int, height: int, _baseline: int) -> None:
        tray_width, tray_height = self._measured(self.tray, width)
        self._tray_top = height - tray_height - 8
        self._place(self.tray, (width - tray_width) / 2, self._tray_top,
                    tray_width, tray_height)
        if self._placeholder is not None and not self._devices:
            w, h = self._measured(self._placeholder, width)
            self._place(self._placeholder, (width - w) / 2, 8, w, h)
        row_height = self._row_height() if self._devices else self.ROW
        for r, row in enumerate(self._rows(width)):
            # Never wider than needed: a few devices stay close together.
            step = min(width / len(row), self.TILE * 1.35)
            for i, button in enumerate(row):
                x = width / 2 + (i - (len(row) - 1) / 2) * step
                off = (x - width / 2) / (width / 2)
                self._place(button, x - self.TILE / 2,
                            r * row_height + self.CURVE * off * off * 1.6,
                            self.TILE, row_height - 4)

    # ------------------------------------------------------------ drawing

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        width, height = self.get_width(), self.get_height()
        color = self.get_color()
        cx, cy = width / 2, height + 10
        reach = math.hypot(width / 2, height)
        stroke = Gsk.Stroke.new(1.5)
        if not self._visible:
            stroke.set_dash([3, 7])
        for i in range(1, 5):
            snapshot.append_stroke(
                _lobed(cx, cy, 34 + (reach - 34) * i / 4.4, 0), stroke,
                _with_alpha(color, 0.34 - 0.06 * i))
        if 0.0 < self._ping < 1.0:
            snapshot.append_stroke(
                _lobed(cx, cy, 34 + (reach - 34) * self._ping, 0),
                Gsk.Stroke.new(4), _with_alpha(color, 0.5 * (1 - self._ping)))
        child = self.get_first_child()
        while child is not None:
            if child.get_visible():
                self.snapshot_child(child, snapshot)
            child = child.get_next_sibling()


class DeviceList:
    """Keeps a NearbyField's buttons in step with the peers found."""

    def __init__(self, field: NearbyField, on_click: Callable[[str], None],
                 on_files: Callable[[str, list[Path]], None] | None) -> None:
        self.field = field
        self.peers: dict[str, Peer] = {}
        self.buttons: dict[str, DeviceButton] = {}
        self._on_click, self._on_files = on_click, on_files
        self._files: list[Path] = []

    def update(self, peers: dict[str, Peer]) -> None:
        self.peers = peers
        names = [p.device_name for p in peers.values()]
        for key in [k for k in self.buttons if k not in peers]:
            self.field.remove_device(self.buttons.pop(key))
        for key, peer in peers.items():
            button = self.buttons.get(key)
            if button is None:
                button = DeviceButton(
                    peer, lambda key=key: self._on_click(key),
                    (lambda files, key=key: self._on_files(key, files))
                    if self._on_files else None)
                button.set_files(self._files)
                self.buttons[key] = button
                self.field.add_device(button)
            button.set_peer(peer, names.count(peer.device_name) > 1)

    def set_files(self, files: list[Path]) -> None:
        self._files = files
        for button in self.buttons.values():
            button.set_files(files)


def empty_state(on_look_again: Callable[[], None]) -> tuple[Gtk.Widget, Callable]:
    """The text shown while no device is there, and a function that says
    whether the search has only just begun."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                  valign=Gtk.Align.START, margin_top=10, margin_start=12,
                  margin_end=12)
    title = Gtk.Label(css_classes=["title-4"], wrap=True,
                      justify=Gtk.Justification.CENTER)
    text = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                     max_width_chars=40)
    button = Gtk.Button(label="Look Again", halign=Gtk.Align.CENTER,
                        margin_top=4, css_classes=["pill"])
    button.connect("clicked", lambda _b: on_look_again())
    for widget in (title, text, button):
        box.append(widget)

    def set_searching(searching: bool) -> None:
        title.set_label("Looking around…" if searching else "Nobody nearby yet")
        text.set_label(
            "This takes a few seconds." if searching else
            "Open Quick Share on the other device and keep it on screen. "
            "Both devices need to be on the same Wi-Fi network.")
        # Keeps its place, so that nothing jumps when it appears.
        button.set_sensitive(not searching)
        button.set_opacity(0.0 if searching else 1.0)

    set_searching(True)
    return box, set_searching


def settle(seconds: int, callback: Callable[[], None]) -> int:
    return GLib.timeout_add_seconds(seconds, lambda: (callback(), False)[1])
