"""Persistent cache of peer device names learned from real transfers.

Phones hide their user-set name in mDNS advertisements unless visibility
is "Everyone" (Android privacy behaviour), so discovery often only knows
"Phone (A1B2)". But every inbound transfer hands us the sender's real
name in its ConnectionRequest endpoint info. Remember it, keyed by IP —
the only stable-ish identifier across sessions on a home LAN (endpoint
ids are re-randomised constantly, by design).

Stored as JSON at ~/.config/nearshare/known_devices.json.
"""

from __future__ import annotations

import json
import socket
import unicodedata
import logging
import os
import threading
from pathlib import Path

log = logging.getLogger("nearshare.names")

MAX_LEARNED = 200

# Android ignores a device whose name takes more bytes than this, without a
# word to anybody (kNearbyShareDeviceNameMaxLength in Google's sources).
MAX_ANNOUNCED_BYTES = 32

_lock = threading.Lock()
_cache: dict[str, str] | None = None
_cache_stamp: tuple[int, int] | None = None


def _path() -> Path:
    config = os.environ.get("XDG_CONFIG_HOME",
                            str(Path.home() / ".config"))
    return Path(config) / "nearshare" / "known_devices.json"


def _load() -> dict[str, str]:
    global _cache, _cache_stamp
    # `nearshare rename` writes the file from another process.
    try:
        stat = _path().stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        stamp = None
    if _cache is None or stamp != _cache_stamp:
        _cache_stamp = stamp
        try:
            loaded = json.loads(_path().read_text())
        except (OSError, ValueError):
            loaded = {}
        # Keep only what this module writes; a damaged file must not stop
        # discovery from working.
        _cache = {ip: entry for ip, entry in loaded.items()
                  if isinstance(_entry_name(entry), str)
                  } if isinstance(loaded, dict) else {}
    return _cache


def _entry_name(entry) -> str:
    """Entries are either a bare string (learned) or {name, manual}."""
    return entry.get("name") if isinstance(entry, dict) else entry


def lookup(ip: str) -> str | None:
    with _lock:
        entry = _load().get(ip)
        return _entry_name(entry) if entry else None


def all_names() -> dict[str, str]:
    with _lock:
        return {ip: _entry_name(e) for ip, e in _load().items()}


def _save(cache: dict) -> None:
    global _cache_stamp
    try:
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(cache, indent=1))
        os.replace(tmp, path)
        stat = path.stat()
        _cache_stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError as exc:
        log.warning("could not persist device names: %s", exc)


def remember(ip: str, name: str, manual: bool = False) -> None:
    """Record a device name.

    Learned names (manual=False) come from a device introducing itself
    during a transfer. A name the user set by hand always wins — a later
    transfer must not silently undo `nearshare rename`.
    """
    if not name or name == "Unknown device" or ip.startswith("127."):
        return
    with _lock:
        cache = _load()
        existing = cache.get(ip)
        if isinstance(existing, dict) and existing.get("manual") \
                and not manual:
            return  # user-set name wins over a learned one
        if _entry_name(existing) == name and \
                bool(isinstance(existing, dict) and
                     existing.get("manual")) == manual:
            return
        cache.pop(ip, None)  # re-insert last: the oldest are dropped first
        cache[ip] = {"name": name, "manual": True} if manual else name
        for old in [k for k, e in cache.items()
                    if not isinstance(e, dict)][:-MAX_LEARNED]:
            del cache[old]
        _save(cache)
        log.info("%s device name %r for %s",
                 "set" if manual else "learned", name, ip)


def forget(ip: str) -> bool:
    with _lock:
        cache = _load()
        if cache.pop(ip, None) is None:
            return False
        _save(cache)
        return True


# ------------------------------------------------- this computer's own name

def _characters(text: str) -> list[str]:
    """What a reader sees as one character each: a letter with its vowel
    signs and accents, a flag, an emoji with skin colour or joined from
    several. Not all of Unicode's rules, but never less than needed to
    keep these whole."""
    out: list[str] = []
    for char in text:
        code = ord(char)
        joins = bool(out) and (
            unicodedata.category(char) in ("Mn", "Mc", "Me")
            or char == "\u200d" or out[-1].endswith("\u200d")
            or 0x1F3FB <= code <= 0x1F3FF      # skin colours
            or 0xE0020 <= code <= 0xE007F      # subdivision flags
            or (0x1F1E6 <= code <= 0x1F1FF and len(out[-1]) == 1
                and 0x1F1E6 <= ord(out[-1]) <= 0x1F1FF))
        if joins:
            out[-1] += char
        else:
            out.append(char)
    return out


def shorten(name: str, max_bytes: int = MAX_ANNOUNCED_BYTES) -> str:
    """The name as other devices get to see it: at most max_bytes of
    UTF-8, whole characters only, and whole words where that costs
    little. Can be empty if there is nothing printable in it."""
    name = " ".join("".join(
        c for c in name if c.isspace() or c in "\u200c\u200d"
        or unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Zl", "Zp")
        or 0xE0020 <= ord(c) <= 0xE007F).split())
    if len(name.encode()) <= max_bytes:
        return name
    kept = ""
    for character in _characters(name):
        if len((kept + character).encode()) > max_bytes:
            break
        kept += character
    # "my-long-computer-na" -> "my-long-computer"
    if name[len(kept)] not in " -_.@":
        cut = max(kept.rfind(c) for c in " -_.@")
        if len(kept[:max(cut, 0)].encode()) >= max_bytes * 2 // 3:
            kept = kept[:cut]
    return kept.rstrip(" -_.@(\u200d")


def default_name() -> str:
    """The computer's own name: the one given in the system settings, else
    the host name. Never empty and never too long for a phone."""
    pretty = ""
    try:
        for line in Path("/etc/machine-info").read_text().splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "PRETTY_HOSTNAME":
                pretty = value.strip().strip("\"'")
    except (OSError, UnicodeDecodeError):
        pass  # not set, or not readable in a sandbox
    host = socket.gethostname().split(".")[0]
    if host == "localhost":
        host = ""
    return shorten(pretty) or shorten(host) or "Linux computer"
