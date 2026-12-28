"""NearShareService: the headless core the GTK UI and CLI both drive.

Owns the TCP receive server, the mDNS advertiser (visibility on/off), the
mDNS browser (nearby peers), and outbound sends. Also serves a JSON-lines
control socket at $XDG_RUNTIME_DIR/nearshare.sock so the `nearshare`
CLI can toggle visibility, query status, and start sends against the
running app:

    {"cmd": "status"}                      -> {"visible": true, ...}
    {"cmd": "on"} / {"cmd": "off"} / {"cmd": "toggle"}
    {"cmd": "peers"}                       -> {"peers": [...]}
    {"cmd": "look-again"}                  -> {"ok": true}
    {"cmd": "show", "files": [...], "token": "..."}   -> {"ok": true}
    {"cmd": "send", "peer": "<instance>", "files": ["/path", ...]}

What a stranger on the network can cause here is limited in three places:
while this computer is hidden nothing is accepted at all, each address gets
a few connections and one question at a time, and an address whose requests
keep being declined is not put in front of the person again for a while.
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
import logging
import os
import time
from pathlib import Path
from typing import Awaitable, Callable

from . import names
from .ble import BleAdvertiser, BleScanner, BleUnavailable
from .connection import (MAX_DEVICE_NAME_CHARS, Events, InboundConnection,
                         OutboundConnection, announced_name, clean_text,
                         describe_error,
                         random_endpoint_id)
from .mdns import (Advertiser, Browser, Peer, _interfaces, _local_addresses,
                   loopback_only)
from .qr import (CHOOSING_SECONDS, GONE_SECONDS, SETTLE_SECONDS,
                 VALID_SECONDS, QrError, QrGone, QrInvitation)
from .trust import TrustStore

log = logging.getLogger("nearshare.service")

# Concurrent inbound connections allowed before new ones are refused.
# One sender at a time is the norm; the headroom covers a retrying phone
# overlapping with a finishing transfer.
MAX_CONCURRENT_INBOUND = 8
# Of those, how many may come from one address, so that a single machine
# cannot lock every other sender out.
MAX_INBOUND_PER_HOST = 3
# Questions ("Pixel 9 wants to share...") waiting for an answer.
MAX_PENDING_REQUESTS = 3
# After this many requests in a row that were declined or ignored, an
# address is declined without asking until REFUSAL_WINDOW seconds have
# passed since the last of them.
MAX_REFUSALS = 3
REFUSAL_WINDOW = 120.0
NETWORK_POLL_INTERVAL = 10.0


def control_socket_path() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return Path(runtime) / "nearshare.sock"


class AlreadyRunning(RuntimeError):
    """Another instance already owns the control socket.

    Without this check every launch would happily start a second full
    service: a second mDNS advertisement, a second TCP listener and a
    second BLE beacon, so phones list this machine once per running
    instance. Raised by start() before anything is advertised.
    """


async def _instance_is_alive(path: Path) -> bool:
    """True if something is actually serving the control socket.

    A socket file left behind by a killed process still `exists()`, so
    liveness has to be probed by connecting, not by stat-ing.
    """
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(path)), timeout=2)
    except (ConnectionRefusedError, FileNotFoundError, OSError,
            asyncio.TimeoutError):
        return False
    try:
        writer.write(json.dumps({"cmd": "status"}).encode() + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=2)
        return bool(line.strip())
    except (OSError, asyncio.TimeoutError):
        return False
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except (OSError, asyncio.TimeoutError):
            pass


def default_device_name() -> str:
    return names.default_name()


class NearShareService:
    def __init__(self, device_name: str | None = None,
                 download_dir: Path | None = None,
                 events: Events | None = None) -> None:
        self.device_name = device_name or default_device_name()
        self.download_dir = download_dir or Path.home() / "Downloads"
        self.events = events or Events()
        self.trust = TrustStore()
        self.endpoint_id = random_endpoint_id()
        self.port: int | None = None
        self._server: asyncio.Server | None = None
        self._control: asyncio.Server | None = None
        self._control_path = control_socket_path()
        self._advertiser: Advertiser | None = None
        self._ble = BleAdvertiser()
        self.ble_status = "off"  # "on", "off", or "unavailable: <why>"
        self._ble_scanner = BleScanner(on_activity=self._ble_activity_seen)
        self.ble_scan_status = "off"
        self._inbound_count = 0
        self._inbound_hosts: dict[str, int] = {}
        self._pending_hosts: set[str] = set()
        self._refusals: dict[str, tuple[int, float]] = {}
        # For tests, which connect directly instead of advertising.
        self.accept_while_hidden = False
        # Optional: Events for one session, given its id. The UI uses it to
        # tell two transfers with the same device name apart; without it
        # every session reports to `events`.
        self.events_for: Callable[[str], Events] | None = None
        self._want_visible = False
        self._network_task: asyncio.Task | None = None
        self.on_show: Callable[[list[str], str], None] | None = None
        self._watchers: list[Callable[[dict[str, Peer]], None]] = []
        self._session_ids = itertools.count(1)
        self.last_ble_activity: float = 0.0
        self._ble_notified_at: float = 0.0
        self.on_ble_activity: Callable[[], None] | None = None
        self.browser = Browser(on_change=self._peers_changed)
        self.on_visibility_changed: Callable[[bool], None] | None = None
        self.on_peers_changed: Callable[[dict[str, Peer]], None] | None = None
        # Running transfers by session id, so the UI can cancel one. A
        # cancelled task tells the other side on its way out.
        self._transfers: dict[str, asyncio.Task] = {}

    # ------------------------------------------------------------ lifecycle

    async def start(self, visible: bool = True) -> None:
        """Bind the TCP server + control socket; optionally go visible.

        Raises AlreadyRunning, with nothing left running, if another
        instance is serving this user.
        """
        try:
            await self._start(visible)
        except BaseException:
            await self.stop()
            raise

    async def _start(self, visible: bool) -> None:
        # First of all: the control socket is what says "already running".
        await self._start_control_socket()
        self._server = await asyncio.start_server(
            self._handle_inbound, port=0,
            host="127.0.0.1" if loopback_only() else "0.0.0.0")
        self.port = self._server.sockets[0].getsockname()[1]
        log.info("receive server on port %d", self.port)

        self._advertiser = Advertiser(self.device_name, self.endpoint_id,
                                      self.port)
        self.browser.ignore_instance(self.endpoint_id)
        # Discovery runs regardless of our own visibility: being hidden
        # means "don't advertise", not "don't see others".
        try:
            await self.browser.start()
        except Exception as exc:
            # No network yet, e.g. when started at login. _watch_network
            # tries again as soon as there is one.
            log.warning("cannot look for devices yet: %s", exc)
        await self._start_ble_scan()
        if visible:
            await self.set_visible(True)
        self._network_task = asyncio.ensure_future(self._watch_network())

    async def _watch_network(self) -> None:
        """Follow the computer from one network to the next.

        mDNS sockets belong to the interfaces that existed when they were
        opened, and an advertisement carries an address. After joining
        another Wi-Fi network both were stale: the computer could neither
        be found nor find anyone until NearShare was restarted.
        """
        known = _local_addresses(), _interfaces()
        while True:
            await asyncio.sleep(NETWORK_POLL_INTERVAL)
            current = _local_addresses(), _interfaces()
            if current == known and self.browser.active and (
                    self._advertiser.active or not self._want_visible):
                continue
            log.info("network changed; starting discovery over")
            try:
                if self._advertiser.active:
                    try:
                        await self._advertiser.stop()
                    except Exception as exc:
                        log.debug("old advertisement: %s", exc)
                if self._want_visible:
                    await self._advertiser.start()
                await self.browser.restart()
                known = current
            except Exception as exc:
                log.info("still no usable network: %s", exc)

    async def stop(self) -> None:
        if self._network_task is not None:
            self._network_task.cancel()
            self._network_task = None
        for server in (self._server, self._control):
            if server is not None:
                server.close()  # no new connections
        if self._control is not None:
            # Only a socket this instance made: after AlreadyRunning the
            # file belongs to the instance that is running.
            self._control_path.unlink(missing_ok=True)
        try:
            await self.set_visible(False)
        except Exception as exc:  # e.g. the network went away
            log.warning("could not withdraw the advertisement: %s", exc)
        # Running transfers next: they get to say goodbye, and closing a
        # server waits for its connections.
        tasks = [t for t in self._transfers.values() if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=2.5)
        if self._ble_scanner.active:
            await asyncio.to_thread(self._ble_scanner.stop)
        await self.browser.stop()
        closing = [asyncio.ensure_future(server.wait_closed())
                   for server in (self._server, self._control)
                   if server is not None]
        if closing:
            # Waits for the other ends as well; they may take their time.
            await asyncio.wait(closing, timeout=0.5)
            for waiter in closing:
                waiter.cancel()
        self._server = self._control = None

    # ------------------------------------------------------------ visibility

    @property
    def visible(self) -> bool:
        """Whether the person wants to be found. Without a network there
        is nobody to be found by, but the answer stays the same."""
        return self._want_visible

    async def set_visible(self, visible: bool) -> bool:
        if self._advertiser is None:
            return False
        self._want_visible = visible
        if visible and not self._advertiser.active:
            try:
                await self._advertiser.start()
            except Exception as exc:
                log.warning("cannot advertise yet: %s", exc)
            await self._set_ble(True)
        elif not visible and self._advertiser.active:
            await self._advertiser.stop()
            await self._set_ble(False)
        if self.on_visibility_changed:
            self.on_visibility_changed(self.visible)
        return self.visible

    async def _start_ble_scan(self) -> None:
        """Passive scan for Quick Share BLE beacons from phones; presence
        signal only (the beacon has no address), never fails startup."""
        if loopback_only():
            return
        try:
            await asyncio.to_thread(self._ble_scanner.start)
            self.ble_scan_status = "on"
        except BleUnavailable as exc:
            self.ble_scan_status = f"unavailable: {exc}"
            log.info("BLE scanning unavailable: %s", exc)

    def _ble_activity_seen(self) -> None:
        """Called from the BLE thread whenever a nearby device broadcasts
        the Quick Share beacon (phone share sheet / receive screen open)."""
        import subprocess
        now = time.monotonic()
        self.last_ble_activity = now
        if self.on_ble_activity:
            self.on_ble_activity()
        # If we're hidden, nudge the user now and then: someone nearby is
        # actively using Quick Share and can't see us. Rarely, because
        # anything with a Bluetooth radio can send this beacon.
        if not self.visible and (not self._ble_notified_at or
                                 now - self._ble_notified_at > 600):
            self._ble_notified_at = now
            try:
                subprocess.Popen(
                    ["notify-send", "-a", "NearShare",
                     "Quick Share activity nearby",
                     "A nearby device is using Quick Share. "
                     "Turn on visibility to receive."],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                pass

    async def watch_devices(self, watching: bool) -> None:
        """Whether a window with the list of devices is open."""
        self.browser.set_watching(watching)

    async def look_again(self) -> None:
        """Start the search for nearby devices over."""
        await self.browser.restart()

    async def _set_ble(self, on: bool) -> None:
        """Start/stop the BLE trigger beacon; never fails visibility."""
        if loopback_only():
            self.ble_status = "unavailable: kept to this computer"
            return
        try:
            if on and not self._ble.active:
                await asyncio.to_thread(self._ble.start)
                self.ble_status = "on"
            elif not on and self._ble.active:
                await asyncio.to_thread(self._ble.stop)
                self.ble_status = "off"
        except BleUnavailable as exc:
            self.ble_status = f"unavailable: {exc}"
            log.warning("BLE advertising unavailable (%s); "
                        "mDNS-only mode - the phone may need its Quick "
                        "Share screen open to see this device", exc)

    async def toggle(self) -> bool:
        return await self.set_visible(not self.visible)

    # ------------------------------------------------------------ transfers

    async def _handle_inbound(self, reader: asyncio.StreamReader,
                              writer: asyncio.StreamWriter) -> None:
        # Cap concurrent inbound connections. Legitimate use is one
        # sender at a time (occasionally two); without a cap anyone on
        # the LAN can open sockets until the process runs out of file
        # descriptors, and each one costs a task, buffers and a
        # keep-alive timer. Refuse politely rather than queueing, so a
        # flood cannot delay a real transfer either.
        peer = writer.get_extra_info("peername")
        host = peer[0] if peer else ""
        refuse = None
        if not self.visible and not self.accept_while_hidden:
            # Hidden means hidden: not only unlisted, but unreachable for
            # a device that still knows the port.
            refuse = "this computer is hidden"
        elif self._inbound_count >= MAX_CONCURRENT_INBOUND:
            refuse = f"{self._inbound_count} already in progress"
        elif self._inbound_hosts.get(host, 0) >= MAX_INBOUND_PER_HOST:
            refuse = "too many from this address"
        if refuse is not None:
            log.warning("refusing connection from %s: %s", host, refuse)
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            return
        self._inbound_count += 1
        self._inbound_hosts[host] = self._inbound_hosts.get(host, 0) + 1
        try:
            session = self.new_session_id()
            events = self._events(session)
            guarded = dataclasses.replace(
                events, on_transfer_request=self._guard_request(
                    events.on_transfer_request, events.on_auto_accept),
                on_pair_request=self._guard_request(events.on_pair_request))
            conn = InboundConnection(reader, writer, guarded,
                                     self.device_name, self.download_dir,
                                     self.trust)
            await self._run_tracked(conn, "receive", session)
        except asyncio.CancelledError:
            if not conn._closed:
                raise
            # Cancelled from the window, and already unwound.
        finally:
            self._inbound_count -= 1
            self._inbound_hosts[host] -= 1
            if not self._inbound_hosts[host]:
                del self._inbound_hosts[host]

    def _guard_request(self, ask, auto_accept=None):
        """Decide whether the person is asked at all.

        A request raises a window and a notification, so a device that
        sends one after another could make the computer unusable, or wear
        someone down until they press Accept. A trusted device that proved
        itself in this session is accepted without a question; everything
        else about its transfer is checked like anybody's.
        """
        if ask is None:
            return None

        async def guarded(request) -> bool:
            if getattr(request, "trusted", None) is not None:
                try:
                    self.trust.touch(request.trusted.key)
                except OSError as exc:
                    log.warning("cannot note the last use: %s", exc)
                if auto_accept is not None:
                    auto_accept(request)
                return True
            host = request.host
            count, last = self._refusals.get(host, (0, 0.0))
            if time.monotonic() - last > REFUSAL_WINDOW:
                count = 0
            if (host in self._pending_hosts
                    or len(self._pending_hosts) >= MAX_PENDING_REQUESTS
                    or count >= MAX_REFUSALS):
                log.warning("declined a request from %s without asking",
                            host)
                return False
            self._pending_hosts.add(host)
            accepted = False
            try:
                accepted = bool(await ask(request))
                return accepted
            finally:
                self._pending_hosts.discard(host)
                if accepted:
                    self._refusals.pop(host, None)
                else:
                    if len(self._refusals) > 1000:
                        self._refusals.clear()
                    self._refusals[host] = (count + 1, time.monotonic())

        return guarded

    def new_session_id(self) -> str:
        return str(next(self._session_ids))

    def _events(self, session: str) -> Events:
        return self.events_for(session) if self.events_for else self.events

    async def send_files(self, peer: Peer, files: list[Path],
                         session: str | None = None,
                         invitation: QrInvitation | None = None) -> None:
        """Send files to a discovered peer. Raises on failure.

        Pass a session from new_session_id() to be able to cancel exactly
        this transfer, and to have it report through `events_for`.
        """
        if session is None:
            session, events = self.new_session_id(), self.events
        else:
            events = self._events(session)
        conn = OutboundConnection(peer.host, peer.port, events,
                                  self.device_name, files,
                                  peer_name=peer.device_name,
                                  trust=self.trust, invitation=invitation)
        await self._run_tracked(conn, "send", session)

    async def pair(self, peer: Peer, session: str) -> None:
        """Ask another NearShare to trust each other from now on. The
        session's on_pair_request and on_paired say how it goes."""
        conn = OutboundConnection(peer.host, peer.port, self._events(session),
                                  self.device_name, [],
                                  peer_name=peer.device_name,
                                  trust=self.trust, pair=True)
        await self._run_tracked(conn, "pair", session)

    async def _run_tracked(self, conn, direction: str, session: str) -> None:
        """Run a connection as a task that can be found and cancelled."""
        task = asyncio.ensure_future(conn.run())
        task.nearshare = (conn, direction)  # type: ignore[attr-defined]
        self._transfers[session] = task
        try:
            await task
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            raise
        finally:
            self._transfers.pop(session, None)

    def cancel_session(self, session: str) -> bool:
        """Stop one running transfer. Partly received files are deleted by
        the connection as it unwinds."""
        task = self._transfers.get(session)
        if task is None or task.done():
            return False
        task.cancel()
        return True

    def cancel_transfer(self, device: str, direction: str) -> bool:
        """Stop the running transfer with `device`, if there is one.

        Returns whether a transfer was found.
        """
        for session, task in list(self._transfers.items()):
            conn, kind = task.nearshare  # type: ignore[attr-defined]
            if kind == direction and conn.peer_name == device:
                return self.cancel_session(session)
        return False

    async def set_device_name(self, name: str) -> None:
        """Change the name nearby devices see, re-advertising if visible."""
        name = name.strip()
        if not name or name == self.device_name:
            return
        self.device_name = name
        if self._advertiser is None:
            return
        was_visible = self._want_visible
        if self._advertiser.active:
            await self._advertiser.stop()
        self._advertiser = Advertiser(name, self.endpoint_id,
                                      self._advertiser.port)
        if was_visible:
            try:
                await self._advertiser.start()
            except Exception as exc:
                log.warning("cannot advertise yet: %s", exc)

    async def send_by_code(
            self, invitation: QrInvitation,
            files: list[Path] | Callable[[Peer], Awaitable[list[Path]]],
            session: str, on_scanned: Callable[[Peer], None] | None = None,
            ) -> None:
        """Wait for the device that scans the code, then send it the files.
        These may be chosen only then: a function is awaited for them.

        Raises QrError if nobody scanned in time, or more than one device.
        """
        loop = asyncio.get_running_loop()
        first, second = loop.create_future(), loop.create_future()
        latest: list[Peer] = []
        names_told: list[str] = []  # by a phone that hides its name
        present = [False]
        changed = asyncio.Event()

        def look(peers: dict[str, Peer]) -> None:
            # Also after the first answer: a second one stops everything,
            # up to the moment the files are announced.
            present[0] = False
            changed.set()
            for peer in peers.values():
                name = invitation.read(peer.qr_record)
                if name is None:
                    continue
                present[0] = True
                invitation.hosts.add(peer.host)
                name = clean_text(name, MAX_DEVICE_NAME_CHARS)
                if name:
                    names_told[:] = [name]
                # Where the phone is by the time the files are chosen.
                latest[:] = [dataclasses.replace(peer, device_name=(
                    names_told or [peer.device_name])[0])]
                if not first.done():
                    first.set_result(None)
                if len(invitation.hosts) > 1 and not second.done():
                    second.set_result(None)

        self._watchers.append(look)
        choosing = None
        try:
            look(self.browser.peers)
            try:
                await asyncio.wait_for(first, VALID_SECONDS)
            except asyncio.TimeoutError:
                raise QrError("nobody scanned the code in time") from None
            await asyncio.sleep(SETTLE_SECONDS)
            invitation.claim()
            if on_scanned is not None:
                on_scanned(latest[0])
            if callable(files):
                choosing = asyncio.ensure_future(files(latest[0]))
                until = loop.time() + CHOOSING_SECONDS
                while not choosing.done():
                    # A phone does not wait for ever, and says goodbye. Better
                    # to hear that now than after the files are chosen.
                    changed.clear()
                    news = asyncio.ensure_future(changed.wait())
                    done, _ = await asyncio.wait(
                        {choosing, second, news},
                        timeout=until - loop.time() if present[0]
                        else GONE_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED)
                    news.cancel()
                    invitation.check_single()
                    if not done:
                        raise QrGone("the phone stopped waiting")
                files = choosing.result()
            await self.send_files(latest[0], files, session, invitation)
        finally:
            if choosing is not None:
                choosing.cancel()
            self._watchers.remove(look)
            invitation.close()

    def _peers_changed(self, peers: dict[str, Peer]) -> None:
        for watcher in list(self._watchers):
            watcher(peers)
        if self.on_peers_changed:
            self.on_peers_changed(peers)

    # ------------------------------------------------------------ control API

    async def _start_control_socket(self) -> None:
        path = self._control_path = control_socket_path()
        if path.exists():
            if await _instance_is_alive(path):
                raise AlreadyRunning(
                    "another NearShare instance is already running")
            # Nothing listening: a previous run was killed without
            # cleaning up. Safe to take the stale socket over.
            path.unlink()
        # bind() creates the socket file with mode 0777 & ~umask, so with
        # a typical 022 umask it's briefly group/world-accessible before
        # the chmod below runs. The control socket accepts a "send"
        # command that can push any file the daemon's user can read to
        # any LAN peer, so close that window instead of just narrowing it
        # after the fact.
        old_umask = os.umask(0o177)
        try:
            self._control = await asyncio.start_unix_server(
                self._handle_control, path=str(path))
        finally:
            os.umask(old_umask)
        path.chmod(0o600)

    async def _handle_control(self, reader: asyncio.StreamReader,
                              writer: asyncio.StreamWriter) -> None:
        try:
            try:
                line = await reader.readline()
            except ValueError:
                # No newline within the StreamReader's buffer limit
                # (64 KiB by default): readline() raises rather than
                # buffering forever, but that exception would otherwise
                # escape this connection's task uncaught.
                writer.write(b'{"error": "line too long"}\n')
                return
            if not line:
                return
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                writer.write(b'{"error": "bad json"}\n')
                return
            if not isinstance(req, dict):
                # Valid JSON (e.g. a bare number, string, or list) but not
                # an object: req.get("cmd") below would otherwise raise
                # AttributeError and crash this connection's task.
                writer.write(b'{"error": "request must be a JSON object"}\n')
                return
            resp = await self._dispatch_control(req)
            writer.write(json.dumps(resp).encode() + b"\n")
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def _dispatch_control(self, req: dict) -> dict:
        cmd = req.get("cmd")
        if cmd == "status":
            recent = (self.last_ble_activity > 0 and
                      time.monotonic() - self.last_ble_activity < 30)
            return {"visible": self.visible, "device_name": announced_name(self.device_name),
                    "port": self.port, "peers": len(self.browser.peers),
                    "ble": self.ble_status,
                    "ble_scan": self.ble_scan_status,
                    "ble_activity_nearby": recent}
        if cmd in ("on", "off", "toggle"):
            if cmd == "toggle":
                visible = await self.toggle()
            else:
                visible = await self.set_visible(cmd == "on")
            return {"visible": visible}
        if cmd == "show":
            # A second start: the running window comes up, with the files.
            files = req.get("files", [])
            if self.on_show is None or not isinstance(files, list) \
                    or not all(isinstance(f, str) for f in files):
                return {"error": "there is no window to show"}
            self.on_show(files, str(req.get("token") or ""))
            return {"ok": True}
        if cmd == "look-again":
            await self.look_again()
            return {"ok": True}
        if cmd == "peers":
            self.browser.check_soon()
            return {"peers": [
                {"instance": name, "name": p.device_name, "host": p.host,
                 "port": p.port, "type": p.device_type}
                for name, p in self.browser.peers.items()]}
        if cmd == "send":
            names = req.get("files")
            wanted = req.get("peer")
            if (not isinstance(names, list) or not names
                    or not all(isinstance(f, str) for f in names)
                    or not isinstance(wanted, str)):
                return {"error": "send needs a peer and a list of files"}
            files = [Path(f) for f in names]
            missing = [str(f) for f in files if not f.is_file()]
            if missing:
                return {"error": f"no such file: {', '.join(missing)}"}
            peer = self._match_peer(wanted)
            if peer is None:
                return {"error": "peer not found; is its Quick Share screen open?"}
            try:
                await self.send_files(peer, files)
                return {"ok": True, "sent_to": peer.device_name}
            except Exception as exc:  # surfaced to CLI user
                return {"error": describe_error(exc)}
        return {"error": f"unknown command {cmd!r}"}

    def _match_peer(self, needle: str) -> Peer | None:
        needle = needle.lower()
        for name, peer in self.browser.peers.items():
            if needle in (name.lower(), peer.instance.lower(),
                          peer.endpoint_id.lower(),
                          peer.device_name.lower()):
                return peer
        # Fall back to substring match on the human name.
        for peer in self.browser.peers.values():
            if needle and needle in peer.device_name.lower():
                return peer
        return None
