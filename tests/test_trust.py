"""Trusted devices: pairing, being accepted without a question, and every
way of getting that without having been paired.

Run:  .venv/bin/python -m tests.test_trust
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

import nearshare.core.connection as connection
import nearshare.core.service as service_mod
from nearshare.core import trust
from nearshare.core.connection import (Events, OutboundConnection, PairRequest)
from nearshare.core.crypto import HandshakeError
from nearshare.core.trust import RECEIVER, SENDER, TrustStore
from nearshare.proto import wire_format_pb2 as wf
from tests.test_hostile_peer import ACCEPT, REJECT, Receiver, introduction
from tests.test_payload_routing import FakeSender


def store(name: str) -> TrustStore:
    return TrustStore(Path(tempfile.mkdtemp(prefix=f"ns-trust-{name}-"))
                      / "cfg" / "trusted-devices.json")


class Desk(Receiver):
    """The receiving computer, with its own list of trusted devices."""

    def __init__(self, answer=False) -> None:
        super().__init__(answer)
        self.service.trust = store("desk")
        self.service.device_name = "desk"
        self.auto: list = []
        self.paired: list = []
        self.pair_asked: list[PairRequest] = []
        self.agree = True
        events = self.service.events

        async def agree(request: PairRequest) -> bool:
            self.pair_asked.append(request)
            return self.agree

        events.on_auto_accept = self.auto.append
        events.on_pair_request = agree
        events.on_paired = self.paired.append


class Laptop:
    """The sending computer."""

    def __init__(self, name: str = "laptop") -> None:
        self.name, self.trust = name, store("laptop")
        self.pins: list[str] = []
        self.errors: list[str] = []
        self.proven: list = []
        self.agree = True
        self.unproven_ok: bool | None = None

    async def connect(self, port: int, files=(), pair: bool = False,
                      peer: str = "desk") -> bool:
        async def agree(request: PairRequest) -> bool:
            assert request.ours
            self.pins.append(request.pin)
            return self.agree

        async def unproven(_name: str, _pin: str) -> bool:
            return bool(self.unproven_ok)

        conn = OutboundConnection(
            "127.0.0.1", port, Events(
                on_error=lambda _d, e: self.errors.append(e),
                on_pair_request=agree,
                on_unproven=(unproven if self.unproven_ok is not None else None),
                on_trusted=lambda _d, who: self.proven.append(who)),
            self.name, list(files), peer_name=peer, trust=self.trust, pair=pair)
        try:
            await asyncio.wait_for(conn.run(), 20)
            return True
        except (HandshakeError, trust.TrustError, ConnectionError):
            return False


class Attacker(FakeSender):
    """Speaks the protocol by hand and puts any Hello it likes in it."""

    make_hello = None

    async def send_sharing_frame(self, sharing: wf.Frame) -> None:
        if (sharing.v1.type == wf.V1Frame.PAIRED_KEY_ENCRYPTION
                and self.make_hello is not None):
            body = trust.attach(sharing.SerializeToString(),
                                self.make_hello(self.cipher._keys.auth_string))
            await self.send_bytes_payload(1, body)
        else:
            await super().send_sharing_frame(sharing)


async def attack(desk: Desk, make_hello, name: str = "laptop",
                 source: str = "127.0.0.1") -> int:
    reader, writer = await desk.raw(source)
    attacker = Attacker(reader, writer)
    attacker.make_hello = make_hello
    await attacker.handshake(name)
    await attacker.send_sharing_frame(introduction(files=[("evil", 5, 3)]))
    reply = await attacker.recv_sharing_frame()
    writer.close()
    await desk.idle()
    return reply.v1.connection_response.status


async def paired() -> tuple[Desk, Laptop]:
    desk, laptop = Desk(), Laptop()
    await desk.__aenter__()
    assert await laptop.connect(desk.service.port, pair=True)
    await desk.idle()
    return desk, laptop


def a_file(content: bytes = b"hello") -> Path:
    path = Path(tempfile.mkdtemp(prefix="ns-trust-file-")) / "a.txt"
    path.write_bytes(content)
    return path


# ------------------------------------------------------------- what it is for

async def test_pair_then_send_without_asking() -> None:
    desk, laptop = Desk(), Laptop()
    path = a_file()
    async with desk:
        port = desk.service.port
        # Before: asked, as ever.
        assert not await laptop.connect(port, [path])
        assert len(desk.asked) == 1 and not desk.auto

        assert await laptop.connect(port, pair=True), laptop.errors
        await desk.idle()
        assert desk.pair_asked[0].pin == laptop.pins[-1], "different PINs"
        assert desk.pair_asked[0].device_name == "laptop"
        assert [d.name for d in desk.service.trust.devices()] == ["laptop"]
        assert [d.name for d in laptop.trust.devices()] == ["desk"]
        assert desk.paired and not desk.asked[1:]

        assert await laptop.connect(port, [path, path]), laptop.errors
        await desk.idle()
        assert len(desk.asked) == 1, "asked about a trusted device"
        assert desk.auto[0].trusted.name == "laptop"
        assert laptop.proven[0].name == "desk", "the receiver proves itself too"
        assert desk.files() == ["a (1).txt", "a.txt"], desk.files()
        # Under another name it is still the same computer.
        laptop.name = "renamed"
        assert await laptop.connect(port, [path])
        assert desk.auto[-1].trusted.name == "laptop"
        # And in the other direction the list works as well.
        assert desk.service.trust.devices()[0].key != \
            laptop.trust.devices()[0].key
    print("paired once: later transfers are accepted without asking")


async def test_both_have_to_agree() -> None:
    for desk_agrees, laptop_agrees in ((False, True), (True, False)):
        desk, laptop = Desk(), Laptop()
        desk.agree, laptop.agree = desk_agrees, laptop_agrees
        async with desk:
            await laptop.connect(desk.service.port, pair=True)
            await desk.idle()
            assert not desk.service.trust.devices(), (desk_agrees, laptop_agrees)
            assert not laptop.trust.devices(), (desk_agrees, laptop_agrees)
    print("pairing: nothing is kept unless both people agree")


async def test_checks_stay_for_trusted_devices() -> None:
    desk, laptop = await paired()
    try:
        port = desk.service.port
        with mock.patch.object(connection, "enough_free_space",
                               return_value=False):
            assert not await laptop.connect(port, [a_file()])
            await desk.idle()
        assert not desk.auto and not desk.asked and not desk.files()
        outside = a_file()
        assert await laptop.connect(port, [outside])
        await desk.idle()
        assert desk.files() == ["a.txt"]
        mode = (desk.dir / "in" / "a.txt").stat().st_mode & 0o777
        assert mode == 0o600, oct(mode)
        # Hidden is hidden, also for them.
        desk.service.accept_while_hidden = False
        assert not await laptop.connect(port, [outside])
    finally:
        await desk.service.stop()
    print("trusted devices: disk space, folder and hidden mode still apply")


async def test_other_devices_do_not_notice() -> None:
    """Phones, NearDrop and NearShare 1.1 know nothing of the extension."""
    async with Desk(answer=True) as desk:
        assert await attack(desk, None, "old phone") == ACCEPT
        assert desk.asked[0].trusted is None
    # An old receiver: it parses our frame with the added field in it.
    async with Receiver() as old:
        old.service.trust = None
        laptop = Laptop()
        laptop.trust.add(b"\1" * 32, "someone")
        assert await laptop.connect(old.service.port, [a_file()], peer="x"), \
            laptop.errors
        assert not await laptop.connect(old.service.port, pair=True, peer="x")
        assert "NearShare 1.2" in laptop.errors[-1], laptop.errors
        await old.idle()
    # The standard fields survive the addition.
    frame = wf.Frame(version=wf.Frame.V1)
    frame.v1.type = wf.V1Frame.PAIRED_KEY_ENCRYPTION
    frame.v1.paired_key_encryption.signed_data = b"s" * 72
    frame.v1.paired_key_encryption.secret_id_hash = b"h" * 6
    seen = wf.Frame.FromString(trust.attach(
        frame.SerializeToString(), trust.nt.Hello(version=1)))
    assert seen.v1.paired_key_encryption.signed_data == b"s" * 72
    assert seen.v1.paired_key_encryption.secret_id_hash == b"h" * 6
    print("compatibility: devices without the extension work as before")


# --------------------------------------------------------- getting in without

async def test_copied_name() -> None:
    desk, _laptop = await paired()
    try:
        assert await attack(desk, None, "laptop") == REJECT
        assert not desk.auto and desk.asked[-1].trusted is None
        assert desk.asked[-1].unproven_name, "no warning about the name"
        # An own key of the attacker's does not help either.
        mallory = store("mallory")
        mallory.add(b"\1" * 32, "x")
        assert await attack(desk, lambda auth: mallory.hello(SENDER, auth)) \
            == REJECT
        assert not desk.auto and desk.asked[-1].unproven_name
    finally:
        await desk.service.stop()
    print("a copied name: asked, with a warning")


async def test_copied_key_without_the_private_part() -> None:
    desk, _laptop = await paired()
    try:
        key = base64.b64decode(desk.service.trust.devices()[0].key)
        for signature in (b"", b"\0" * 64, os.urandom(64)):
            desk.service._refusals.clear()
            assert await attack(desk, lambda auth: trust.nt.Hello(
                version=1, key_hint=trust._hint(auth, key),
                signature=signature)) == REJECT
        assert not desk.auto and len(desk.asked) == 3
    finally:
        await desk.service.stop()
    print("the public key alone is worth nothing")


async def test_replayed_proof() -> None:
    desk, laptop = await paired()
    try:
        recorded = []

        def genuine(auth: bytes):
            recorded.append(laptop.trust.hello(SENDER, auth))
            return recorded[-1]

        assert await attack(desk, genuine) == ACCEPT  # the real one
        assert len(desk.auto) == 1
        assert await attack(desk, lambda _auth: recorded[0]) == REJECT
        # With the hint made to fit the new session, too.
        key = laptop.trust._load()[0].public_key().public_bytes_raw()
        assert await attack(desk, lambda auth: trust.nt.Hello(
            version=1, key_hint=trust._hint(auth, key),
            signature=recorded[0].signature)) == REJECT
        assert len(desk.auto) == 1
    finally:
        await desk.service.stop()
    print("a replayed proof: worthless in another session")


async def test_relayed_proof() -> None:
    """The laptop connects to someone in the middle, who passes its proof
    on to the desk at the same moment, and the desk's answer back."""
    desk, laptop = await paired()
    middle = store("middle")
    results = []

    class Relay(TrustStore):
        """The receiver in the middle; takes the laptop's Hello."""

        def recognise(self, hello, role, auth_string):
            self.taken = hello
            return None

        def hello(self, role, auth_string, pair=False):
            return trust.nt.Hello(version=1)

    try:
        async with Receiver() as between:
            between.service.trust = relay = Relay(middle.path)
            laptop.unproven_ok = True  # even if the person waves it through
            await laptop.connect(between.service.port, [a_file()])
            assert relay.taken.signature, "the laptop sent a proof"
            results.append(await attack(desk, lambda _auth: relay.taken))
            await between.idle()
        assert results == [REJECT] and not desk.auto
        # The desk's own proof, sent back to it as if it were a sender's.
        desk.service.trust.add(
            desk.service.trust._load()[0].public_key().public_bytes_raw(), "me")
        assert await attack(desk, lambda auth: desk.service.trust.hello(
            RECEIVER, auth)) == REJECT
        assert not desk.auto
    finally:
        await desk.service.stop()
    print("a relayed or reflected proof: does not fit the other session")


