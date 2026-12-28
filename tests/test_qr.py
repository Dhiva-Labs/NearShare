"""Sending by QR code: the format, and who gets the files.

The phone is played by the receive service plus the record a phone would
put into its announcement after scanning; everything the phone can check
is checked here the way it would, from nothing but the link.

Run:  .venv/bin/python -m tests.test_qr
"""

from __future__ import annotations

import asyncio
import base64
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import \
    encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

import nearshare.core.connection as connection
import nearshare.core.qr as qr
from nearshare.core.connection import (Events, build_endpoint_info,
                                       parse_endpoint_info, qr_record)
from nearshare.core.mdns import Peer
from nearshare.core.qr import QrError, QrInvitation
from nearshare.core.service import NearShareService
from nearshare.proto import wire_format_pb2 as wf
from tests.test_hostile_peer import Receiver


class Phone:
    """What a phone knows after scanning: the link."""

    def __init__(self, url: str) -> None:
        prefix, _, key = url.partition("#key=")
        assert prefix == "https://quickshare.google/qrcode"
        self.key = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
        assert len(self.key) == 35 and self.key[:2] == b"\0\0"
        assert self.key[2] in (2, 3)
        self.public = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), self.key[2:])
        self.token = self._derive(b"advertisingContext")

    def _derive(self, info: bytes) -> bytes:
        return HKDF(hashes.SHA256(), 16, b"", info).derive(self.key)

    def hidden_record(self, name: str) -> bytes:
        nonce = os.urandom(12)
        return nonce + AESGCM(self._derive(b"encryptionKey")).encrypt(
            nonce, name.encode(), self.token)

    def believes(self, signature: bytes, auth_string: bytes) -> bool:
        if len(signature) != 64:
            return False
        try:
            self.public.verify(encode_dss_signature(
                int.from_bytes(signature[:32], "big"),
                int.from_bytes(signature[32:], "big")),
                auth_string, ec.ECDSA(hashes.SHA256()))
            return True
        except InvalidSignature:
            return False


def endpoint_info(name: str | None, *records: tuple[int, bytes]) -> bytes:
    info = build_endpoint_info(name or "x", 1)
    if name is None:
        info = bytes([info[0] | 0x10]) + info[1:17]
    return info + b"".join(bytes([k, len(v)]) + v for k, v in records)


# ----------------------------------------------------------------- format

def test_format() -> None:
    for _ in range(20):  # both signs of the point, short and long numbers
        code = QrInvitation()
        phone = Phone(code.url)
        assert len(code.url) == 84, len(code.url)
        assert code.read(phone.token) == ""
        assert code.read(phone.hidden_record("Asha's phone")) == "Asha's phone"
        code.claim()
        auth = os.urandom(32)
        assert phone.believes(code.sign(auth), auth)
    print("format: a phone can check everything from the link alone")


def test_records() -> None:
    token = bytes(range(16))
    assert qr_record(endpoint_info("Pixel", (1, token))) == token
    assert qr_record(endpoint_info("Pixel", (2, b"\1"), (1, token))) == token
    assert qr_record(endpoint_info(None, (1, token))) == token
    # Without a name there is none, and the record is not mistaken for one.
    assert parse_endpoint_info(endpoint_info(None, (1, token))) \
        == ("Unknown device", 1)
    for broken in (b"", b"\2", bytes(17), endpoint_info("Pixel"),
                   endpoint_info("Pixel") + b"\1",
                   endpoint_info("Pixel") + b"\1\x20short",
                   endpoint_info(None) + b"\1", bytes(17) + b"\xff" + b"abc"):
        assert qr_record(broken) is None, broken
    print("records: found behind the name, or without one; broken ones ignored")


def test_not_our_code() -> None:
    code, other = QrInvitation(), QrInvitation()
    stranger = Phone(other.url)
    good = Phone(code.url).hidden_record("A")
    for record in (None, b"", b"\0" * 16, stranger.token, os.urandom(45),
                   stranger.hidden_record("A"), good[:-1],
                   good[:20] + bytes([good[20] ^ 1]) + good[21:]):
        assert code.read(record) is None, record
    print("a record from another code, or a changed one, is not an answer")


