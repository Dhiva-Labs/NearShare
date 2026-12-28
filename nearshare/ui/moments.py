"""The one thing that needs attention now, at the bottom of the window.

A request with its PIN, the question whether to trust a computer, a text
that arrived, how a transfer goes and how it ended: each is a Moment, and
they all appear in the same place, on whatever page the window shows. The
rest of the window makes room; nothing is covered and nothing pops up over
something else.

Questions come one after the other, in the order in which they arrived.
They never take the keyboard: an answer that gives something away works
only after it has been on screen for a moment, and never by Enter.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, GLib, Gtk, Pango  # noqa: E402

from .nearby import Badge, PinDisplay, announce, file_icon  # noqa: E402

# How long an answer that gives something away waits before it works.
ACCEPT_DELAY_MS = 700
# How long a result stays if nobody touches it.
RESULT_SECONDS = 12


@dataclass
class Button:
    label: str                      # with a _mnemonic
    run: Callable[[], None]
    style: str = ""                 # suggested-action, destructive-action
    careful: bool = False           # see ACCEPT_DELAY_MS


@dataclass
class Moment:
    name: str                       # the device
    title: str
    detail: str = ""
    device_type: int = 0
    pin: str = ""
    note: str = ""                  # what to do with the PIN
    warning: str = ""
    files: list[tuple[str, str]] = field(default_factory=list)  # name, size
    text: str = ""
    buttons: list[Button] = field(default_factory=list)
    fraction: float | None = None   # progress
    question: bool = False
    fades: bool = False             # goes away by itself


class MomentCard(Gtk.Revealer):
    """Shows the most pressing Moment."""

    def __init__(self, on_current: Callable[[str | None], None]) -> None:
        super().__init__(
            transition_type=Gtk.RevealerTransitionType.SLIDE_UP,
            transition_duration=220, vexpand=False)
        self._on_current = on_current
        self.moments: dict[str, Moment] = {}
        self.current: str | None = None
        self._ready_at: dict[str, int] = {}
        self._timer = 0
        self._shown: Moment | None = None

        # The answers stay in view even where the rest has to scroll.
        area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                       css_classes=["moment-area"])
        self.set_child(area)
        self._scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True)
        area.append(self._scroller)
        clamp = Adw.Clamp(maximum_size=520, tightening_threshold=520)
        self._scroller.set_child(clamp)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                       margin_top=14, margin_bottom=12, margin_start=14,
                       margin_end=14, accessible_role=Gtk.AccessibleRole.GROUP)
        clamp.set_child(card)
        self.card = card

        top = Gtk.Box(spacing=12)
        card.append(top)
        self._badge = Badge("", 0, size=48)
        self._badge.set_valign(Gtk.Align.START)
        top.append(self._badge)
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                        hexpand=True, valign=Gtk.Align.CENTER)
        top.append(words)
        self._title = Gtk.Label(xalign=0, wrap=True, css_classes=["title-4"],
                                wrap_mode=Pango.WrapMode.WORD_CHAR)
        self._detail = Gtk.Label(xalign=0, wrap=True,
                                 wrap_mode=Pango.WrapMode.WORD_CHAR)
        self._more = Gtk.Label(xalign=0, css_classes=["caption", "dim-label"])
        for label in (self._title, self._detail, self._more):
            words.append(label)

        self._warning = Gtk.Label(wrap=True, xalign=0,
                                  css_classes=["warning", "heading"])
        card.append(self._warning)
        self._text = Gtk.Label(
            wrap=True, xalign=0, selectable=True, lines=6,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            ellipsize=Pango.EllipsizeMode.END, css_classes=["moment-text"])
        card.append(self._text)
        self._pin = PinDisplay()
        card.append(self._pin)
        self._note = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
        card.append(self._note)
        self._files = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.append(self._files)
        self._buttons = Gtk.FlowBox(
            homogeneous=True, column_spacing=10, row_spacing=8,
            selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=3,
            min_children_per_line=1, margin_bottom=14, margin_start=14,
            margin_end=14)
        area.append(Adw.Clamp(child=self._buttons, maximum_size=520,
                              tightening_threshold=520))

    # ------------------------------------------------------------ content

    def put(self, key: str, moment: Moment) -> None:
        """Show this, or have it wait. The same key again changes what is
        there, in place."""
        self.moments[key] = moment
        self._sync()

    def drop(self, key: str) -> None:
        if self.moments.pop(key, None) is not None:
            self._ready_at.pop(key, None)
            self._sync()

    @property
    def questions(self) -> int:
        return sum(m.question for m in self.moments.values())

    def _sync(self) -> None:
        # The oldest question; without one, the newest of the rest.
        questions = [k for k, m in self.moments.items() if m.question]
        key = questions[0] if questions else next(
            reversed(self.moments), None)
        changed = key != self.current
        self.current = key
        moment = self.moments.get(key) if key else None
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if moment is not None:
            self._render(key, moment, changed, len(questions))
            if moment.fades:
                self._timer = GLib.timeout_add_seconds(
                    RESULT_SECONDS, self._fade, key)
        self.set_reveal_child(moment is not None)
        if changed:
            self._on_current(key)

    def _fade(self, key: str) -> bool:
        self._timer = 0
        self.drop(key)
        return False

    def _render(self, key: str, moment: Moment, changed: bool,
                questions: int) -> None:
        def show(label: Gtk.Label, text: str) -> None:
            label.set_label(text)
            label.set_visible(bool(text))

        self._badge.set_device(moment.name, moment.device_type)
        self._badge.set_progress(moment.fraction)
        show(self._title, moment.title)
        show(self._detail, moment.detail)
        show(self._more, f"{questions - 1} more waiting"
             if moment.question and questions > 1 else "")
        show(self._warning, moment.warning)
        show(self._text, moment.text)
        show(self._note, moment.note)
        self._pin.set_visible(bool(moment.pin))
        if moment.pin:
            self._pin.set_pin(moment.pin)
        old, self._shown = self._shown, moment
        if not changed and old is not None and old.files == moment.files \
                and [b.label for b in old.buttons] \
                == [b.label for b in moment.buttons]:
            return  # only the figures moved
        self._fill_files(moment.files)
        self._fill_buttons(key, moment.buttons)
        if changed or old is None or old.title != moment.title:
            announce(self, " ".join(filter(None, (
                moment.title, moment.detail, moment.warning,
                f"PIN {' '.join(moment.pin)}" if moment.pin else ""))))

    def _fill_files(self, files: list[tuple[str, str]]) -> None:
        while (child := self._files.get_first_child()) is not None:
            self._files.remove(child)
        self._files.set_visible(bool(files))
        shown = files if len(files) <= 3 else files[:2]
        for name, size in shown:
            line = Gtk.Box(spacing=8)
            line.append(Gtk.Image.new_from_gicon(file_icon(name)))
            # Cut in the middle: the end of a file name says what it is.
            line.append(Gtk.Label(
                label=name, xalign=0, hexpand=True, tooltip_text=name,
                ellipsize=Pango.EllipsizeMode.MIDDLE))
            line.append(Gtk.Label(label=size,
                                  css_classes=["caption", "dim-label"]))
            self._files.append(line)
        if len(files) > len(shown):
            self._files.append(Gtk.Label(
                label=f"and {len(files) - len(shown)} more", xalign=0,
                css_classes=["dim-label"]))

    def _fill_buttons(self, key: str, buttons: list[Button]) -> None:
        self._buttons.remove_all()
        self._buttons.set_visible(bool(buttons))
        self._buttons.set_max_children_per_line(max(1, len(buttons)))
        now = GLib.get_monotonic_time()
        ready = self._ready_at.setdefault(key, now + ACCEPT_DELAY_MS * 1000)
        for spec in buttons:
            button = Gtk.Button(label=spec.label, use_underline=True)
            if spec.style:
                button.add_css_class(spec.style)
            button.connect("clicked", lambda _b, run=spec.run: run())
            if spec.careful and ready > now:
                button.set_sensitive(False)
                GLib.timeout_add((ready - now) // 1000,
                                 lambda b=button: (b.set_sensitive(True),
                                                   False)[1])
            child = Gtk.FlowBoxChild(child=button, focusable=False)
            self._buttons.append(child)

    def button(self, label: str) -> Gtk.Button | None:
        """The button with this label, for the tests."""
        child = self._buttons.get_first_child()
        while child is not None:
            button = child.get_child()
            if button.get_label().replace("_", "") == label:
                return button
            child = child.get_next_sibling()
        return None
