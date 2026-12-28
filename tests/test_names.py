"""The names a phone gets to see, within what a phone accepts.

Android drops a device whose name is longer than 32 bytes of UTF-8, with
nothing but a line in its own log. A laptop called
"asha@asha-ThinkPad-E14-Gen-7-office" never appeared.

Run:  .venv/bin/python -m tests.test_names
"""

from __future__ import annotations

import asyncio
import base64
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

from nearshare.core import mdns, names
from nearshare.core.connection import (Events, OutboundConnection,
                                       announced_filename, build_endpoint_info,
                                       read_frame)
from nearshare.core.names import MAX_ANNOUNCED_BYTES, default_name, shorten
from nearshare.proto import offline_wire_formats_pb2 as ow
from nearshare.proto import wire_format_pb2 as wf

FAMILY = "\U0001F468\u200d\U0001F469\u200d\U0001F467\u200d\U0001F466"
FLAG = "\U0001F1EE\U0001F1F3"
THUMB = "\U0001F44D\U0001F3FD"
LONG = ("asha@asha-ThinkPad-E14-Gen-7-office", "x" * 33, "é" * 40,
        "திவாகரின் மடிக்கணினி எண் ஏழு", FAMILY * 3, FLAG * 9, THUMB * 9,
        "e" + "\u0301" * 60, "a" * 300)


def phone_parses(info: bytes) -> str:
    """Google's Advertisement::FromEndpointInfo, with Android's limit."""
    assert len(info) >= 17 and not info[0] & 0x10
    length = info[17]
    assert 0 < length <= 32, f"a phone ignores a name of {length} bytes"
    assert len(info) - 18 >= length
    return info[18:18 + length].decode("utf-8")  # strict


def test_limit() -> None:
    assert MAX_ANNOUNCED_BYTES == 32
    assert shorten("a" * 32) == "a" * 32
    assert shorten("a" * 33) == "a" * 32
    exact = "abcdefgh-abcdefgh-abcdefgh-abcde"
    assert len(exact) == 32 and shorten(exact) == exact
    assert len(shorten(exact + "f").encode()) <= 32
    for name in (*LONG, "short", "", "\u202e\x1b", "\U0001F389"):
        assert phone_parses(build_endpoint_info(name))
    print("32 bytes pass, 33 are shortened, never empty")


def test_whole_characters() -> None:
    # A Tamil letter keeps its vowel sign or virama.
    tamil = "கணினி மொழி தமிழ்"
    for size in range(3, 60):
        short = shorten(tamil, size)
        rest = tamil[len(short):]
        assert not rest or not names.unicodedata.category(rest[0]).startswith("M"), \
            (size, short)
    assert shorten(FAMILY * 3) == FAMILY, "25 bytes each"
    assert shorten(FLAG * 9) == FLAG * 4, "8 bytes each"
    assert shorten(THUMB * 9) == THUMB * 4
    assert shorten("x" * 31 + "é") == "x" * 31
    assert shorten("x" * 31 + "e\u0301") == "x" * 31, "half an accent"
    # Whole words, where that costs little.
    assert shorten("asha-development-workstation-number-7") == \
        "asha-development-workstation"
    assert shorten("A Very Long Name for a Small Computer") == \
        "A Very Long Name for a Small"
    print("letters, accents, flags and joined emoji stay whole")


def test_default() -> None:
    def named(host: str, info: str | None = None) -> str:
        read = mock.Mock(side_effect=FileNotFoundError) if info is None \
            else mock.Mock(return_value=info)
        with mock.patch.object(names.socket, "gethostname", return_value=host), \
                mock.patch.object(names.Path, "read_text", read):
            return default_name()

    assert named("asha-ThinkPad-E14-Gen-7") == "asha-ThinkPad-E14-Gen-7"
    assert named("box.example.org") == "box"
    assert named("box", 'CHASSIS=laptop\nPRETTY_HOSTNAME="Asha\'s Laptop"\n') \
        == "Asha's Laptop"
    assert named("box", 'PRETTY_HOSTNAME=""\n') == "box"
    for host in ("", "localhost", "localhost.localdomain"):
        assert named(host) == "Linux computer"
    assert len(named("h" * 63).encode()) == 32
    print("default name: the computer's own, never empty, never too long")


async def test_what_goes_out() -> None:
    """The bytes themselves: announcement and connection request."""
    path = Path(tempfile.mkdtemp()) / "a.txt"
    path.write_text("x")
    for name in LONG:
        with mock.patch.object(mdns, "AsyncZeroconf") as zeroconf:
            zeroconf.return_value.async_register_service = mock.AsyncMock()
            advertiser = mdns.Advertiser(name, "ABCD", 1)
            await advertiser.start()
            record = advertiser._info.properties[b"n"].decode()
        phone_parses(base64.urlsafe_b64decode(record + "=" * (-len(record) % 4)))

        got: asyncio.Future = asyncio.get_running_loop().create_future()

        async def phone(reader, writer, got=got) -> None:
            got.set_result(await read_frame(reader))
            writer.close()  # as a phone does that cannot parse it

        server = await asyncio.start_server(phone, "127.0.0.1", 0)
        errors: list[str] = []
        conn = OutboundConnection(
            "127.0.0.1", server.sockets[0].getsockname()[1],
            Events(on_error=lambda _d, e, errors=errors: errors.append(e)),
            name, [path])
        try:
            await conn.run()
            raise AssertionError("must fail")
        except ConnectionError:
            pass
        server.close()
        request = ow.OfflineFrame.FromString(await got).v1.connection_request
        seen = phone_parses(request.endpoint_info)
        assert request.endpoint_name == seen
        # And the window says something of use.
        assert "did not answer" in errors[0] and "Wi-Fi" in errors[0], errors
    print("announcement and connection request: within the limit")


def test_file_names() -> None:
    """Google's EnsureValidPayloadTransferFrame refuses these in names."""
    for name in ("12:30.png", "a\\b", "x/y", "a\0b", os.fsdecode(b"caf\xe9.txt")):
        safe = announced_filename(name)
        assert safe and not any(c in safe for c in ":/\\\0"), safe
        frame = OutboundConnection._file_chunk_frame(1, 1, 0, b"x", name, False)
        assert frame.v1.payload_transfer.payload_header.file_name == safe
        frame.SerializeToString()
        wf.FileMetadata(name=safe)
    for name in ("photo.jpg", "விடுமுறை.jpg", ".bashrc", "a b (1).txt"):
        assert announced_filename(name) == name
    print("file names: nothing in them that a phone refuses")


def main() -> int:
    test_limit()
    test_whole_characters()
    test_default()
    test_file_names()
    asyncio.run(test_what_goes_out())
    print("\nNAME TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