def test_life_of_a_code() -> None:
    auth = b"a" * 32

    def refused(action) -> None:
        try:
            action()
        except QrError:
            return
        raise AssertionError("an invalid code was used")

    refused(lambda: QrInvitation().sign(auth))  # nobody has answered
    code = QrInvitation()
    code.claim()
    refused(code.claim)                         # one device
    code.sign(auth)
    refused(lambda: code.sign(auth))            # one session
    code = QrInvitation()
    code.close()
    refused(code.claim)
    code = QrInvitation()
    code._deadline = 0.0
    refused(code.claim)
    code = QrInvitation()
    code.hosts |= {"10.0.0.1", "10.0.0.2"}
    refused(code.claim)
    assert QrInvitation().key != QrInvitation().key
    assert qr.VALID_SECONDS <= 120
    print("a code: one device, one session, until closed or expired")


# --------------------------------------------------------------- sending

class Laptop:
    def __init__(self) -> None:
        self.service = NearShareService("laptop", events=Events())
        self.code = QrInvitation()
        self.phone = Phone(self.code.url)
        self.scanned: list[Peer] = []
        path = Path(tempfile.mkdtemp()) / "secret name.txt"
        path.write_text("hello")
        self.task = asyncio.ensure_future(self.service.send_by_code(
            self.code, [path], "s", self.scanned.append))

    def announce(self, port: int, record: bytes | None, host="127.0.0.1",
                 name="Pixel", key="a") -> None:
        """As the browser does whenever it has resolved something."""
        self.service.browser.peers[key] = Peer(key, "", name, 1, host, port,
                                               record)
        self.service._peers_changed(dict(self.service.browser.peers))

    async def refused(self, why: str) -> None:
        try:
            await asyncio.wait_for(self.task, 10)
        except (QrError, ConnectionError) as exc:
            assert why in str(exc), exc
            return
        raise AssertionError("sent")


async def showing() -> Laptop:
    laptop = Laptop()
    await asyncio.sleep(0.05)
    return laptop


async def test_scan_and_send() -> None:
    signatures: list[tuple[bytes, bytes]] = []
    real = connection._ConnectionBase._recv_bytes

    async def spy(self, *args):
        data = await real(self, *args)
        try:
            pke = wf.Frame.FromString(data).v1.paired_key_encryption
            signatures.append((pke.qr_code_handshake_data, self._auth_string))
        except Exception:
            pass
        return data

    for hidden in (False, True):
        async with Receiver() as phone_side:
            laptop = await showing()
            phone, port = laptop.phone, phone_side.service.port
            laptop.announce(port, None, key="b")            # just nearby
            laptop.announce(port, os.urandom(16), key="c")  # another code
            assert not laptop.code.hosts
            with mock.patch.object(connection._ConnectionBase, "_recv_bytes",
                                   spy):
                laptop.announce(port, phone.hidden_record("Hidden phone")
                                if hidden else phone.token)
                laptop.announce(port, phone.token)  # said twice: still one
                await asyncio.wait_for(laptop.task, 30)
            await phone_side.idle()
            assert laptop.scanned[0].device_name == (
                "Hidden phone" if hidden else "Pixel")
            assert phone_side.files() == ["secret name.txt"]
            assert any(phone.believes(s, auth) for s, auth in signatures), \
                "the phone could not tell whose code it was"
            assert not laptop.service._watchers and not laptop.code.usable
        signatures.clear()
    print("scan and send: visible and hidden phones, with a valid signature")


async def test_second_device() -> None:
    """Everybody on the network can read the phone's record and repeat it."""
    async with Receiver() as target:
        port = target.service.port
        laptop = await showing()
        laptop.announce(port, laptop.phone.token)
        laptop.announce(port, laptop.phone.token, host="127.0.0.2", key="b")
        await laptop.refused("more than one device")
        assert not laptop.scanned

        # The same announcement with another address: a takeover.
        laptop = await showing()
        laptop.announce(port, laptop.phone.token)
        laptop.announce(port, laptop.phone.token, host="127.0.0.2")
        await laptop.refused("more than one device")

        # Only after the connection was made: still before any file name.
        laptop = await showing()
        real = connection.OutboundConnection._handshake

        async def slow(self) -> None:
            await real(self)
            laptop.announce(port, laptop.phone.token, host="127.0.0.3",
                            key="late")

        with mock.patch.object(connection.OutboundConnection, "_handshake",
                               slow):
            laptop.announce(port, laptop.phone.token)
            await laptop.refused("more than one device")
        await target.idle()
        assert not target.asked, "file names were disclosed"
    print("a second device answering: nothing is sent, no names disclosed")


