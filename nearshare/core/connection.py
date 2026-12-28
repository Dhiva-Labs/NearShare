"""Nearby Connections state machine: inbound (receive) and outbound (send).

Layering, bottom to top:

1. TCP with 4-byte big-endian length-prefixed frames.
2. Plaintext phase: ConnectionRequest OfflineFrame, then raw Ukey2Message
   frames (see crypto.py), then ConnectionResponse OfflineFrames both ways.
3. Encrypted phase: every frame is a SecureMessage wrapping one
   OfflineFrame (KEEP_ALIVE / PAYLOAD_TRANSFER / DISCONNECTION).
4. Sharing layer: sharing.nearby Frames (PairedKeyEncryption,
   PairedKeyResult, Introduction, Response, Cancel) travel as BYTES
   payloads inside PAYLOAD_TRANSFER frames; actual file bytes travel as
   FILE payloads, chunked.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import mimetypes
import os
import random
import re
import shutil
import string
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from google.protobuf.message import DecodeError

from ..proto import offline_wire_formats_pb2 as ow
from ..proto import wire_format_pb2 as wf
from . import names
from . import trust as trust_mod
from .crypto import D2DCipher, HandshakeError, Ukey2Client, Ukey2Server
from .qr import QrError, QrInvitation
from .trust import RECEIVER, SENDER, TrustedDevice, TrustError, TrustStore

log = logging.getLogger("nearshare.connection")

CHUNK_SIZE = 512 * 1024
KEEP_ALIVE_INTERVAL = 10.0
KEEP_ALIVE_TIMEOUT = 30.0
# The handshake is machine-to-machine and finishes in well under a second.
# Without a deadline a peer that connects and says nothing holds one of the
# few inbound slots for as long as it likes, and eight of them lock every
# real sender out.
HANDSHAKE_TIMEOUT = 20.0
# Frames read before the cipher is established are tiny (a connection
# request, the three UKEY2 messages, a connection response). The general
# 100 MiB ceiling let an unauthenticated peer make us buffer that much per
# connection.
MAX_PLAINTEXT_FRAME = 64 * 1024
# One encrypted frame carries at most one chunk of a payload. Ours are
# 512 KiB and other implementations stay in the same range.
MAX_ENCRYPTED_FRAME = 16 * 1024 * 1024

# Sharing-layer control frames (Introduction, PairedKey*, progress/cancel)
# and text shares are small. This caps what a peer can make us hold for all
# of its unfinished BYTES payloads together: chunks may keep arriving
# without ever being marked as the last one.
MAX_SHARING_FRAME_SIZE = 8 * 1024 * 1024
# Unfinished BYTES payloads a peer may have open at once.
MAX_OPEN_BUFFERS = 64
# After the key exchange the sender says at once what it wants to send.
INTRODUCTION_TIMEOUT = 30.0
# How long the person has to answer before the sender is told no.
ANSWER_TIMEOUT = 60.0
CONNECT_TIMEOUT = 15.0
# Saying goodbye must not wait for a peer that stopped reading.
CLOSE_TIMEOUT = 3.0
# And then this long for the other side to close first.
HANGUP_TIMEOUT = 1.0
# How long a sender stays on the line after its last byte.
WRAPUP_TIMEOUT = 15.0
MAX_FILES_PER_TRANSFER = 5000
# Space left alone on the disk, so that accepting a transfer cannot fill
# it to the last byte.
DISK_RESERVE = 64 * 1024 * 1024


# ---------------------------------------------------------------- framing

# Joiners are part of ordinary words in several scripts and of emoji.
_ALLOWED_FORMAT_CHARS = "\u200c\u200d"
MAX_FILENAME_BYTES = 200         # keep well under NAME_MAX, which is 255
MAX_DEVICE_NAME_CHARS = 80
MAX_PREVIEW_CHARS = 200


def _is_unprintable(char: str) -> bool:
    """Control characters, line and paragraph separators, and invisible
    formatting such as the marks that reverse the direction of text,
    which can make "exe.jpg" out of a name that ends in ".exe"."""
    if char in _ALLOWED_FORMAT_CHARS:
        return False
    return unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp")


def clean_text(text: str, max_chars: int) -> str:
    """One printable line out of a peer-supplied string, for display."""
    text = " ".join("".join(
        " " if c.isspace() else c for c in text[:max_chars * 8]
        if c.isspace() or not _is_unprintable(c)).split())
    return text if len(text) <= max_chars else text[:max_chars - 1] + "…"


def _cut_utf8(text: str, max_bytes: int) -> str:
    """Shorten to max_bytes of UTF-8 without splitting a character."""
    return text.encode("utf-8", "ignore")[:max_bytes].decode("utf-8", "ignore")


def safe_filename(name: str, fallback: str = "received-file") -> str:
    """Reduce a peer-supplied filename to a bare, safe basename.

    The name in an IntroductionFrame is entirely attacker-controlled. Used
    as-is it is an arbitrary-file-write primitive: Path.__truediv__ with an
    absolute path ("/etc/cron.d/evil") discards the download directory
    completely, and "../" segments walk out of it. Take the final path
    component only, drop separators and unprintable characters, and refuse
    the specials "." and "..". The length limit is in bytes, as the file
    system's is, and keeps the extension.
    """
    # Cut on both separators: a Windows or Android peer may send either.
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join("_" if _is_unprintable(c) else c for c in base).strip()
    # A long run of blanks pushes the real extension out of sight.
    base = re.sub(r"\s{4,}", " ", base)
    base = base.lstrip(".").strip()  # no hidden files, no "." / ".."
    if not base:
        return fallback
    if len(base.encode("utf-8", "ignore")) > MAX_FILENAME_BYTES:
        stem, dot, ext = base.rpartition(".")
        if dot and stem and len(ext.encode("utf-8", "ignore")) <= 16:
            suffix = dot + ext
        else:
            stem, suffix = base, ""
        room = MAX_FILENAME_BYTES - len(suffix.encode("utf-8", "ignore"))
        base = _cut_utf8(stem, room).rstrip() + suffix
    return base


def describe_error(exc: BaseException) -> str:
    """What went wrong, for the person using the app."""
    if isinstance(exc, (HandshakeError, TrustError, QrError)):
        return str(exc)
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return str(exc) or "the other device stopped responding"
    if isinstance(exc, ConnectionRefusedError):
        return ("the other device refused the connection; is Quick Share "
                "still open on it?")
    if isinstance(exc, asyncio.IncompleteReadError):
        return "the connection was lost"
    if isinstance(exc, ConnectionError):
        # Ours carry a sentence; the system's carry an errno.
        return str(exc) if exc.errno is None and str(exc) else \
            "the connection was lost"
    if isinstance(exc, OSError):
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            return "there is no space left on the disk"
        if exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH,
                         errno.ENETDOWN):
            return "the other device cannot be reached on this network"
        what = exc.strerror or str(exc)
        return f"{what}: {exc.filename}" if exc.filename else what
    if isinstance(exc, (DecodeError, ValueError)):
        return "the other device sent something NearShare does not understand"
    return str(exc) or type(exc).__name__


async def read_frame(reader: asyncio.StreamReader,
                     max_len: int = MAX_ENCRYPTED_FRAME) -> bytes:
    header = await reader.readexactly(4)
    length = int.from_bytes(header, "big")
    if length > max_len:
        raise HandshakeError(f"absurd frame length {length}")
    return await reader.readexactly(length)


def write_frame(writer: asyncio.StreamWriter, data: bytes) -> None:
    writer.write(len(data).to_bytes(4, "big") + data)


def random_endpoint_id() -> str:
    return "".join(random.choices(string.ascii_uppercase + string.digits, k=4))


def enough_free_space(download_dir: Path, total_size: int) -> bool:
    """False if total_size (sum of peer-declared file sizes, entirely
    attacker-controlled) would not fit in download_dir's free space.

    Best-effort: if we can't even stat the filesystem, don't block what
    might be a perfectly legitimate transfer over it.
    """
    if total_size <= 0:
        return True
    try:
        download_dir.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(download_dir).free
    except OSError:
        return True
    return total_size <= max(0, free - DISK_RESERVE)


def announced_name(device_name: str) -> str:
    return names.shorten(device_name) or names.default_name()


def announced_filename(name: str) -> str:
    """A file's name as a phone accepts it. Google's code refuses the whole
    transfer if a name contains one of these characters, which are all
    allowed here, or is not valid UTF-8."""
    name = name.encode("utf-8", "replace").decode("utf-8")
    return re.sub(r"[:/\\\x00]", "_", name) or "file"


_HIDDEN = 0x10  # flag in the endpoint info: no name in it


def build_endpoint_info(device_name: str, device_type: int = 3) -> bytes:
    """Endpoint info blob: flags byte (device type in bits 1-3), 16 random
    bytes, then length-prefixed UTF-8 device name. device_type 3 = laptop.

    This is what every announcement and every connection request carries, so
    the limit on the name is enforced here, whatever is in the settings: a
    phone drops an endpoint info with a longer or an empty one."""
    name = announced_name(device_name).encode("utf-8")
    return bytes([device_type << 1]) + os.urandom(16) + bytes([len(name)]) + name


def parse_endpoint_info(info: bytes) -> tuple[str, int]:
    """Return (device_name, device_type) from an endpoint info blob."""
    device_type = (info[0] >> 1) & 0x07 if info else 0
    name = "Unknown device"
    if len(info) > 18 and not info[0] & _HIDDEN:
        n = info[17]
        raw = info[18:18 + n]
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError:
            decoded = None
        if decoded:
            # This name is attacker-controlled and flows straight into
            # terminal output (cli.py), the window and the names.py cache
            # with no further sanitisation downstream. Clean it here at
            # the source so a peer can't smuggle terminal escape
            # sequences, newlines or direction marks into any of them.
            cleaned = clean_text(decoded, MAX_DEVICE_NAME_CHARS)
            if cleaned:
                name = cleaned
    return name, device_type


def qr_record(info: bytes) -> bytes | None:
    """What a device that scanned a QR code adds to its endpoint info, see
    qr.py: record type 1 of those after the name. The name is left out,
    with its length, if the device is not visible to others."""
    at = 17
    if info and not info[0] & _HIDDEN:
        at += 1 + (info[17] if len(info) > 17 else 0)
    while at + 2 <= len(info):
        kind, length = info[at], info[at + 1]
        value = info[at + 2:at + 2 + length]
        if len(value) < length:
            return None
        if kind == 1:
            return value
        at += 2 + length
    return None


# ---------------------------------------------------------------- model

@dataclass
class FileOffer:
    payload_id: int
    name: str
    size: int
    mime_type: str
    dest_path: Path | None = None
    received: int = 0        # bytes of the file written so far
    handle: object = None  # open file object while receiving


@dataclass
class TransferRequest:
    """What the UI shows when a peer wants to send us something."""
    device_name: str
    pin: str
    files: list[FileOffer]
    text_preview: str | None = None
    host: str = ""  # address the connection came from
    # The trusted device that proved, in this session, that it is the
    # sender (see trust.py). Never set because of a name or an address.
    trusted: TrustedDevice | None = None
    device_type: int = 0
    # A trusted device goes by the sender's name, but there was no proof.
    unproven_name: bool = False

    @property
    def total_size(self) -> int:
        return sum(f.size for f in self.files)


@dataclass
class PairRequest:
    """Two people are about to compare a PIN, once, to trust each other's
    computers from then on."""
    device_name: str
    pin: str
    host: str = ""
    # This side started it, rather than being asked by the other.
    ours: bool = False


@dataclass
class Events:
    """Callbacks the daemon/UI layer plugs in. All optional but
    on_transfer_request must be set for inbound connections."""
    # Return True to accept, False to decline.
    on_transfer_request: Callable[[TransferRequest], Awaitable[bool]] | None = None
    on_progress: Callable[[str, int, int], None] | None = None  # device, done, total
    on_complete: Callable[[str, list[Path]], None] | None = None
    on_error: Callable[[str, str], None] | None = None
    on_text: Callable[[str, str], None] | None = None  # device, text
    # Outbound only: the PIN is known as soon as the key exchange is done,
    # which is before the receiver's human has accepted. device, pin.
    on_pin: Callable[[str, str], None] | None = None
    # The other side proved to be a trusted device. device, who. Comes
    # before on_pin when sending, and instead of on_transfer_request when
    # receiving: such a transfer is accepted without asking.
    on_trusted: Callable[[str, TrustedDevice], None] | None = None
    on_auto_accept: Callable[[TransferRequest], None] | None = None
    # Outbound only: a device with the name of a trusted one did not prove
    # to be it. device, pin. Return True to send anyway.
    on_unproven: Callable[[str, str], Awaitable[bool]] | None = None
    # Return True once the person has compared the PIN and agreed.
    on_pair_request: Callable[[PairRequest], Awaitable[bool]] | None = None
    on_paired: Callable[[TrustedDevice], None] | None = None


class _PeerStopped(ConnectionResetError):
    """The other side ended the session on purpose."""


class _NoAnswer(ConnectionResetError):
    """The connection ended before anybody had seen a question."""


class _PeerCancelled(_PeerStopped):
    """The other side cancelled the transfer itself."""


class _ConnectionBase:
    """Shared plumbing for both directions once encryption is up."""

    def __init__(self, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter, events: Events,
                 trust: TrustStore | None = None) -> None:
        self.reader = reader
        self.writer = writer
        self.events = events
        self.trust = trust
        self.trusted: TrustedDevice | None = None
        self.invitation: QrInvitation | None = None  # outbound only
        self._auth_string = b""
        self.cipher: D2DCipher | None = None
        self.peer_name = "Unknown device"
        self._closed = False

    async def _send_plain(self, frame: ow.OfflineFrame) -> None:
        write_frame(self.writer, frame.SerializeToString())
        await self.writer.drain()

    async def _send_encrypted(self, frame: ow.OfflineFrame) -> None:
        assert self.cipher is not None
        write_frame(self.writer, self.cipher.encrypt(frame.SerializeToString()))
        await self.writer.drain()

    async def _recv_encrypted(
            self, timeout: float | None = KEEP_ALIVE_TIMEOUT
            ) -> ow.OfflineFrame:
        """Read next encrypted OfflineFrame, transparently answering
        keep-alives."""
        assert self.cipher is not None
        while True:
            raw = await asyncio.wait_for(read_frame(self.reader), timeout)
            frame = ow.OfflineFrame()
            frame.ParseFromString(self.cipher.decrypt(raw))
            ftype = frame.v1.type
            if ftype == ow.V1Frame.KEEP_ALIVE:
                if not frame.v1.keep_alive.ack:
                    ka = ow.OfflineFrame()
                    ka.version = ow.OfflineFrame.V1
                    ka.v1.type = ow.V1Frame.KEEP_ALIVE
                    ka.v1.keep_alive.ack = True
                    await self._send_encrypted(ka)
                continue
            if ftype == ow.V1Frame.DISCONNECTION:
                raise _PeerStopped("the other device stopped the transfer")
            return frame

    async def _send_sharing_frame(self, sharing: wf.Frame) -> None:
        await self._send_bytes(sharing.SerializeToString())

    async def _send_bytes(self, body: bytes) -> None:
        """Sharing-layer frames ride as a BYTES payload: one data chunk
        plus an empty LAST_CHUNK marker."""
        payload_id = random.randint(1, 2**62)  # positive: Android rejects negative ids

        first = ow.OfflineFrame()
        first.version = ow.OfflineFrame.V1
        first.v1.type = ow.V1Frame.PAYLOAD_TRANSFER
        pt = first.v1.payload_transfer
        pt.packet_type = ow.PayloadTransferFrame.DATA
        pt.payload_header.id = payload_id
        pt.payload_header.type = ow.PayloadTransferFrame.PayloadHeader.BYTES
        pt.payload_header.total_size = len(body)
        pt.payload_chunk.offset = 0
        pt.payload_chunk.flags = 0
        pt.payload_chunk.body = body
        await self._send_encrypted(first)

        last = ow.OfflineFrame()
        last.CopyFrom(first)
        lpt = last.v1.payload_transfer
        lpt.payload_chunk.offset = len(body)
        lpt.payload_chunk.flags = ow.PayloadTransferFrame.PayloadChunk.LAST_CHUNK
        lpt.payload_chunk.ClearField("body")
        await self._send_encrypted(last)

    async def _send_keep_alives(self) -> None:
        """Background task: ping every KEEP_ALIVE_INTERVAL seconds."""
        try:
            while not self._closed:
                await asyncio.sleep(KEEP_ALIVE_INTERVAL)
                ka = ow.OfflineFrame()
                ka.version = ow.OfflineFrame.V1
                ka.v1.type = ow.V1Frame.KEEP_ALIVE
                ka.v1.keep_alive.ack = False
                await self._send_encrypted(ka)
        except (ConnectionError, asyncio.CancelledError):
            pass

    @staticmethod
    def _buffer_chunk(buffers: dict[int, bytearray], pt) -> bytes | None:
        """Add one BYTES chunk to its payload's buffer; the whole payload
        once its last chunk is in."""
        payload_id = pt.payload_header.id
        body = pt.payload_chunk.body
        held = sum(len(b) for b in buffers.values())
        if held + len(body) > MAX_SHARING_FRAME_SIZE:
            raise HandshakeError("sharing-layer payload too large")
        if payload_id not in buffers and len(buffers) >= MAX_OPEN_BUFFERS:
            raise HandshakeError("too many unfinished payloads")
        buffers.setdefault(payload_id, bytearray()).extend(body)
        if pt.payload_chunk.flags & ow.PayloadTransferFrame.PayloadChunk.LAST_CHUNK:
            return bytes(buffers.pop(payload_id))
        return None

    async def _recv_sharing_frame(
            self, timeout: float | None = KEEP_ALIVE_TIMEOUT) -> wf.Frame:
        return wf.Frame.FromString(await self._recv_bytes(timeout))

    async def _recv_bytes(
            self, timeout: float | None = KEEP_ALIVE_TIMEOUT) -> bytes:
        """Accumulate BYTES payload chunks until one payload is complete."""
        buffers: dict[int, bytearray] = {}
        while True:
            frame = await self._recv_encrypted(timeout)
            if frame.v1.type != ow.V1Frame.PAYLOAD_TRANSFER:
                continue
            pt = frame.v1.payload_transfer
            if pt.payload_header.type != ow.PayloadTransferFrame.PayloadHeader.BYTES:
                continue
            data = self._buffer_chunk(buffers, pt)
            if data is not None:
                return data

    async def _paired_key_step(self, role: bytes, other: bytes,
                               pair: bool = False) -> trust_mod.nt.Hello | None:
        """Exchange PairedKeyEncryption and PairedKeyResult.

        We hold no Google account certificates, so send random signed data
        and report UNABLE, like NearDrop does; phones then fall back to the
        PIN. Another NearShare may find our own addition in the frame, see
        trust.py. Returns what the other side added.
        """
        pke = wf.Frame()
        pke.version = wf.Frame.V1
        pke.v1.type = wf.V1Frame.PAIRED_KEY_ENCRYPTION
        pke.v1.paired_key_encryption.signed_data = os.urandom(72)
        pke.v1.paired_key_encryption.secret_id_hash = os.urandom(6)
        if self.invitation is not None:
            pke.v1.paired_key_encryption.qr_code_handshake_data = \
                self.invitation.sign(self._auth_string)
        ours = pke.SerializeToString()
        if self.trust is not None:
            ours = trust_mod.attach(
                ours, self.trust.hello(role, self._auth_string, pair))
        pkr = wf.Frame()
        pkr.version = wf.Frame.V1
        pkr.v1.type = wf.V1Frame.PAIRED_KEY_RESULT
        pkr.v1.paired_key_result.status = wf.PairedKeyResultFrame.UNABLE

        # The sender speaks first, in both steps.
        if role == SENDER:
            await self._send_bytes(ours)
        raw = await self._recv_bytes()
        if (wf.Frame.FromString(raw).v1.type
                != wf.V1Frame.PAIRED_KEY_ENCRYPTION):
            raise HandshakeError("expected PAIRED_KEY_ENCRYPTION")
        await (self._send_bytes(ours) if role == RECEIVER
               else self._send_sharing_frame(pkr))
        result = await self._recv_sharing_frame()
        if result.v1.type != wf.V1Frame.PAIRED_KEY_RESULT:
            raise HandshakeError("expected PAIRED_KEY_RESULT")
        if role == RECEIVER:
            await self._send_sharing_frame(pkr)

        if self.trust is None:
            return None
        try:
            hello = trust_mod.extract(raw)
        except DecodeError:
            return None  # as good as absent
        self.trusted = self.trust.recognise(hello, other, self._auth_string)
        return hello

    async def _pair(self, role: bytes, other: bytes) -> None:
        """Both people compare the PIN; then, and only then, the two sides
        exchange their long-term keys inside this session."""
        assert self.trust is not None and self.cipher is not None
        request = PairRequest(self.peer_name, self.cipher.pin,
                              self.writer.get_extra_info("peername")[0],
                              ours=role == SENDER)
        ask = self.events.on_pair_request
        if ask is None or not await self._ask_user(ask(request)):
            await self._send_bytes(trust_mod.nt.PairingAnswer(
                agreed=False).SerializeToString())
            return
        await self._send_bytes(self.trust.pairing_answer(
            role, self._auth_string).SerializeToString())
        try:
            raw = await asyncio.wait_for(self._recv_bytes(), ANSWER_TIMEOUT)
        except asyncio.TimeoutError:
            raise HandshakeError("nobody answered on the other device") from None
        device = self.trust.accept_pairing(
            trust_mod.nt.PairingAnswer.FromString(raw), other,
            self._auth_string, self.peer_name)
        if self.events.on_paired:
            self.events.on_paired(device)

    async def _ask_user(self, question: Awaitable[bool]) -> bool:
        """Wait for the human's answer, the other side hanging up, or 60s.

        Without watching the socket, a sender who gave up left the accept
        dialog on screen until the timeout, and an Accept pressed in the
        meantime went nowhere. Both early exits raise, so on_error tells
        the UI to take the dialog down.
        """
        decision = asyncio.ensure_future(question)
        gone = asyncio.ensure_future(self._peer_gone())
        try:
            done, _ = await asyncio.wait(
                {decision, gone}, timeout=ANSWER_TIMEOUT,
                return_when=asyncio.FIRST_COMPLETED)
            if decision in done:
                return bool(decision.result())
            if gone in done:
                raise ConnectionResetError("the other device cancelled")
            raise asyncio.TimeoutError(
                f"no answer within {ANSWER_TIMEOUT:.0f} seconds")
        finally:
            for task in (decision, gone):
                task.cancel()
            await asyncio.gather(decision, gone, return_exceptions=True)

    async def _peer_gone(self) -> None:
        """Return once the peer has closed its end of the connection.

        Deliberately does not read: a read cancelled between a frame's
        length and its body would desynchronise the stream for the
        payloads that follow an Accept. The reader's end-of-file flag is
        set by the transport whether or not anything is reading.
        (StreamReader.at_eof() is no use here: it also needs the buffer
        to be empty, and the peer's goodbye frame is sitting in it.)
        """
        while not (getattr(self.reader, "_eof", False)
                   or self.reader.exception() is not None):
            await asyncio.sleep(0.25)

    async def _send_cancel(self) -> None:
        """Tell the other side that the person here cancelled."""
        if self.cipher is None or self._closed:
            return
        frame = wf.Frame()
        frame.version = wf.Frame.V1
        frame.v1.type = wf.V1Frame.CANCEL
        try:
            await asyncio.wait_for(self._send_sharing_frame(frame),
                                   CLOSE_TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            pass

    async def _until_hung_up(self) -> None:
        """Throw away what is still arriving until the other side closes.

        Closing a socket that has unread data resets the connection, and
        the reset overtakes the goodbye just sent: a sender that was told
        "cancelled" would only see a broken connection.
        """
        while await self.reader.read(1024 * 1024):
            pass

    async def close(self, send_disconnect: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if send_disconnect and self.cipher is not None:
                frame = ow.OfflineFrame()
                frame.version = ow.OfflineFrame.V1
                frame.v1.type = ow.V1Frame.DISCONNECTION
                await asyncio.wait_for(self._send_encrypted(frame),
                                       CLOSE_TIMEOUT)
                await asyncio.wait_for(self._until_hung_up(), HANGUP_TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            pass
        try:
            self.writer.close()
            await asyncio.wait_for(self.writer.wait_closed(), CLOSE_TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            self.writer.transport.abort()


# ---------------------------------------------------------------- inbound

class InboundConnection(_ConnectionBase):
    """Handles one incoming sender (an Android phone sharing to us)."""

    def __init__(self, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter, events: Events,
                 device_name: str, download_dir: Path,
                 trust: TrustStore | None = None) -> None:
        super().__init__(reader, writer, events, trust)
        self.device_name = device_name
        self.download_dir = download_dir
        # Last "(n)" used per file name, so that a transfer of many files
        # with one name does not count up from 1 for each of them.
        self._copy_numbers: dict[str, int] = {}
        self._pairing = False
        self.peer_type = 0

    @property
    def host(self) -> str:
        peer = self.writer.get_extra_info("peername")
        return peer[0] if peer else ""

    async def run(self) -> None:
        keep_alive_task: asyncio.Task | None = None
        goodbye = False
        try:
            await asyncio.wait_for(self._handshake(), HANDSHAKE_TIMEOUT)
            keep_alive_task = asyncio.create_task(self._send_keep_alives())
            if self._pairing:
                await self._pair(RECEIVER, SENDER)
            else:
                await self._sharing_phase()
        except asyncio.CancelledError:
            goodbye = True
            await self._send_cancel()
            raise
        except Exception as exc:
            # Everything: malformed messages, an invalid public key, a full
            # disk. Whatever ends the session has to reach the UI, or its
            # row would wait for ever.
            log.info("inbound connection ended: %s: %s",
                     type(exc).__name__, exc)
            goodbye = isinstance(exc, OSError) and \
                not isinstance(exc, ConnectionError)
            if self.events.on_error:
                self.events.on_error(self.peer_name, describe_error(exc))
        finally:
            if keep_alive_task:
                keep_alive_task.cancel()
            await self.close(send_disconnect=goodbye)

    async def _handshake(self) -> None:
        # 1. Plaintext connection request tells us who is knocking.
        raw = await read_frame(self.reader, MAX_PLAINTEXT_FRAME)
        frame = ow.OfflineFrame()
        frame.ParseFromString(raw)
        if frame.v1.type != ow.V1Frame.CONNECTION_REQUEST:
            raise HandshakeError("expected CONNECTION_REQUEST")
        self.peer_name, self.peer_type = parse_endpoint_info(
            frame.v1.connection_request.endpoint_info)
        # 2. UKEY2: client init -> server init -> client finish.
        server = Ukey2Server()
        m1 = await read_frame(self.reader, MAX_PLAINTEXT_FRAME)
        m2 = server.handle_client_init(m1)
        write_frame(self.writer, m2)
        await self.writer.drain()
        m3 = await read_frame(self.reader, MAX_PLAINTEXT_FRAME)
        keys = server.handle_client_finish(m3)
        self._auth_string = keys.auth_string
        self.cipher = D2DCipher(keys)

        # 3. Plaintext connection responses cross both ways.
        resp = ow.OfflineFrame()
        resp.version = ow.OfflineFrame.V1
        resp.v1.type = ow.V1Frame.CONNECTION_RESPONSE
        resp.v1.connection_response.status = 0
        resp.v1.connection_response.response = ow.ConnectionResponseFrame.ACCEPT
        resp.v1.connection_response.os_info.type = ow.OsInfo.LINUX
        await self._send_plain(resp)
        peer_resp = ow.OfflineFrame()
        peer_resp.ParseFromString(
            await read_frame(self.reader, MAX_PLAINTEXT_FRAME))
        if (peer_resp.v1.type != ow.V1Frame.CONNECTION_RESPONSE or
                peer_resp.v1.connection_response.response !=
                ow.ConnectionResponseFrame.ACCEPT):
            raise HandshakeError("peer rejected connection")

        # 4. Paired keys: nothing for phones, proof for trusted devices.
        hello = await self._paired_key_step(RECEIVER, SENDER)
        self._pairing = hello is not None and hello.pair

    async def _sharing_phase(self) -> None:
        try:
            intro = await asyncio.wait_for(self._recv_sharing_frame(),
                                           INTRODUCTION_TIMEOUT)
        except asyncio.TimeoutError:
            raise HandshakeError("the sender never said what to send") from None
        if intro.v1.type != wf.V1Frame.INTRODUCTION:
            raise HandshakeError("expected INTRODUCTION")

        # Sanitise at the edge: the name is shown in the accept dialog and
        # used for the destination, so the user must be shown exactly the
        # name that will be written, never a crafted path. Sizes are
        # peer-declared too; clamp negatives to 0 so a crafted negative
        # size can't be used to offset a huge one elsewhere in the same
        # Introduction and slip an oversized transfer past the disk-space
        # check below (each file's writes are separately capped at its
        # own clamped size regardless, but the aggregate check should not
        # be foolable either).
        offers = [FileOffer(payload_id=fm.payload_id,
                            name=safe_filename(fm.name),
                            size=max(fm.size, 0), mime_type=fm.mime_type)
                  for fm in intro.v1.introduction.file_metadata]
        texts = list(intro.v1.introduction.text_metadata)
        # Only payload ids declared as text in the introduction are text
        # shares; any other BYTES payload during transfer is a sharing-layer
        # control frame (progress, cancel) and must NOT reach the user.
        text_ids = {tm.payload_id for tm in texts}
        request = TransferRequest(
            device_name=self.peer_name,
            pin=self.cipher.pin,
            files=offers,
            text_preview=(clean_text(texts[0].text_title, MAX_PREVIEW_CHARS)
                          if texts else None) or None,
            host=self.host,
            trusted=self.trusted,
            device_type=self.peer_type,
            unproven_name=(self.trust is not None and self.trusted is None and
                           self.trust.claimed_by(self.peer_name) is not None),
        )

        # A hostile peer can declare any total size it likes (there is no
        # upper bound in the protocol); a petabyte claim would otherwise
        # only be caught once the disk actually filled up mid-transfer.
        # Refuse before ever bothering the human with an accept dialog.
        status = wf.ConnectionResponseFrame.REJECT
        if not offers and not texts:
            # Wi-Fi credentials, apps or streams: nothing we could save.
            log.info("declined transfer from %s: nothing in it NearShare "
                     "can receive", self.peer_name)
            status = wf.ConnectionResponseFrame.UNSUPPORTED_ATTACHMENT_TYPE
            accepted = False
        elif (len(offers) > MAX_FILES_PER_TRANSFER
              or len(texts) > MAX_OPEN_BUFFERS
              or len({f.payload_id for f in offers} | text_ids)
              != len(offers) + len(texts)):
            log.warning("declined transfer from %s: malformed list of "
                        "contents", self.peer_name)
            accepted = False
        elif not enough_free_space(self.download_dir, request.total_size):
            log.warning("declined transfer from %s: declared size %d "
                       "exceeds free space", self.peer_name,
                       request.total_size)
            accepted = False
        else:
            # (A trusted device never gets here as a question: the service
            # answers for the person, see NearShareService._guard_request.)
            # The sender's phone shows a spinner while we decide; give the
            # human 60s before declining, so the peer isn't left hanging
            # forever if the dialog goes unnoticed.
            accepted = False
            if self.events.on_transfer_request:
                try:
                    accepted = await self._ask_user(
                        self.events.on_transfer_request(request))
                except asyncio.TimeoutError as exc:
                    # Still answer with a proper REJECT below, but let the
                    # UI know so it can take its dialog down.
                    accepted = False
                    status = wf.ConnectionResponseFrame.TIMED_OUT
                    if self.events.on_error:
                        self.events.on_error(self.peer_name, str(exc))

        resp = wf.Frame()
        resp.version = wf.Frame.V1
        resp.v1.type = wf.V1Frame.RESPONSE
        resp.v1.connection_response.status = (
            wf.ConnectionResponseFrame.ACCEPT if accepted else status)
        await self._send_sharing_frame(resp)
        if not accepted:
            return

        # The sender told us its real user-set name. Remember it, now that
        # the person here has accepted it, so that discovery can label the
        # device even while its advertisements hide the name.
        if self.host:
            names.remember(self.host, self.peer_name)
        await self._receive_payloads(request, text_ids=text_ids)

    def _open_dest(self, offer: FileOffer) -> None:
        self.download_dir.mkdir(parents=True, exist_ok=True)
        download_dir = self.download_dir.resolve()
        dest = download_dir / safe_filename(offer.name)
        stem, suffix = dest.stem, dest.suffix
        counter = self._copy_numbers.get(dest.name, 0)
        while True:
            if counter:
                dest = download_dir / f"{stem} ({counter}){suffix}"
            # Defence in depth: even with a sanitised name, never open a
            # path that escaped the download directory.
            if dest.parent.resolve() != download_dir:
                raise ValueError(f"refusing to write outside {download_dir}")
            try:
                # O_EXCL|O_NOFOLLOW: create it ourselves and never follow a
                # symlink planted in the download directory.
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                             os.O_NOFOLLOW, 0o600)
                break
            except FileExistsError:
                counter += 1
        self._copy_numbers[f"{stem}{suffix}"] = counter
        offer.dest_path = dest
        offer.handle = os.fdopen(fd, "wb")

    async def _receive_payloads(self, request: TransferRequest,
                                text_ids: set[int]) -> None:
        by_payload = {f.payload_id: f for f in request.files}
        byte_buffers: dict[int, bytearray] = {}
        total = request.total_size
        done = 0
        pending_files = set(by_payload)
        pending_texts = set(text_ids)

        try:
            while pending_files or pending_texts:
                frame = await self._recv_encrypted()
                if frame.v1.type != ow.V1Frame.PAYLOAD_TRANSFER:
                    continue
                pt = frame.v1.payload_transfer
                header, chunk = pt.payload_header, pt.payload_chunk
                is_last = bool(chunk.flags &
                               ow.PayloadTransferFrame.PayloadChunk.LAST_CHUNK)

                if header.type == ow.PayloadTransferFrame.PayloadHeader.FILE:
                    offer = by_payload.get(header.id)
                    if offer is None or header.id not in pending_files:
                        continue  # unknown or already-completed payload
                    if offer.handle is None:
                        self._open_dest(offer)
                    if chunk.body:
                        # offset and declared size are both peer-controlled.
                        # A huge offset with a tiny body is a sparse-file
                        # attack (a few bytes on the wire, an
                        # apparently-huge file on disk); writing past the
                        # size the human was actually shown in the accept
                        # dialog is the same disk-exhaustion primitive the
                        # up-front free-space check exists to stop, just
                        # arriving one payload at a time instead of via an
                        # inflated total. Refuse either.
                        end = chunk.offset + len(chunk.body)
                        if chunk.offset < 0 or end > offer.size:
                            raise HandshakeError(
                                f"payload {header.id}: chunk [{chunk.offset}:"
                                f"{end}) exceeds declared size {offer.size}")
                        # Chunks arrive in order per payload. A repeated one
                        # is written over itself; one that skips ahead would
                        # leave a hole nobody was told about.
                        if chunk.offset > offer.received:
                            raise HandshakeError(
                                f"{offer.name} arrived out of order")
                        if chunk.offset != offer.handle.tell():
                            offer.handle.seek(chunk.offset)
                        offer.handle.write(chunk.body)
                        offer.received = max(offer.received, end)
                        done = sum(f.received for f in request.files)
                        if self.events.on_progress:
                            self.events.on_progress(self.peer_name, done,
                                                    total)
                    if is_last:
                        expected = (header.total_size
                                    if header.HasField("total_size")
                                    else offer.size)
                        if offer.received not in (offer.size, expected):
                            # Never report half a file as received.
                            raise HandshakeError(
                                f"{offer.name} arrived incomplete")
                        offer.handle.close()
                        offer.handle = None
                        pending_files.discard(header.id)
                elif header.type == ow.PayloadTransferFrame.PayloadHeader.BYTES:
                    data = self._buffer_chunk(byte_buffers, pt)
                    if data is None:
                        continue
                    if header.id in text_ids:
                        self._deliver_text(data)
                        pending_texts.discard(header.id)
                    elif self._is_cancel_frame(data):
                        raise _PeerCancelled("the sender cancelled")
                    # Any other BYTES payload is a control frame
                    # (progress updates etc.) — consumed silently.
        except BaseException:
            self._discard_partials(request)
            raise

        if self.events.on_complete:
            self.events.on_complete(
                self.peer_name,
                [f.dest_path for f in request.files if f.dest_path])

    @staticmethod
    def _is_cancel_frame(data: bytes) -> bool:
        try:
            sharing = wf.Frame()
            sharing.ParseFromString(data)
            return sharing.v1.type == wf.V1Frame.CANCEL
        except Exception:
            return False

    def _discard_partials(self, request: TransferRequest) -> None:
        """Close and delete files whose payloads never completed."""
        for offer in request.files:
            if offer.handle is not None:
                try:
                    offer.handle.close()
                except OSError:
                    pass  # e.g. the last buffered bytes on a full disk
                offer.handle = None
                if offer.dest_path is not None:
                    offer.dest_path.unlink(missing_ok=True)
                    offer.dest_path = None

    def _deliver_text(self, data: bytes) -> None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return
        if self.events.on_text:
            self.events.on_text(self.peer_name, text)


# ---------------------------------------------------------------- outbound

_DECLINED = {
    wf.ConnectionResponseFrame.NOT_ENOUGH_SPACE:
        "the other device does not have enough free space",
    wf.ConnectionResponseFrame.UNSUPPORTED_ATTACHMENT_TYPE:
        "the other device cannot receive this kind of file",
    wf.ConnectionResponseFrame.TIMED_OUT:
        "nobody answered on the other device",
}


class OutboundConnection(_ConnectionBase):
    """Sends files to a discovered peer (Android phone, or another
    machine running a Nearby Share receiver)."""

    def __init__(self, host: str, port: int, events: Events,
                 device_name: str, files: list[Path],
                 endpoint_id: str | None = None,
                 peer_name: str | None = None,
                 trust: TrustStore | None = None, pair: bool = False,
                 invitation: QrInvitation | None = None) -> None:
        # reader/writer attached in run() after connecting
        self.host = host
        self.port = port
        self.device_name = device_name
        self.files = [Path(f) for f in files]
        self.endpoint_id = endpoint_id or random_endpoint_id()
        self._events = events
        self._trust = trust
        self._invitation = invitation  # the QR code the receiver scanned
        self._pairing = pair  # exchange keys instead of sending files
        self._peer_name = peer_name  # from mDNS discovery, if known
        self.peer_name = peer_name or "Unknown device"
        self._all_written = False
        self.pin: str | None = None

    async def run(self) -> None:
        if self._peer_name:
            self.peer_name = self._peer_name
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                CONNECT_TIMEOUT)
        except (OSError, asyncio.TimeoutError) as exc:
            if self._events.on_error:
                self._events.on_error(self.peer_name, describe_error(exc))
            raise
        super().__init__(reader, writer, self._events, self._trust)
        self.invitation = self._invitation
        if self._peer_name:
            self.peer_name = self._peer_name
        keep_alive_task: asyncio.Task | None = None
        try:
            try:
                await asyncio.wait_for(self._handshake(), HANDSHAKE_TIMEOUT)
            except (ConnectionError, asyncio.IncompleteReadError,
                    asyncio.TimeoutError) as exc:
                log.info("no answer: %s: %s", type(exc).__name__, exc)
                raise _NoAnswer(
                    "the other device did not answer. On a phone, close its "
                    "own share screen, open Quick Share to receive, and check "
                    "that it is on this Wi-Fi") from exc
            keep_alive_task = asyncio.create_task(self._send_keep_alives())
            if self._pairing:
                await self._pair(SENDER, RECEIVER)
                return
            await self._check_identity()
            await self._share()
            if self.events.on_complete:
                self.events.on_complete(self.peer_name, self.files)
        except asyncio.CancelledError:
            await self._send_cancel()
            raise
        except Exception as exc:
            log.info("outbound connection failed: %s: %s",
                     type(exc).__name__, exc)
            if self.events.on_error:
                self.events.on_error(self.peer_name, describe_error(exc))
            raise
        finally:
            if keep_alive_task:
                keep_alive_task.cancel()
            await self.close()

    async def _handshake(self) -> None:
        req = ow.OfflineFrame()
        req.version = ow.OfflineFrame.V1
        req.v1.type = ow.V1Frame.CONNECTION_REQUEST
        cr = req.v1.connection_request
        cr.endpoint_id = self.endpoint_id
        cr.endpoint_name = announced_name(self.device_name)
        cr.endpoint_info = build_endpoint_info(self.device_name)
        cr.mediums.append(ow.ConnectionRequestFrame.WIFI_LAN)
        await self._send_plain(req)

        client = Ukey2Client()
        write_frame(self.writer, client.client_init())
        await self.writer.drain()
        m2 = await read_frame(self.reader, MAX_PLAINTEXT_FRAME)
        m3, keys = client.handle_server_init(m2)
        write_frame(self.writer, m3)
        await self.writer.drain()
        self.cipher = D2DCipher(keys)
        self.pin = keys.pin
        self._auth_string = keys.auth_string

        resp = ow.OfflineFrame()
        resp.version = ow.OfflineFrame.V1
        resp.v1.type = ow.V1Frame.CONNECTION_RESPONSE
        resp.v1.connection_response.status = 0
        resp.v1.connection_response.response = ow.ConnectionResponseFrame.ACCEPT
        resp.v1.connection_response.os_info.type = ow.OsInfo.LINUX
        await self._send_plain(resp)
        peer_resp = ow.OfflineFrame()
        peer_resp.ParseFromString(
            await read_frame(self.reader, MAX_PLAINTEXT_FRAME))
        if (peer_resp.v1.type != ow.V1Frame.CONNECTION_RESPONSE or
                peer_resp.v1.connection_response.response !=
                ow.ConnectionResponseFrame.ACCEPT):
            raise HandshakeError("peer rejected connection")

        hello = await self._paired_key_step(SENDER, RECEIVER, self._pairing)
        if self._pairing and hello is None:
            raise HandshakeError(
                "only another computer with NearShare 1.2 or later can be "
                "trusted")

    async def _check_identity(self) -> None:
        """Before anything about the files is said: is this who the person
        thinks it is?"""
        if self.invitation is not None:
            # Somebody else may have answered while we were connecting.
            self.invitation.check_single()
        if self.trusted is not None:
            if self.events.on_trusted:
                self.events.on_trusted(self.peer_name, self.trusted)
        elif (self.trust is not None
              and self.trust.claimed_by(self.peer_name) is not None):
            ask = self.events.on_unproven
            if ask is None or not await self._ask_user(
                    ask(self.peer_name, self.pin)):
                raise HandshakeError(
                    "this device has the name of one you trust, but did not "
                    "prove to be it; nothing was sent")
        if self.events.on_pin:
            self.events.on_pin(self.peer_name, self.pin)

    async def _share(self) -> None:
        intro = wf.Frame()
        intro.version = wf.Frame.V1
        intro.v1.type = wf.V1Frame.INTRODUCTION
        payload_ids: list[tuple[Path, int, int]] = []
        for path in self.files:
            payload_id = random.randint(1, 2**62)  # positive: Android rejects negative ids
            size = path.stat().st_size
            payload_ids.append((path, payload_id, size))
            fm = intro.v1.introduction.file_metadata.add()
            fm.name = announced_filename(path.name)
            fm.payload_id = payload_id
            fm.size = size
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            fm.mime_type = mime
            fm.type = self._file_type(mime)
        await self._send_sharing_frame(intro)

        # Receiver's human taps accept (they verify our self.pin on screen).
        try:
            resp = await self._recv_sharing_frame()
        except _PeerStopped:
            raise _NoAnswer("the other device ended the connection before "
                            "anybody answered") from None
        if resp.v1.type != wf.V1Frame.RESPONSE:
            raise HandshakeError("expected RESPONSE")
        if (resp.v1.connection_response.status !=
                wf.ConnectionResponseFrame.ACCEPT):
            raise HandshakeError(_DECLINED.get(
                resp.v1.connection_response.status,
                "the other device declined the transfer"))

        # Listen while sending: the receiver can stop part-way, and until
        # now that only showed as a broken connection.
        sending = asyncio.ensure_future(self._send_payloads(payload_ids))
        listening = asyncio.ensure_future(self._until_receiver_stops())
        try:
            await asyncio.wait({sending, listening},
                               return_when=asyncio.FIRST_COMPLETED)
            if sending.done():
                sending.result()
            elif not self._all_written:
                listening.result()  # raises why the session ended
            # Linger after the last chunk instead of hanging up at once.
            # Some Android builds mark an incoming transfer FAILED if the
            # sender disconnects the instant the final chunk is written:
            # the receiver is still flushing and verifying. Stay until it
            # disconnects (normal) or a quiet timeout passes.
            await asyncio.wait({listening}, timeout=WRAPUP_TIMEOUT)
            if listening.done() and isinstance(listening.exception(),
                                               _PeerCancelled):
                listening.result()
        finally:
            for task in (sending, listening):
                task.cancel()
            await asyncio.gather(sending, listening, return_exceptions=True)

    async def _send_payloads(
            self, payload_ids: list[tuple[Path, int, int]]) -> None:
        total = sum(size for _path, _id, size in payload_ids)
        done = 0
        for path, payload_id, size in payload_ids:
            done = await self._send_file(
                path, payload_id, size, done, total,
                final=payload_id == payload_ids[-1][1])

    async def _until_receiver_stops(self) -> None:
        """Answer keep-alives until the receiver cancels or hangs up.

        No timeout: a receiver need not say anything while it receives.
        """
        while True:
            frame = await self._recv_sharing_frame(timeout=None)
            if frame.v1.type == wf.V1Frame.CANCEL:
                raise _PeerCancelled("the other device cancelled the transfer")

    @staticmethod
    def _file_type(mime: str) -> int:
        if mime.startswith("image/"):
            return wf.FileMetadata.IMAGE
        if mime.startswith("video/"):
            return wf.FileMetadata.VIDEO
        if mime.startswith("audio/"):
            return wf.FileMetadata.AUDIO
        if mime == "application/vnd.android.package-archive":
            return wf.FileMetadata.ANDROID_APP
        return wf.FileMetadata.UNKNOWN

    async def _send_file(self, path: Path, payload_id: int, size: int,
                         done: int, total: int, final: bool) -> int:
        """Send one file, exactly as long as the introduction said: a
        receiver refuses more, and less would arrive as a broken file."""
        offset = 0
        with open(path, "rb") as fh:
            while offset < size:
                chunk = fh.read(min(CHUNK_SIZE, size - offset))
                if not chunk:
                    raise HandshakeError(
                        f"{path.name} changed while it was being sent")
                frame = self._file_chunk_frame(payload_id, size, offset,
                                               chunk, path.name, last=False)
                await self._send_encrypted(frame)
                offset += len(chunk)
                done += len(chunk)
                if self.events.on_progress:
                    self.events.on_progress(self.peer_name, done, total)
        last = self._file_chunk_frame(payload_id, size, offset, b"",
                                      path.name, last=True)
        # Set before the write: the receiver may have everything, and hang
        # up, before this task runs again.
        self._all_written = final
        await self._send_encrypted(last)
        return done

    @staticmethod
    def _file_chunk_frame(payload_id: int, size: int, offset: int,
                          body: bytes, name: str, last: bool) -> ow.OfflineFrame:
        frame = ow.OfflineFrame()
        frame.version = ow.OfflineFrame.V1
        frame.v1.type = ow.V1Frame.PAYLOAD_TRANSFER
        pt = frame.v1.payload_transfer
        pt.packet_type = ow.PayloadTransferFrame.DATA
        pt.payload_header.id = payload_id
        pt.payload_header.type = ow.PayloadTransferFrame.PayloadHeader.FILE
        pt.payload_header.total_size = size
        pt.payload_header.file_name = announced_filename(name)
        pt.payload_chunk.offset = offset
        pt.payload_chunk.flags = (
            ow.PayloadTransferFrame.PayloadChunk.LAST_CHUNK if last else 0)
        if body:
            pt.payload_chunk.body = body
        return frame
