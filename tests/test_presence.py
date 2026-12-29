"""Who is in the list of nearby devices, and who no longer is.

Real mDNS on the loopback interface, with announcing programs in processes
of their own, so that they can be killed.

Run:  .venv/bin/python -m tests.test_presence
"""

from __future__ import annotations

import asyncio
import atexit
import os
import signal
import subprocess
import sys
from types import SimpleNamespace as NS
from unittest import mock

from nearshare.core import mdns

_ANNOUNCE = """
import asyncio, sys
from tests import test_presence
from nearshare.core import mdns
async def main():
    mdns.socket.gethostname = lambda: sys.argv[3]
    await mdns.Advertiser(sys.argv[1], sys.argv[2], 40000).start()
    print("up", flush=True)
    await asyncio.sleep(60)
asyncio.run(main())
"""


class Program:
    """Something that announces itself, on this computer."""

    def __init__(self, name: str, endpoint_id: str, host: str = "box") -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-c", _ANNOUNCE, name, endpoint_id, host],
            stdout=subprocess.PIPE)
        atexit.register(self.process.kill)
        self.key = (f"{mdns.encode_instance_name(endpoint_id)}."
                    f"{mdns.SERVICE_TYPE}")

    async def up(self) -> "Program":
        line = await asyncio.to_thread(self.process.stdout.readline)
        assert line == b"up\n"
        return self

    def kill(self) -> None:
        """No goodbye."""
        self.process.kill()
        self.process.wait()


async def until(condition, seconds: float = 8) -> None:
    for _ in range(int(seconds / 0.05)):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("did not happen")


async def test_vanished() -> None:
    browser = mdns.Browser(lambda _peers: None, include_self=True)
    await browser.start()
    phone = await Program("Pixel", "AAAA").up()
    laptop = await Program("Laptop", "BBBB", "other").up()
    await until(lambda: len(browser.peers) == 2)

    # They share an address here, so each announcement of one asks for the
    # other; wait until both have announced themselves for the last time.
    await asyncio.sleep(2)
    while (check := browser._address_check) and not check.done():
        await check
    sent = []

    def question(_flags):
        sent.append(1)
        return real(_flags)

    real = mdns.DNSOutgoing
    with mock.patch.object(mdns, "DNSOutgoing", question):
        # Nobody is looking: nothing is asked.
        await asyncio.sleep(1)
        assert not sent
        browser.set_watching(True)
        await asyncio.sleep(1)
        assert 1 <= len(sent) <= 3, "one question per round, not per device"
        assert len(browser.peers) == 2, "whoever answers stays"

        # Asleep for a moment: still listed.
        phone.process.send_signal(signal.SIGSTOP)
        for _ in range(8):
            await asyncio.sleep(0.1)
            assert len(browser.peers) == 2, "flickered"
        phone.process.send_signal(signal.SIGCONT)
        await asyncio.sleep(2.5)
        assert len(browser.peers) == 2

    phone.kill()
    await until(lambda: phone.key not in browser.peers)
    assert laptop.key in browser.peers
    # Back again, under the same name: noticed.
    phone = await Program("Pixel", "AAAA").up()
    await until(lambda: phone.key in browser.peers)
    browser.set_watching(False)
    assert browser._watch_task is None

    # Asked for by the send window through the running app.
    phone.kill()
    await asyncio.sleep(2)
    assert phone.key in browser.peers, "the records alone keep it"
    browser.check_soon()
    browser.check_soon()
    await until(lambda: phone.key not in browser.peers)
    laptop.kill()
    await browser.stop()
    print("gone without a goodbye: dropped; asleep for a moment: kept")


async def test_same_address() -> None:
    browser = mdns.Browser(lambda _peers: None, include_self=True)
    await browser.start()
    # Restarted after a crash, by now under another name: the old goes.
    old = await Program("Old name", "AAAA").up()
    await until(lambda: old.key in browser.peers)
    old.kill()
    new = await Program("New name", "BBBB").up()
    await until(lambda: list(browser.peers) == [new.key])

    # Two devices behind one address, both answering: both stay.
    other = await Program("Another device", "CCCC", "other").up()
    await until(lambda: len(browser.peers) == 2)
    await asyncio.sleep(1.5)
    assert set(browser.peers) == {new.key, other.key}
    # The same name does not make them one, with another host name.
    twin = await Program("New name", "DDDD", "third").up()
    await until(lambda: len(browser.peers) == 3)
    await asyncio.sleep(1.5)
    assert len(browser.peers) == 3

    # Two programs on one computer: one entry, the newest.
    second = await Program("New name", "EEEE").up()
    await until(lambda: second.key in browser.peers)
    assert set(browser.peers) == {second.key, other.key, twin.key}
    browser.set_watching(True)
    second.kill()
    await until(lambda: new.key in browser.peers
                and second.key not in browser.peers)
    for program in (new, other, twin):
        program.kill()
    await browser.stop()
    print("one address: restarts replaced, real devices never merged")


def adapters(*entries: tuple[str, str, int]):
    return lambda: [NS(nice_name=name, ips=[NS(ip=ip, network_prefix=prefix)])
                    for name, ip, prefix in entries]


def test_networks() -> None:
    assert mdns._interfaces() == ["127.0.0.1"], "tests stay on loopback"
    assert mdns._local_addresses() == [b"\x7f\0\0\1"]
    everything = adapters(
        ("lo", "127.0.0.1", 8), ("wlp0s20f3", "192.168.0.166", 24),
        ("lxdbr0", "10.162.213.1", 24), ("docker0", "172.17.0.1", 16),
        ("virbr0", "192.168.122.1", 24), ("tun0", "10.0.0.2", 8),
        ("br0", "10.1.1.5", 24))
    with mock.patch("ifaddr.get_adapters", everything), \
            mock.patch.dict(os.environ, NEARSHARE_NETWORK=""):
        # br0 has a real network card in it, by convention.
        assert mdns._interfaces() == ["192.168.0.166", "10.1.1.5"]
        for address in ("10.162.213.61", "172.17.0.2", "192.168.122.9"):
            assert mdns._is_behind_virtual(address), address
        # Unknown networks are none of ours, and a VPN that covers the
        # local network does not hide the devices in it.
        for address in ("192.168.0.107", "10.1.1.9", "203.0.113.5"):
            assert not mdns._is_behind_virtual(address), address
        os.environ["NEARSHARE_NETWORK"] = "all"
        assert "10.162.213.1" in mdns._interfaces()
        assert "127.0.0.1" not in mdns._interfaces()
        assert not mdns._is_behind_virtual("10.162.213.61")
    with mock.patch("ifaddr.get_adapters", adapters(("lo", "127.0.0.1", 8))), \
            mock.patch.dict(os.environ, NEARSHARE_NETWORK=""):
        assert mdns._interfaces() == ["127.0.0.1"], "offline"
    print("networks: real ones only, all on request, loopback for tests")


async def amain() -> None:
    with mock.patch.multiple(mdns, CHECK_EVERY=0.5, PATIENCE=(0.4, 0.6, 1.0),
                             SAME_ADDRESS_PATIENCE=(0.5, 0.7)):
        await test_vanished()
        await test_same_address()


def main() -> int:
    test_networks()
    asyncio.run(amain())
    print("\nPRESENCE TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
