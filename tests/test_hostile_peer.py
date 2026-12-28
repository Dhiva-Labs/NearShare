"""A stranger on the same network against the real receive service, and a
few honest peers that go wrong half-way.

Every test talks to a NearShareService over 127.0.0.1, with hand-made
frames where the real sender would never produce them.

Run:  .venv/bin/python -m tests.test_hostile_peer
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

import nearshare.core.connection as connection
import nearshare.core.service as service_mod
from nearshare.core import names
from nearshare.core.connection import (Events, OutboundConnection,
                                       build_endpoint_info, clean_text,
                                       describe_error, parse_endpoint_info,
                                       safe_filename, write_frame)
from nearshare.core.crypto import HandshakeError, Ukey2Client
from nearshare.core.mdns import Peer
from nearshare.core.service import NearShareService
from nearshare.proto import (offline_wire_formats_pb2 as ow, securemessage_pb2,
                             ukey_pb2, wire_format_pb2 as wf)
from tests.test_payload_routing import FakeSender


class Receiver:
    """A running service that records everything the UI would be told."""

    def __init__(self, answer=True, per_session: bool = False) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="ns-hostile-"))
        os.environ["XDG_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="ns-run-")
        self.answer = answer
        self.asked: list = []
        self.completed: list = []
        self.errors: list = []
        self.texts: list = []
        self.service = NearShareService(
            device_name="target", download_dir=self.dir / "in",
            events=self.events(""))
        self.service.accept_while_hidden = True
        if per_session:
            self.service.events_for = self.events

    def events(self, session: str) -> Events:
        tag = (session,) if session else ()

        async def ask(request):
            self.asked.append((*tag, request) if tag else request)
            answer = self.answer
            return await answer(request) if callable(answer) else answer

        return Events(
            on_transfer_request=ask,
            on_complete=lambda dev, p: self.completed.append((*tag, dev, p)),
            on_error=lambda dev, e: self.errors.append((*tag, dev, e)),
            on_text=lambda dev, t: self.texts.append((*tag, dev, t)))

    async def __aenter__(self) -> "Receiver":
        await self.service.start(visible=False)
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.service.stop()

    def files(self) -> list[str]:
        folder = self.dir / "in"
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []

    async def raw(self, source: str = "127.0.0.1"):
        return await asyncio.open_connection(
            "127.0.0.1", self.service.port, local_addr=(source, 0))

    async def sender(self, name: str = "stranger",
                     source: str = "127.0.0.1") -> FakeSender:
        sender = FakeSender(*await self.raw(source))
        await sender.handshake(name)
        return sender

    async def idle(self) -> None:
        """Wait until no connection is being handled any more."""
        for _ in range(100):
            if not self.service._inbound_count:
                return
            await asyncio.sleep(0.05)
        raise AssertionError("a connection is still being handled")


def introduction(files=(), texts=()) -> wf.Frame:
    intro = wf.Frame()
    intro.version = wf.Frame.V1
    intro.v1.type = wf.V1Frame.INTRODUCTION
    for name, payload_id, size in files:
        intro.v1.introduction.file_metadata.add(
            name=name, payload_id=payload_id, size=size,
            mime_type="application/octet-stream")
    for title, payload_id in texts:
        intro.v1.introduction.text_metadata.add(
            text_title=title, payload_id=payload_id, size=1)
    return intro


async def offer(sender: FakeSender, **kw) -> int:
    """Send an introduction; the status the receiver answers with."""
    await sender.send_sharing_frame(introduction(**kw))
    reply = await sender.recv_sharing_frame()
    assert reply.v1.type == wf.V1Frame.RESPONSE
    return reply.v1.connection_response.status


def bytes_frame(payload_id: int, body: bytes) -> ow.OfflineFrame:
    frame = ow.OfflineFrame(version=ow.OfflineFrame.V1)
    frame.v1.type = ow.V1Frame.PAYLOAD_TRANSFER
    pt = frame.v1.payload_transfer
    pt.packet_type = ow.PayloadTransferFrame.DATA
    pt.payload_header.id = payload_id
    pt.payload_header.type = ow.PayloadTransferFrame.PayloadHeader.BYTES
    pt.payload_chunk.body = body
    return frame


ACCEPT = wf.ConnectionResponseFrame.ACCEPT
REJECT = wf.ConnectionResponseFrame.REJECT


# ------------------------------------------------------------------ names

def test_names() -> None:
    # U+202E shows what follows it backwards: "holidaygpj.exe" would look
    # like "holidayexe.jpg".
    assert "\u202e" not in safe_filename("holiday\u202egpj.exe")
    assert safe_filename("a\u2028b\u0085c\u200b.txt") == "a_b_c_.txt"
    assert safe_filename("report.pdf" + " " * 150 + ".exe") == "report.pdf .exe"
    # Joiners belong to ordinary words and emoji.
    for good in ("ශ්‍රී ලංකා.jpg", "👩‍👧.png", "விடுமுறை புகைப்படம்.jpg", "a  b.txt"):
        assert safe_filename(good) == good, good
    # The limit is the file system's, in bytes, and the extension stays.
    long = safe_filename("விடுமுறை" * 40 + ".jpeg")
    assert len(long.encode()) <= 200 and long.endswith(".jpeg"), long
    (Path(tempfile.mkdtemp()) / long).write_bytes(b"")
    assert len(safe_filename("x." + "y" * 400).encode()) <= 200

    # Our own announcements are shorter; a stranger's need not be.
    raw = ("Mum\u202e\x1b[31m\n phone" + "é" * 110).encode()
    name, _ = parse_endpoint_info(bytes(17) + bytes([len(raw)]) + raw)
    assert name.startswith("Mum[31m phoneé") and len(name) == 80, name
    assert clean_text("a\tb\n\nc", 80) == "a b c"
    print("names: no direction marks, no escapes, limited in bytes")


# ---------------------------------------------------------- malformed input

async def test_garbage_at_every_stage() -> None:
    loop_errors: list = []
    asyncio.get_running_loop().set_exception_handler(
        lambda _loop, context: loop_errors.append(context))
    request = ow.OfflineFrame(version=ow.OfflineFrame.V1)
    request.v1.type = ow.V1Frame.CONNECTION_REQUEST
    request.v1.connection_request.endpoint_info = build_endpoint_info("x")
    request = request.SerializeToString()

    # A key that is not a point on the curve, properly committed to.
    client = Ukey2Client()
    key = securemessage_pb2.GenericPublicKey(type=securemessage_pb2.EC_P256)
    key.ec_p256_public_key.x = b"\x01"
    key.ec_p256_public_key.y = b"\x01"
    finish = ukey_pb2.Ukey2Message(
        message_type=ukey_pb2.Ukey2Message.CLIENT_FINISH,
        message_data=ukey_pb2.Ukey2ClientFinished(
            public_key=key.SerializeToString()).SerializeToString())
    client._m3 = finish.SerializeToString()

    async with Receiver() as target:
        for frames in ([b"\xff" * 40], [b""], [request, b"\xff" * 40],
                       [request, b""], [request, client.client_init(), b"\xff"],
                       [request, client._m1, client._m3]):
            reader, writer = await target.raw()
            for frame in frames:
                write_frame(writer, frame)
            await writer.drain()
            while await asyncio.wait_for(reader.read(4096), 5):
                pass
            writer.close()
        # After the key exchange: junk instead of an encrypted frame, and
        # a well encrypted frame full of junk.
        sender = await target.sender()
        write_frame(sender.writer, b"\xff" * 100)
        await target.idle()
        sender = await target.sender()
        write_frame(sender.writer, sender.cipher.encrypt(b"\xff" * 100))
        await target.idle()
        assert not target.asked
        assert len(target.errors) == 8, target.errors
        # Still working.
        assert await offer(await target.sender(), files=[("a", 1, 0)]) == ACCEPT
    await asyncio.sleep(0)
    asyncio.get_running_loop().set_exception_handler(None)
    assert not loop_errors, loop_errors
    print("garbage at every stage: connection dropped, service unharmed")


# --------------------------------------------------------------- resources

async def test_memory_before_the_answer() -> None:
    """Nobody has accepted anything yet, so nothing may pile up."""
    async with Receiver() as target:
        sender = await target.sender()
        sent, chunk = 0, b"A" * (512 * 1024)
        try:
            while sent < 64 * 1024 * 1024:
                # A new payload each time: the limit is for all together.
                await sender.send_encrypted(bytes_frame(sent + 1, chunk))
                sent += len(chunk)
                await asyncio.sleep(0)
        except OSError:
            pass
        assert sent < 32 * 1024 * 1024, f"receiver took {sent} bytes"
        await target.idle()

        sender = await target.sender()
        try:
            for i in range(20000):
                await sender.send_encrypted(bytes_frame(i + 1, b""))
        except OSError:
            pass
        await target.idle()
        assert "unfinished" in target.errors[-1][1], target.errors

        # One frame that announces more than any chunk needs.
        sender = await target.sender()
        sender.writer.write((90 * 1024 * 1024).to_bytes(4, "big"))
        await target.idle()
    print("memory: unfinished payloads are limited before anyone accepts")


async def test_nothing_offered() -> None:
    """Handshake, then keep-alives for ever: each such connection used to
    hold one of the few slots for as long as the peer liked."""
    with mock.patch.object(connection, "INTRODUCTION_TIMEOUT", 0.5):
        async with Receiver() as target:
            sender = await target.sender()
            alive = ow.OfflineFrame(version=ow.OfflineFrame.V1)
            alive.v1.type = ow.V1Frame.KEEP_ALIVE
            alive.v1.keep_alive.ack = True
            try:
                for _ in range(100):
                    await sender.send_encrypted(alive)
                    await asyncio.sleep(0.05)
                raise AssertionError("still connected after 5 seconds")
            except OSError:
                pass
            await target.idle()
    print("no introduction: dropped at the deadline despite keep-alives")


async def test_one_address_cannot_take_every_slot() -> None:
    async with Receiver() as target:
        held = [await target.raw("127.0.0.2") for _ in range(
            service_mod.MAX_CONCURRENT_INBOUND)]
        await asyncio.sleep(0.2)
        assert (target.service._inbound_count
                == service_mod.MAX_INBOUND_PER_HOST)
        assert await offer(await target.sender(source="127.0.0.3"),
                           files=[("a", 1, 0)]) == ACCEPT
        for _reader, writer in held:
            writer.close()
    print("connection slots: one address gets a few, others still get in")


async def test_hidden_is_unreachable() -> None:
    async with Receiver() as target:
        target.service.accept_while_hidden = False
        reader, writer = await target.raw()
        assert await asyncio.wait_for(reader.read(1), 5) == b""
        writer.close()
        assert not target.asked and not target.errors
        await target.service.set_visible(True)
        assert await offer(await target.sender(), files=[("a", 1, 0)]) == ACCEPT
    print("hidden: a device that still knows the port is refused")


# ----------------------------------------------------- wearing someone down

async def test_repeated_requests_stop_asking() -> None:
    async with Receiver(answer=False) as target:
        for _ in range(service_mod.MAX_REFUSALS + 4):
            assert await offer(await target.sender(), files=[("a", 1, 0)]) == REJECT
            await target.idle()
        assert len(target.asked) == service_mod.MAX_REFUSALS, len(target.asked)
        # Someone else is still asked about, and the pause ends.
        await offer(await target.sender(source="127.0.0.9"), files=[("a", 1, 0)])
        assert len(target.asked) == service_mod.MAX_REFUSALS + 1
        await target.idle()
        with mock.patch.object(service_mod, "REFUSAL_WINDOW", 0.0):
            target.answer = True
            assert await offer(await target.sender(), files=[("a", 1, 0)]) == ACCEPT
        await target.idle()
        assert "127.0.0.1" not in target.service._refusals
    print("repeated requests: declined without asking after a few refusals")


async def test_one_question_at_a_time() -> None:
    release = asyncio.Event()

    async def slow(_request) -> bool:
        await release.wait()
        return True

    async with Receiver(answer=slow) as target:
        first = await target.sender()
        await first.send_sharing_frame(introduction(files=[("a", 1, 0)]))
        while not target.asked:
            await asyncio.sleep(0.01)
        assert await offer(await target.sender(), files=[("b", 1, 0)]) == REJECT
        # From many addresses: still only a handful of dialogs.
        others = []
        for i in range(5):
            others.append(await target.sender(source=f"127.0.0.{20 + i}"))
            await others[-1].send_sharing_frame(introduction(files=[("c", 1, 0)]))
        await asyncio.sleep(0.3)
        assert len(target.asked) == service_mod.MAX_PENDING_REQUESTS
        release.set()
        reply = await first.recv_sharing_frame()
        assert reply.v1.connection_response.status == ACCEPT
    print("questions: one per address, a handful in total")


# --------------------------------------------------------------- contents

async def test_introductions_that_make_no_sense() -> None:
    async with Receiver() as target:
        assert await offer(await target.sender()) == \
            wf.ConnectionResponseFrame.UNSUPPORTED_ATTACHMENT_TYPE
        assert await offer(await target.sender(source="127.0.0.2"),
                           files=[("a", 7, 1), ("b", 7, 1)]) == REJECT
        assert await offer(
            await target.sender(source="127.0.0.3"), files=[
                ("x", i + 1, 0)
                for i in range(connection.MAX_FILES_PER_TRANSFER + 1)]) == REJECT
        assert not target.asked, "the person was asked about nonsense"
        await offer(await target.sender(source="127.0.0.4"),
                    texts=[("\x1b[2J" + "long " * 5000, 5)])
        preview = target.asked[0].text_preview
        assert len(preview) <= 200 and "\x1b" not in preview, preview
        assert target.asked[0].host == "127.0.0.4"
    print("introductions: empty, ambiguous and oversized ones are declined")


async def test_incomplete_files_are_not_reported() -> None:
    async with Receiver() as target:
        cases = {
            "short": [(0, b"12345", True)],
            "hole": [(0, b"12", False), (6, b"7890", True)],
        }
        for i, (name, chunks) in enumerate(cases.items()):
            sender = await target.sender(source=f"127.0.0.{30 + i}")
            assert await offer(sender, files=[(name, 5, 10)]) == ACCEPT
            for offset, body, last in chunks:
                await sender.send_file_chunk(5, 10, offset, body, name, last)
            await target.idle()
        assert not target.completed, target.completed
        assert len(target.errors) == 2 and not target.files(), target.files()
    print("incomplete files: reported as failed and deleted")


async def test_same_name_many_times() -> None:
    async with Receiver() as target:
        sender = await target.sender()
        files = [("same.txt", i + 1, 1) for i in range(300)]
        assert await offer(sender, files=files) == ACCEPT
        for _name, payload_id, _size in files:
            await sender.send_file_chunk(payload_id, 1, 0, b"x", "same.txt", True)
        await target.idle()
        assert len(target.files()) == 300 and "same (299).txt" in target.files()
        assert len(target.completed) == 1
    print("300 files with one name: all kept, none overwritten")


async def test_disk_full() -> None:
    async with Receiver() as target:
        def full(_self, offer_):
            offer_.dest_path = target.dir / "partial"
            offer_.dest_path.touch()
            offer_.handle = open("/dev/full", "wb", buffering=0)
        with mock.patch.object(connection.InboundConnection, "_open_dest", full):
            sender = await target.sender()
            assert await offer(sender, files=[("a", 5, 10)]) == ACCEPT
            await sender.send_file_chunk(5, 10, 0, b"1234567890", "a", True)
            await target.idle()
        assert "no space left" in target.errors[0][1], target.errors
        assert not target.completed and not (target.dir / "partial").exists()
    print("disk full: said so, and the partial file is gone")


async def test_sender_cancel_is_reported() -> None:
    async with Receiver() as target:
        sender = await target.sender("Pixel")
        assert await offer(sender, files=[("a", 5, 10)]) == ACCEPT
        await sender.send_file_chunk(5, 10, 0, b"123", "a", False)
        cancel = wf.Frame(version=wf.Frame.V1)
        cancel.v1.type = wf.V1Frame.CANCEL
        await sender.send_sharing_frame(cancel)
        await target.idle()
        assert target.errors == [("Pixel", "the sender cancelled")], target.errors
        assert not target.files()
    print("sender cancels: the window is told")


async def test_two_devices_with_one_name() -> None:
    """Names are chosen by the peer. A second device calling itself
    "Pixel" must not be able to end, or answer for, the first."""
    async with Receiver(per_session=True) as target:
        real = await target.sender("Pixel", source="127.0.0.2")
        assert await offer(real, files=[("a", 5, 10)]) == ACCEPT
        fake = await target.sender("Pixel", source="127.0.0.3")
        assert await offer(fake, files=[("b", 5, 10)]) == ACCEPT
        fake.writer.close()
        while not target.errors:
            await asyncio.sleep(0.02)
        await real.send_file_chunk(5, 10, 0, b"1234567890", "a", True)
        await target.idle()
        (first, _), (second, _) = target.asked
        assert first != second
        assert [e[0] for e in target.errors] == [second], target.errors
        assert [c[0] for c in target.completed] == [first], target.completed
    print("two devices with one name: told apart by session")


async def test_name_is_learned_only_when_accepted() -> None:
    config = tempfile.mkdtemp(prefix="ns-names-")
    with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": config}), \
            mock.patch.object(names, "_cache", None), \
            mock.patch.object(names, "remember") as remember:
        async with Receiver(answer=False) as target:
            await offer(await target.sender("Mum's phone"), files=[("a", 1, 0)])
            await target.idle()
            assert not remember.called
            target.answer = True
            await offer(await target.sender("Mum's phone"), files=[("a", 1, 0)])
            assert remember.call_args[0] == ("127.0.0.1", "Mum's phone")
        # A damaged file does not break discovery.
        path = Path(config) / "nearshare" / "known_devices.json"
        path.parent.mkdir(parents=True)
        for content in ("[1]", '{"10.0.0.1": 5, "10.0.0.2": "ok"}', "{"):
            path.write_text(content)
            names._cache = None
            assert names.lookup("10.0.0.1") is None
            assert "10.0.0.1" not in names.all_names()
    print("device names: remembered only from accepted transfers")


# ------------------------------------------------- sending to a bad receiver

def peer_of(service: NearShareService) -> Peer:
    return Peer("x", "", "target", 3, "127.0.0.1", service.port)


async def send(port: int, files: list[Path]) -> tuple[OutboundConnection, list]:
    errors: list = []
    conn = OutboundConnection(
        "127.0.0.1", port, Events(on_error=lambda _d, e: errors.append(e)),
        "me", files, peer_name="target")
    return conn, errors


async def test_receiver_that_never_answers() -> None:
    async def silent(_reader, _writer) -> None:
        await asyncio.sleep(5)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    path = Path(tempfile.mkdtemp()) / "a"
    path.write_bytes(b"x")
    with mock.patch.object(connection, "HANDSHAKE_TIMEOUT", 0.3):
        conn, errors = await send(port, [path])
        try:
            await asyncio.wait_for(conn.run(), 10)
            raise AssertionError("must fail")
        except ConnectionError:
            pass
    assert "did not answer" in errors[0], errors
    server.close()
    # Nothing listening there any more.
    conn, errors = await send(port, [path])
    try:
        await conn.run()
        raise AssertionError("must fail")
    except ConnectionRefusedError:
        pass
    assert "refused" in errors[0], errors
    print("sending: a dead or silent device gives a readable error")


async def test_receiver_cancels_part_way() -> None:
    tmp = Path(tempfile.mkdtemp())
    big = tmp / "big"
    with open(big, "wb") as fh:
        fh.truncate(400 * 1024 * 1024)
    async with Receiver() as target:
        started = asyncio.Event()
        target.service.events.on_progress = lambda *_a: started.set()
        conn, errors = await send(target.service.port, [big])
        task = asyncio.ensure_future(conn.run())
        await asyncio.wait_for(started.wait(), 20)
        assert target.service.cancel_transfer("me", "receive")
        try:
            await asyncio.wait_for(task, 10)
            raise AssertionError("must fail")
        except ConnectionError:
            pass
        assert errors == ["the other device cancelled the transfer"], errors
        await target.idle()
        assert not target.files()
    print("receiver cancels: the sender is told, not just cut off")


async def test_file_changes_while_sending() -> None:
    tmp = Path(tempfile.mkdtemp())
    async with Receiver() as target:
        for name, new_size, ok in (("grows", 5000, True), ("shrinks", 10, False)):
            path = tmp / name
            path.write_bytes(b"x" * 1000)

            async def change(_request, path=path, new_size=new_size) -> bool:
                path.write_bytes(b"y" * new_size)
                return True

            target.answer = change
            conn, errors = await send(target.service.port, [path])
            try:
                await asyncio.wait_for(conn.run(), 20)
                assert ok, "a shortened file was reported as sent"
            except HandshakeError as exc:
                assert not ok and "changed while" in str(exc), exc
            await target.idle()
        assert target.files() == ["grows"]
        assert (target.dir / "in" / "grows").stat().st_size == 1000
    print("file changes while sending: never more or less than announced")


async def test_stop_with_a_transfer_running() -> None:
    never = asyncio.Event()

    async def wait(_request) -> bool:
        await never.wait()
        return True

    async with Receiver(answer=wait) as target:
        sender = await target.sender()
        await sender.send_sharing_frame(introduction(files=[("a", 1, 0)]))
        while not target.asked:
            await asyncio.sleep(0.01)
        socket_path = service_mod.control_socket_path()
        assert socket_path.exists()
        await asyncio.wait_for(target.service.stop(), 5)
        assert not socket_path.exists() and not target.service._transfers
    print("quit during a transfer: stops at once and cleans up")


def test_error_messages() -> None:
    assert describe_error(asyncio.IncompleteReadError(b"", 4)) == \
        "the connection was lost"
    assert describe_error(ConnectionResetError(104, "reset")) == \
        "the connection was lost"
    assert "Permission denied: /x" == describe_error(
        PermissionError(13, "Permission denied", "/x"))
    assert describe_error(TimeoutError()) and describe_error(RuntimeError())
    print("errors: sentences, not exception text")


async def amain() -> None:
    for test in (test_garbage_at_every_stage, test_memory_before_the_answer,
                 test_nothing_offered, test_one_address_cannot_take_every_slot,
                 test_hidden_is_unreachable, test_repeated_requests_stop_asking,
                 test_one_question_at_a_time,
                 test_introductions_that_make_no_sense,
                 test_incomplete_files_are_not_reported,
                 test_same_name_many_times, test_disk_full,
                 test_sender_cancel_is_reported, test_two_devices_with_one_name,
                 test_name_is_learned_only_when_accepted,
                 test_receiver_that_never_answers,
                 test_receiver_cancels_part_way, test_file_changes_while_sending,
                 test_stop_with_a_transfer_running):
        await asyncio.wait_for(test(), 60)


def main() -> int:
    test_names()
    test_error_messages()
    asyncio.run(amain())
    print("\nHOSTILE PEER TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