async def test_downgrade() -> None:
    desk, laptop = await paired()
    try:
        for hello in (None, lambda _a: trust.nt.Hello(),
                      lambda _a: trust.nt.Hello(version=1),
                      lambda a: mock_version(laptop.trust.hello(SENDER, a))):
            desk.service._refusals.clear()
            assert await attack(desk, hello) == REJECT
        assert not desk.auto and len(desk.asked) == 4
    finally:
        await desk.service.stop()
    # A receiver that leaves it out does not get the files either.
    async with Receiver() as impostor:
        impostor.service.trust = None
        assert not await laptop.connect(impostor.service.port, [a_file()])
        assert "nothing was sent" in laptop.errors[-1], laptop.errors
        laptop.unproven_ok = False
        assert not await laptop.connect(impostor.service.port, [a_file()])
        await impostor.idle()
        assert not impostor.asked, "file names were disclosed"
        laptop.unproven_ok = True
        assert await laptop.connect(impostor.service.port, [a_file()])
        assert not laptop.proven
        await impostor.idle()
    print("field removed: asked again, on both sides")


def mock_version(hello):
    hello.version = 2
    return hello


async def test_removed_device() -> None:
    desk, laptop = await paired()
    try:
        port, path = desk.service.port, a_file()
        assert await laptop.connect(port, [path])
        await desk.idle()
        key = desk.service.trust.devices()[0].key
        desk.service.trust.rename(key, "Asha's laptop")
        assert desk.service.trust.devices()[0].label == "Asha's laptop"
        assert await laptop.connect(port, [path])
        await desk.idle()
        assert len(desk.auto) == 2 and not desk.asked
        desk.service.trust.remove(key)
        assert not await laptop.connect(port, [path])
        assert len(desk.auto) == 2 and len(desk.asked) == 1
    finally:
        await desk.service.stop()
    print("a removed device: asked again at once")