async def test_reused_and_late() -> None:
    async with Receiver() as target:
        port = target.service.port
        old = Phone(QrInvitation().url)
        with mock.patch("nearshare.core.service.VALID_SECONDS", 0.6):
            laptop = await showing()
            laptop.announce(port, old.token)
            laptop.announce(port, old.hidden_record("x"), key="b")
            await laptop.refused("nobody scanned")
        # Scanned in time, but slow: the code runs out before the claim.
        laptop = await showing()
        laptop.announce(port, laptop.phone.token)
        laptop.code._deadline = 0.0
        await laptop.refused("no longer valid")
        # Closed while the phone was still opening the link.
        laptop = await showing()
        laptop.code.close()
        laptop.announce(port, laptop.phone.token)
        await laptop.refused("no longer valid")
        laptop = await showing()
        laptop.task.cancel()
        await asyncio.gather(laptop.task, return_exceptions=True)
        laptop.announce(port, laptop.phone.token)
        await asyncio.sleep(0.2)
        assert not laptop.service._watchers and not laptop.scanned
        await target.idle()
        assert not target.asked
    print("reused, expired and closed codes: nothing happens")


async def test_files_after_scanning() -> None:
    """The code is shown before anybody has chosen a file."""
    path = Path(tempfile.mkdtemp()) / "later.txt"
    path.write_text("hello")

    async def scanned_by(target) -> tuple[Laptop, asyncio.Future]:
        laptop = Laptop()
        laptop.task.cancel()
        await asyncio.gather(laptop.task, return_exceptions=True)
        laptop.code = QrInvitation()
        laptop.phone = Phone(laptop.code.url)
        chosen: asyncio.Future = asyncio.get_running_loop().create_future()
        asked = asyncio.Event()

        async def choose(_peer) -> list[Path]:
            asked.set()
            return await chosen

        laptop.task = asyncio.ensure_future(laptop.service.send_by_code(
            laptop.code, choose, "s"))
        await asyncio.sleep(0.05)
        laptop.announce(target.service.port, laptop.phone.token)
        await asyncio.wait_for(asked.wait(), 5)
        return laptop, chosen

    async with Receiver() as target:
        # Choosing takes longer than a code is valid, and the phone has
        # moved to another port by then.
        with mock.patch.object(qr, "VALID_SECONDS", 0.5):
            laptop, chosen = await scanned_by(target)
            laptop.announce(1, laptop.phone.token)
            await asyncio.sleep(0.7)
            laptop.announce(target.service.port, laptop.phone.token)
            chosen.set_result([path])
            await asyncio.wait_for(laptop.task, 30)
        await target.idle()
        assert target.files() == ["later.txt"]

        # A second answer while somebody is choosing: noticed at once.
        laptop, chosen = await scanned_by(target)
        asked = len(target.asked)
        laptop.announce(target.service.port, laptop.phone.token,
                        host="127.0.0.2", key="b")
        await laptop.refused("more than one device")
        assert chosen.cancelled() and not laptop.service._watchers

        # The phone gives up while files are being chosen: known at once.
        # Gone for a moment, as when it renews its announcement, is not.
        with mock.patch("nearshare.core.service.GONE_SECONDS", 0.4):
            laptop, chosen = await scanned_by(target)
            laptop.service._peers_changed({})
            await asyncio.sleep(0.2)
            laptop.announce(target.service.port, laptop.phone.token)
            await asyncio.sleep(0.5)
            assert not laptop.task.done()
            laptop.service._peers_changed({})
            await laptop.refused("stopped waiting")

        with mock.patch("nearshare.core.service.CHOOSING_SECONDS", 0.3):
            laptop, chosen = await scanned_by(target)
            await laptop.refused("stopped waiting")
        assert not laptop.code.usable and len(target.asked) == asked
    print("files after scanning: sent, with every rule still in force")


async def amain() -> None:
    with mock.patch("nearshare.core.service.SETTLE_SECONDS", 0.2):
        await test_scan_and_send()
        await test_second_device()
        await test_reused_and_late()
        await test_files_after_scanning()


def main() -> int:
    test_format()
    test_records()
    test_not_our_code()
    test_life_of_a_code()
    asyncio.run(amain())
    print("\nQR TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
