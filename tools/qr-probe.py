#!/usr/bin/env python3
"""Find out what a real phone answers after scanning a QR code.

    tools/qr-probe.py          (from a checkout set up as in README.md)

Shows a code in the terminal, sends a one-line text file that it makes
itself to the phone that scans it, and prints what the phone put into
qr_code_handshake_data. Google's description says that this proves that the
phone scanned the code ("an HKDF of the connection token and of the UKEY2
token"), but not how it is computed; without that, NearShare cannot check
it (see nearshare/core/qr.py). The likely ways are tried here and one that
fits is named. What is printed belongs to this one code and is worthless
afterwards.
"""

from __future__ import annotations

import asyncio
import itertools
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import nearshare.__main__  # noqa: E402,F401  (makes gi importable)
from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.kdf.hkdf import HKDF  # noqa: E402

import nearshare.core.connection as connection  # noqa: E402
from nearshare.core.connection import Events  # noqa: E402
from nearshare.core.qr import QrInvitation  # noqa: E402
from nearshare.core.service import NearShareService  # noqa: E402
from nearshare.proto import wire_format_pb2 as wf  # noqa: E402
from nearshare.ui.qrcode import make_qr_matrix  # noqa: E402


def show(url: str) -> None:
    rows = make_qr_matrix(url)
    size = len(rows) + 8
    grid = [[False] * size for _ in range(size + size % 2)]
    for r, row in enumerate(rows):
        grid[r + 4][4:4 + len(row)] = row
    for upper, lower in zip(grid[::2], grid[1::2]):
        print("\033[30;107m" + "".join(
            "█" if u and d else "▀" if u else "▄" if d else " "
            for u, d in zip(upper, lower)) + "\033[0m")


def explain(answer: bytes, code: QrInvitation, auth_string: bytes) -> str:
    parts = {"token": code._token, "name key": code._name_key,
             "key": code.key, "auth string": auth_string, "nothing": b""}
    for (a, ikm), (b, salt), (c, info) in itertools.product(parts.items(),
                                                            repeat=3):
        if ikm and HKDF(hashes.SHA256(), len(answer), salt or None,
                        info).derive(ikm) == answer:
            return f"HKDF-SHA256(key={a}, salt={b}, info={c})"
    return "none of the likely formulas fits"


async def main() -> None:
    code = QrInvitation()
    seen: list[tuple[bytes, bytes]] = []
    real = connection._ConnectionBase._recv_bytes

    async def listen(self, *args):
        data = await real(self, *args)
        pke = wf.Frame.FromString(data).v1
        if pke.HasField("paired_key_encryption"):
            seen.append((pke.paired_key_encryption.qr_code_handshake_data,
                         self._auth_string))
        return data

    connection._ConnectionBase._recv_bytes = listen
    path = Path(tempfile.mkdtemp()) / "NearShare test.txt"
    path.write_text("This phone scanned the test code.\n")
    service = NearShareService(events=Events(
        on_pin=lambda _d, pin: print(f"PIN {pin}")))
    await service.browser.start()
    show(code.url)
    print("Scan this with the phone and open the link. Same Wi-Fi, please.")
    try:
        await service.send_by_code(
            code, [path], "probe",
            lambda peer: print(f"Scanned by {peer.device_name!r}"))
        print("Sent.")
    except Exception as exc:
        print(f"Not sent: {exc}")
    finally:
        await service.browser.stop()
    if not seen:
        print("The phone never got as far as answering.")
    for answer, auth_string in seen:
        print(f"Answer: {len(answer)} bytes {answer.hex()}")
        if answer:
            print(f"  code        {code.key.hex()}")
            print(f"  auth string {auth_string.hex()}")
            print(f"  {explain(answer, code, auth_string)}")


if __name__ == "__main__":
    asyncio.run(main())