async def test_changed_key() -> None:
    desk, laptop = await paired()
    try:
        laptop.trust.path.unlink()  # reinstalled: same name, new key
        laptop.trust.add(b"\1" * 32, "whoever")
        assert not await laptop.connect(desk.service.port, [a_file()], peer="y")
        assert desk.asked[-1].unproven_name and not desk.auto
    finally:
        await desk.service.stop()
    print("a changed key: warned about, and asked")


async def test_pairing_attacks() -> None:
    """Asking for trust is a question like any other, and answers cannot be
    made up or sent back."""
    async with Desk() as desk:
        desk.agree = False
        for _ in range(service_mod.MAX_REFUSALS + 3):
            laptop = Laptop()
            await laptop.connect(desk.service.port, pair=True)
            await desk.idle()
        assert len(desk.pair_asked) == service_mod.MAX_REFUSALS
        assert not desk.service.trust.devices()
    mine, theirs = store("mine"), store("theirs")
    auth = os.urandom(32)
    good = theirs.pairing_answer(SENDER, auth)
    for answer, role, session in (
            (good, SENDER, os.urandom(32)),        # from another session
            (good, RECEIVER, auth),                # sent back
            (trust.nt.PairingAnswer(agreed=True, public_key=good.public_key),
             SENDER, auth),                        # no signature
            (trust.nt.PairingAnswer(agreed=True, public_key=b"\1" * 32,
                                    signature=good.signature), SENDER, auth),
            (trust.nt.PairingAnswer(agreed=True), SENDER, auth),
            (trust.nt.PairingAnswer(public_key=good.public_key,
                                    signature=good.signature), SENDER, auth)):
        try:
            mine.accept_pairing(answer, role, session, "x")
            raise AssertionError("accepted a made-up answer")
        except trust.TrustError:
            pass
    assert not mine.devices()
    assert mine.accept_pairing(good, SENDER, auth, "x").name == "x"
    # A pairing answer is not a proof, and the other way round.
    assert mine.recognise(trust.nt.Hello(
        version=1, key_hint=trust._hint(auth, good.public_key),
        signature=good.signature), SENDER, auth) is None
    print("pairing: rate-limited like any question, answers are checked")


