"""Trusted devices: other NearShare computers that may send without asking.

Two computers are paired once. Both show the PIN of that connection, both
people say that it is the same, and only then does each side keep the
other's long-term public key (Ed25519). From then on each connection
between the two starts with a proof:

  * What is signed is the UKEY2 auth string, 32 bytes that only the two
    ends of this one encrypted session share, with a fixed label and the
    signer's role. A recorded proof is worthless in any other session, one
    passed on by a device in the middle does not match either of its two
    sessions, and a proof cannot be sent back to the one who made it.
  * Next to it is a hint which of the known keys to try. It is a hash that
    includes the auth string: strangers learn neither the key nor whether
    they have met this computer before.

The proof travels in a field that Quick Share does not know and therefore
ignores (protos/nearshare_trust.proto). Leaving the field out, damaging it,
or not knowing the key all have the same result: the person is asked, as
always. Names and addresses never count as proof of anything.

Phones cannot be trusted this way. Quick Share does sign the same kind of
token, but with certificates that only devices of the same Google account,
or contacts, can get from Google's servers and that change every three
days. To everybody else a phone sends random bytes, so there is nothing to
recognise it by that somebody else could not copy.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey, Ed25519PublicKey)
from cryptography.hazmat.primitives.serialization import (Encoding,
                                                          NoEncryption,
                                                          PrivateFormat,
                                                          PublicFormat)

from ..proto import nearshare_trust_pb2 as nt

log = logging.getLogger("nearshare.trust")

VERSION = 1
SENDER, RECEIVER = b"sender", b"receiver"
_LABEL = b"NearShare trusted device v1"
_lock = threading.RLock()


class TrustError(Exception):
    """str(exc) is safe to show to the user."""


@dataclass(frozen=True)
class TrustedDevice:
    key: str    # its public key, base64
    name: str   # what it called itself when it was paired
    label: str  # what the person here calls it
    added: int  # Unix time
    last_used: int = 0


def _message(purpose: bytes, role: bytes, auth_string: bytes,
             public_key: bytes) -> bytes:
    # Every part has a fixed length or is one of our own constants, so the
    # parts cannot be read in two ways.
    assert len(auth_string) == 32 and len(public_key) == 32
    return b"\0".join((_LABEL, purpose, role)) + b"\0" + auth_string + public_key


def _hint(auth_string: bytes, public_key: bytes) -> bytes:
    return hashlib.sha256(_message(b"hint", b"", auth_string, public_key)
                          ).digest()[:16]


def _verify(key: bytes, signature: bytes, message: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(key).verify(signature, message)
        return True
    except (InvalidSignature, ValueError):
        return False


class TrustStore:
    """This computer's key and the devices it trusts, in one file that only
    the user can read. Read afresh for every use: the window, the send
    window and the command line are separate processes."""

    def __init__(self, path: Path | None = None) -> None:
        config = Path(os.environ.get("XDG_CONFIG_HOME")
                      or Path.home() / ".config")
        self.path = path or config / "nearshare" / "trusted-devices.json"
        self.damaged = False

    # -------------------------------------------------------------- file

    def _load(self) -> tuple[Ed25519PrivateKey | None, list[TrustedDevice]]:
        """Nothing at all is trusted if anything in the file is wrong."""
        self.damaged = False
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None, []
        except OSError as exc:
            log.warning("cannot read the trusted devices: %s", exc)
            self.damaged = True
            return None, []
        try:
            with os.fdopen(fd, "rb") as fh:
                if os.fstat(fh.fileno()).st_mode & 0o077:
                    os.fchmod(fh.fileno(), 0o600)
                data = json.loads(fh.read())
            private = Ed25519PrivateKey.from_private_bytes(
                base64.b64decode(data["private_key"], validate=True))
            devices = [TrustedDevice(**entry) for entry in data["devices"]]
            for device in devices:
                Ed25519PublicKey.from_public_bytes(
                    base64.b64decode(device.key, validate=True))
                if not (isinstance(device.name, str)
                        and isinstance(device.label, str)):
                    raise ValueError("a name is not text")
            return private, devices
        except (OSError, ValueError, TypeError, KeyError) as exc:
            # The type only: the message could quote the file.
            log.warning("the list of trusted devices is damaged (%s); "
                        "trusting nobody", type(exc).__name__)
            self.damaged = True
            return None, []

    def _save(self, private: Ed25519PrivateKey,
              devices: list[TrustedDevice]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.damaged:
            os.replace(self.path, self.path.with_suffix(".damaged"))
        raw = private.private_bytes(Encoding.Raw, PrivateFormat.Raw,
                                    NoEncryption())
        data = json.dumps({"private_key": base64.b64encode(raw).decode(),
                           "devices": [asdict(d) for d in devices]}, indent=1)
        tmp = self.path.with_name(f"{self.path.name}.{secrets.token_hex(4)}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        self.damaged = False

    # -------------------------------------------------------------- list

    def devices(self) -> list[TrustedDevice]:
        with _lock:
            return self._load()[1]

    def add(self, public_key: bytes, name: str) -> TrustedDevice:
        with _lock:
            private, devices = self._load()
            key = base64.b64encode(public_key).decode()
            device = TrustedDevice(key, name, name, int(time.time()))
            self._save(private or Ed25519PrivateKey.generate(),
                       [d for d in devices if d.key != key] + [device])
            return device

    def rename(self, key: str, label: str) -> None:
        with _lock:
            private, devices = self._load()
            if private is not None:
                self._save(private, [replace(d, label=label)
                                     if d.key == key else d for d in devices])

    def touch(self, key: str) -> None:
        """It has just been accepted without a question."""
        with _lock:
            private, devices = self._load()
            if private is not None:
                self._save(private, [replace(d, last_used=int(time.time()))
                                     if d.key == key else d for d in devices])

    def remove(self, key: str) -> None:
        with _lock:
            private, devices = self._load()
            if private is not None:
                self._save(private, [d for d in devices if d.key != key])

    def claimed_by(self, name: str) -> TrustedDevice | None:
        """The trusted device that goes by this name, if any. For warnings
        only: a name proves nothing."""
        name = name.casefold()
        return next((d for d in self.devices()
                     if name in (d.name.casefold(), d.label.casefold())), None)

    # ------------------------------------------------------------- proof

    def hello(self, role: bytes, auth_string: bytes,
              pair: bool = False) -> nt.Hello:
        """What this side says about itself in the paired-key step."""
        hello = nt.Hello(version=VERSION)
        if pair:
            hello.pair = True
            return hello
        with _lock:
            private, _devices = self._load()
        if private is not None:
            # Even with an empty list: the others may still trust us.
            public = private.public_key().public_bytes(
                Encoding.Raw, PublicFormat.Raw)
            hello.key_hint = _hint(auth_string, public)
            hello.signature = private.sign(
                _message(b"proof", role, auth_string, public))
        return hello

    def recognise(self, hello: nt.Hello | None, role: bytes,
                  auth_string: bytes) -> TrustedDevice | None:
        """The trusted device that made this proof, in this session and in
        this role, or None."""
        if hello is None or hello.version != VERSION:
            return None
        for device in self.devices():
            key = base64.b64decode(device.key)
            if hmac.compare_digest(_hint(auth_string, key), hello.key_hint):
                if _verify(key, hello.signature,
                           _message(b"proof", role, auth_string, key)):
                    return device
                log.warning("a proof for a trusted device did not verify")
                return None
        return None

    # ----------------------------------------------------------- pairing

    def pairing_answer(self, role: bytes, auth_string: bytes) -> nt.PairingAnswer:
        with _lock:
            private, devices = self._load()
            if private is None:
                private = Ed25519PrivateKey.generate()
                self._save(private, devices)
        public = private.public_key().public_bytes(Encoding.Raw,
                                                   PublicFormat.Raw)
        return nt.PairingAnswer(
            agreed=True, public_key=public,
            signature=private.sign(
                _message(b"pair", role, auth_string, public)))

    def accept_pairing(self, answer: nt.PairingAnswer, role: bytes,
                       auth_string: bytes, name: str) -> TrustedDevice:
        """Keep the other side's key. Only after both people agreed."""
        if not answer.agreed:
            raise TrustError("the other side did not agree")
        key = answer.public_key
        if len(key) != 32 or not _verify(
                key, answer.signature,
                _message(b"pair", role, auth_string, key)):
            raise TrustError("the other device's key could not be checked")
        return self.add(key, name)


# ------------------------------------------------- the added protobuf field

def attach(frame_bytes: bytes, hello: nt.Hello) -> bytes:
    """Put a Hello into a serialized paired-key frame."""
    from ..proto import wire_format_pb2 as wf
    extra = nt.Frame()
    extra.v1.paired_key_encryption.nearshare.CopyFrom(hello)
    # Two serialized messages after each other are one merged message.
    # Parsed and written once more, so that nobody else has to know that;
    # the runtime keeps fields it does not know.
    merged = wf.Frame.FromString(frame_bytes + extra.SerializeToString())
    return merged.SerializeToString()


def extract(frame_bytes: bytes) -> nt.Hello | None:
    """The Hello in a received paired-key frame, if there is one."""
    pke = nt.Frame.FromString(frame_bytes).v1.paired_key_encryption
    return pke.nearshare if pke.HasField("nearshare") else None
