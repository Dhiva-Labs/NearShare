"""Sending by QR code: a phone scans the code and becomes the receiver,
without having been visible to others first.

The code is a link that Quick Share on the phone understands,

    https://quickshare.google/qrcode#key=<base64url>

where the key is 00 00, followed by a compressed P-256 public key (33
bytes). Three things are derived from it or belong to it:

  * the advertising token, HKDF-SHA256(key, no salt, "advertisingContext",
    16 bytes). A phone that is visible puts it, as it is, into a record of
    type 1 at the end of its mDNS endpoint info;
  * the name key, the same with "encryptionKey". A phone that is not
    visible puts its name there instead: a 12-byte nonce, then AES-GCM,
    with the token as additional data;
  * the private key. The sender signs the UKEY2 auth string with it (ECDSA
    with SHA-256, r and s as 32 bytes each) in qr_code_handshake_data, so
    that the phone knows it is talking to the computer whose code it
    scanned, and not to someone in between.

Sources: the protocol notes of NearDrop (Unlicense), the record types and
the frame's field in Google's own Nearby sources (Apache-2.0), and, to
cross-check, pyquickshare (MIT). No code was taken from any of them.

What this does not give: a proof, inside the session, that the *receiver*
scanned the code. Google's description says there is one, but not how it is
computed. The record is all there is, and everybody on the network can read
and repeat a record. Therefore: a new key for every code, valid for a short
time and for one device; and as soon as a second address answers with the
same record, nothing is sent to anyone.
"""

from __future__ import annotations

import base64
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import \
    decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import (Encoding,
                                                          PublicFormat)

URL = "https://quickshare.google/qrcode#key="
VALID_SECONDS = 120.0
# After the first device has answered, how long to wait for a second one.
SETTLE_SECONDS = 1.5
# How long the device that scanned it waits for its files at most.
CHOOSING_SECONDS = 600.0
# How long it may be missing meanwhile before it counts as gone.
GONE_SECONDS = 4.0


class QrError(Exception):
    """str(exc) is safe to show to the user."""


def _derive(key: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=16, salt=None,
                info=info).derive(key)


class QrGone(QrError):
    """The phone scanned the code, and left before it got its files."""


class QrInvitation:
    """One code on the screen: one key, one receiver, two minutes."""

    def __init__(self) -> None:
        self._private: ec.EllipticCurvePrivateKey | None = \
            ec.generate_private_key(ec.SECP256R1())
        public = self._private.public_key().public_bytes(
            Encoding.X962, PublicFormat.CompressedPoint)
        # The first byte says which of the two points with this x it is;
        # leaving that out makes every second signature fail on the phone.
        self.key = b"\0\0" + public
        self.url = URL + base64.urlsafe_b64encode(self.key).decode().rstrip("=")
        self._token = _derive(self.key, b"advertisingContext")
        self._name_key = _derive(self.key, b"encryptionKey")
        self._deadline = time.monotonic() + VALID_SECONDS
        self._claimed = False
        self.hosts: set[str] = set()  # who has answered with our record

    # ------------------------------------------------------------ validity

    @property
    def expired(self) -> bool:
        return time.monotonic() >= self._deadline

    @property
    def usable(self) -> bool:
        """Whether an answer to this code still counts."""
        return self._private is not None and not self._claimed \
            and not self.expired

    def close(self) -> None:
        """The code is no longer shown: forget the key."""
        self._private = None

    def claim(self) -> None:
        """Take the code for the one device that answered."""
        self.check_single()
        if not self.usable:
            raise QrError("this code is no longer valid; show a new one")
        # From here on only this one device counts, and there is the time a
        # person needs to choose files.
        self._claimed = True
        self._deadline = time.monotonic() + CHOOSING_SECONDS

    def check_single(self) -> None:
        if len(self.hosts) > 1:
            raise QrError("more than one device answered to this code; "
                          "nothing was sent. Show a new one and let only one "
                          "device scan it")

    # -------------------------------------------------------------- answers

    def read(self, record: bytes | None) -> str | None:
        """None if this record is not an answer to our code; else the name
        in it, or "" if the device shows its name openly."""
        if not record:
            return None
        if record == self._token:
            return ""
        if len(record) <= 12 + 16:
            return None
        try:
            name = AESGCM(self._name_key).decrypt(record[:12], record[12:],
                                                  self._token)
            return name.decode("utf-8")
        except (InvalidTag, UnicodeDecodeError):
            return None

    def sign(self, auth_string: bytes) -> bytes:
        """Prove to the phone that this computer showed the code. Once:
        afterwards the key is gone."""
        if self._private is None or not self._claimed or self.expired:
            raise QrError("this code is no longer valid; show a new one")
        r, s = decode_dss_signature(self._private.sign(
            auth_string, ec.ECDSA(hashes.SHA256())))
        self._private = None
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")