# ------------------------------------------------------------------- the file

def test_file() -> None:
    old_umask = os.umask(0)
    try:
        trusted = store("file")
        assert trusted.devices() == [] and not trusted.path.exists()
        assert not trusted.hello(SENDER, b"a" * 32).signature
        device = trusted.add(b"\1" * 32, "one")
    finally:
        os.umask(old_umask)
    assert trusted.path.stat().st_mode & 0o777 == 0o600
    good = trusted.path.read_text()
    assert [p.name for p in trusted.path.parent.iterdir()] == [trusted.path.name]

    trusted.path.chmod(0o644)
    assert trusted.devices() and trusted.path.stat().st_mode & 0o777 == 0o600

    data = json.loads(good)
    broken = [good[:-20], "", "[]", "null", good.replace(device.key, "AAAA"),
              json.dumps({**data, "private_key": "AAAA"}),
              json.dumps({"devices": data["devices"]}),
              json.dumps({**data, "devices": [{"key": device.key}]}),
              json.dumps({**data, "devices": [
                  *data["devices"], {**data["devices"][0], "name": 5}]})]
    for text in broken:
        trusted.path.write_text(text)
        with mock.patch.object(trust.log, "warning") as warning:
            assert trusted.devices() == [], text
            assert trusted.damaged
            said = str(warning.call_args_list)
            assert data["private_key"] not in said and device.key not in said
        assert trusted.path.read_text() == text, "overwritten just by reading"
    trusted.add(b"\2" * 32, "two")
    assert [d.name for d in trusted.devices()] == ["two"]
    assert trusted.path.with_suffix(".damaged").exists(), "old file kept"

    # A link is not followed.
    other = store("link")
    other.path.parent.mkdir(parents=True)
    other.path.symlink_to(trusted.path)
    assert other.devices() == []
    print("the file: 0600, replaced as a whole, damaged means nobody")


def test_strangers_learn_nothing() -> None:
    trusted = store("quiet")
    trusted.add(b"\1" * 32, "one")
    first, second = (trusted.hello(SENDER, os.urandom(32)) for _ in range(2))
    assert first.key_hint != second.key_hint
    assert first.signature != second.signature
    public = trusted._load()[0].public_key().public_bytes_raw()
    for hello in (first, second):
        assert public not in hello.SerializeToString()
    print("strangers: no key and nothing to recognise this computer by")


async def amain() -> None:
    for test in (test_pair_then_send_without_asking, test_both_have_to_agree,
                 test_checks_stay_for_trusted_devices,
                 test_other_devices_do_not_notice, test_copied_name,
                 test_copied_key_without_the_private_part, test_replayed_proof,
                 test_relayed_proof, test_downgrade, test_removed_device,
                 test_changed_key, test_pairing_attacks):
        await asyncio.wait_for(test(), 60)


def main() -> int:
    test_file()
    test_strangers_learn_nothing()
    asyncio.run(amain())
    print("\nTRUST TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
