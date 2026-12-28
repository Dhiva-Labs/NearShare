# NearShare for Linux

[![CI (x64 + arm64)](https://github.com/Dhiva-Labs/NearShare/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Dhiva-Labs/NearShare/actions/workflows/ci.yml)
![Linux x64 | arm64](https://img.shields.io/badge/Linux-x64%20%7C%20arm64-informational?logo=linux&logoColor=white)
![Linux: deb | rpm | Arch | Flatpak | Snap](https://img.shields.io/badge/Linux-deb%20%7C%20rpm%20%7C%20Arch%20%7C%20Flatpak%20%7C%20Snap-informational?logo=linux&logoColor=white)

A Linux desktop client for Quick Share (formerly Nearby Share): send files to
and receive files from Android, Windows and other Linux machines over the
local network, from a GTK4 app, a CLI or the Files right-click menu.

This is an **unofficial, independent** implementation. It is not affiliated
with or endorsed by Google or Samsung (see
[Trademarks and credits](#trademarks-and-credits)). It speaks the Quick Share
wire protocol itself, written from public and community-reverse-engineered
documentation, so it interoperates with:

- **Android** Quick Share
- **Windows** Quick Share
- **macOS** NearDrop
- **itself**, Linux to Linux

**Documentation:** step-by-step guides at [learn.dhivalabs.com](https://learn.dhivalabs.com/apps/nearshare/): [install](https://learn.dhivalabs.com/apps/nearshare/install) · [beginner guide](https://learn.dhivalabs.com/apps/nearshare/getting-started) · [troubleshooting](https://learn.dhivalabs.com/apps/nearshare/faq). New to the topic? Try the [Networking and SSH](https://learn.dhivalabs.com/tracks/networking/) learning track.

No cables, no cloud account, no companion app on the phone: just a shared
WiFi network (or NearShare's own experimental hotspot, see [Direct
mode](#direct-mode-experimental)) and a 4-digit PIN you confirm on both
screens.

174 weekly active devices on the Snap Store (December 2026), per the
publisher's Snap Store dashboard.

![The NearShare window: devices nearby around this computer, each with its own shape and colour](docs/screenshots/nearshare-devices.png)

## Try it

```bash
sudo snap install nearshare
nearshare gui
```

More options (Debian/Ubuntu PPA, from source) are under [Install](#install).

## Engineering highlights

- **UKEY2 key exchange and SecureMessage crypto, implemented directly.**
  P256_SHA512 commitment handshake, the HKDF key schedule, per-direction
  AES-256-CBC + HMAC-SHA256 framing with an enforced sequence number, and
  the 4-digit PIN derivation: [nearshare/core/crypto.py](nearshare/core/crypto.py).
- **Two discovery paths.** mDNS advertise and browse on Google's Nearby
  service type ([mdns.py](nearshare/core/mdns.py)), plus a BLE wake-up beacon
  and scanner through BlueZ's D-Bus API, with automatic fallback to
  mDNS-only when Bluetooth is unavailable ([ble.py](nearshare/core/ble.py)).
- **Hardened file receive.** Peer-supplied filenames are reduced to a safe
  basename, files are created with `O_EXCL|O_NOFOLLOW` so a symlink planted in
  the download directory is not followed, declared sizes are checked against
  free space, and what a device can make this computer hold, open or ask
  about before anyone has accepted is limited, per address and in total
  ([connection.py](nearshare/core/connection.py),
  [service.py](nearshare/core/service.py)). Covered by
  [tests/test_security.py](tests/test_security.py) and
  [tests/test_hostile_peer.py](tests/test_hostile_peer.py).
- **UI-free protocol library.** `nearshare/core/` has no GTK or CLI imports;
  the GUI, the CLI and the tests all drive the same code.
- **End-to-end tests without a phone.**
  [tests/test_loopback.py](tests/test_loopback.py) runs a full transfer
  (handshake, introduction, chunked encrypted files, matching PIN and hashes)
  on one machine; [tests/test_payload_routing.py](tests/test_payload_routing.py)
  drives the receiver with a scripted fake sender through interleaved files,
  duplicate chunks and mid-transfer cancel.
- **CI on x64 and arm64** ([.github/workflows/ci.yml](.github/workflows/ci.yml)):
  runs the tests and builds the `.deb`, the snaps and the
  rpm, Arch and Flatpak packages on their own distributions.

## Status and limits

NearShare is usable but has not had an independent security or cryptography
review, and the protocol is reverse-engineered, so a change on Google's side
can break interoperability. It is distributed through the Snap Store, the
Dhiva Labs PPA and [GitHub releases](https://github.com/Dhiva-Labs/NearShare/releases)
(`.deb`, `.rpm`, Arch, Flatpak and snap files with checksums). See [Limitations](#limitations)
and [Security notes](#security-notes).

## Contents

- [Try it](#try-it)
- [Engineering highlights](#engineering-highlights)
- [Status and limits](#status-and-limits)
- [Working principle](#working-principle)
- [Install](#install)
- [Usage](#usage)
- [Trusted devices](#trusted-devices)
- [Direct mode (experimental)](#direct-mode-experimental)
- [Limitations](#limitations)
- [Security notes](#security-notes)
- [Development and tests](#development-and-tests)

## Working principle

Everything below lives in `nearshare/core/` — a UI-free library with no
GTK or CLI imports, so the same protocol implementation backs the GUI,
the CLI, and the loopback test (`tests/test_loopback.py`).

### 1. Discovery — mDNS (`nearshare/core/mdns.py`)

NearShare advertises (and browses for) the DNS-SD service type
`_FC9F5ED42C8A._tcp.local.` — that hex string is Google's Nearby
Connections service ID. Two pieces of the advertisement matter:

- **Instance name**: base64url of 10 bytes — a PCP byte (`0x23`,
  P2P_CLUSTER), the 4-character random endpoint ID, a 3-byte service-ID
  hash, and 2 zero bytes. See `mdns.encode_instance_name`.
- **TXT record `n`**: base64url of the *endpoint info* blob — a flags
  byte (device type in bits 1-3), 16 random bytes, then a
  length-prefixed UTF-8 device name. See
  `connection.build_endpoint_info` / `parse_endpoint_info`.

Android's Quick Share sheet (sending *or* receiving) browses this
service type once it's open on screen. `mdns.Advertiser` and
`mdns.Browser` wrap `zeroconf`'s async API for the advertise and browse
sides respectively.

### 1a. BLE trigger advertising (`nearshare/core/ble.py`)

**Both directions are covered.** Alongside the advertiser, `BleScanner`
passively listens (BlueZ `StartDiscovery`, LE transport, filtered to
UUID `0xFE2C`) for the same beacon coming *from* other devices. When a
nearby phone opens its share sheet or receive screen, NearShare knows
Quick Share activity is happening around it: the app's device list gets
a live "activity nearby" signal (`ble_activity_nearby` in
`nearshare status --json`), and if you're currently hidden you get a
desktop notification offering to turn visibility on. The beacon itself
carries no address, so the actual device still appears via mDNS —
BLE answers *"is someone around?"*, mDNS answers *"who and where"*.


Real Quick Share doesn't wait for the share sheet to be open on the
*other* device — it wakes it up first with a low-power Bluetooth LE
advertisement, then does the actual discovery/transfer over mDNS+TCP as
above. NearShare now does the same: while visible, `BleAdvertiser`
broadcasts a static BLE service-data payload on UUID `0xFE2C` (the same
trigger `rnearshare` uses) via BlueZ's `LEAdvertisingManager1` D-Bus
API. The payload carries no identity of its own — it's purely a nudge
that tells a nearby Android phone "something here speaks Quick Share,
go look at mDNS", which is what makes this machine show up in the
phone's Nearby Share sheet proactively instead of only when the phone
happens to be actively browsing.

This requires BlueZ and a Bluetooth adapter with LE advertising
support. When either is missing (no adapter, BlueZ not running, no
permission to the system bus), `BleAdvertiser.start()` raises
`BleUnavailable`, `NearShareService.ble_status` becomes
`"unavailable: <reason>"`, and NearShare **falls back to mDNS-only**
automatically — visibility, sending, and receiving all keep working
exactly as before BLE existed, just without the proactive wake-up (see
[Limitations](#limitations)). `nearshare status`'s `ble` field and a
banner in the GUI both surface this state.

### 2. Transport — TCP with length-prefixed frames

Once a peer is chosen, we open a plain TCP connection to its advertised
`host:port`. Every message on the wire, from here until disconnection,
is a protobuf blob wrapped in a 4-byte big-endian length prefix —
`connection.read_frame` / `write_frame`. Nothing below this line is
ever sent unframed.

### 3. Connection handshake — `ConnectionRequest` / `ConnectionResponse`

The initiator sends a plaintext `OfflineFrame` of type
`CONNECTION_REQUEST` carrying its endpoint ID, name, and the same
endpoint-info blob used in mDNS. This is the last plaintext frame that
carries anything peer-identifying before encryption keys exist.

### 4. Key exchange — UKEY2 (`nearshare/core/crypto.py`)

`Ukey2Client` (initiator) and `Ukey2Server` (receiver) run Google's
UKEY2 handshake using the `P256_SHA512` cipher:

1. **CLIENT_INIT** — the initiator generates a P-256 keypair, but sends
   only a *commitment*: `SHA512(CLIENT_FINISH)`, i.e. the hash of a
   message it hasn't sent yet. This is what stops a man-in-the-middle
   from swapping public keys after seeing the response.
2. **SERVER_INIT** — the receiver replies with its own P-256 public key.
3. **CLIENT_FINISH** — the initiator now reveals the message it
   committed to, containing its actual public key. The receiver
   recomputes `SHA512(CLIENT_FINISH)` and checks it against the earlier
   commitment (`Ukey2Server.handle_client_finish`) before trusting it.

Both sides now run ECDH over P-256 and derive everything else via
HKDF-SHA256 (`crypto._derive_session_keys`):

```
dhs         = SHA256(ECDH shared x-coordinate)
auth_string = HKDF(ikm=dhs, salt="UKEY2 v1 auth", info=CLIENT_INIT‖SERVER_INIT)
next_secret = HKDF(ikm=dhs, salt="UKEY2 v1 next", info=CLIENT_INIT‖SERVER_INIT)
client_key  = HKDF(ikm=next_secret, salt=SHA256("D2D"), info="client")
server_key  = HKDF(ikm=next_secret, salt=SHA256("D2D"), info="server")
enc_key(k)  = HKDF(ikm=k, salt=SHA256("SecureMessage"), info="ENC:2")
sig_key(k)  = HKDF(ikm=k, salt=SHA256("SecureMessage"), info="SIG:1")
```

`client_key`/`server_key` become each direction's AES-256-CBC encrypt
key and HMAC-SHA256 sign key (`enc_key`/`sig_key` applied per
direction) — so the initiator's outbound traffic is encrypted with
`client_key`-derived keys and decrypted with `server_key`-derived keys,
and vice versa on the receiver.

`auth_string` is also run through a small polynomial hash
(`crypto.pin_code`, matching Android's exact algorithm) to produce the
**4-digit PIN** shown on both screens. Because it's derived from the
Diffie-Hellman secret itself, matching PINs is proof the ECDH wasn't
intercepted — this is NearShare's only identity verification (see
[Security notes](#security-notes)).

From here, `crypto.D2DCipher` wraps every frame as a securegcm
`SecureMessage`: an `AES-256-CBC(IV, DeviceToDeviceMessage{seq, frame})`
body plus an `HMAC-SHA256` signature, with a strictly incrementing
per-direction sequence number that `D2DCipher.decrypt` enforces.

### 5. Connection response + paired-key fallback

Both sides exchange plaintext `CONNECTION_RESPONSE` frames (must be
`ACCEPT`), then move to encrypted `OfflineFrame`s. Real Quick Share
supports "paired key" trust — devices that share a Google account skip
PIN confirmation. NearShare holds no Google account certificates, so
it always sends a `PairedKeyEncryption` frame with random signed data
and then reports `PairedKeyResult.UNABLE` (see
`InboundConnection._handshake` / `OutboundConnection._handshake`) —
exactly what NearDrop does. The peer falls back to PIN-based
verification, which is what NearShare relies on for every transfer.

### 6. Introduction and transfer

The sender sends an `Introduction` sharing-layer frame listing every
file (name, size, MIME type, a random 64-bit payload ID). The receiver
surfaces this as a `TransferRequest` (device name, PIN, files) via the
`Events.on_transfer_request` callback; a human accepts or declines by
comparing the PIN on both screens. A `Response` frame carries the
verdict back.

On accept, file bytes travel as `PAYLOAD_TRANSFER` frames of type
`FILE`, chunked at 512 KiB (`connection.CHUNK_SIZE`) with an offset and
a `LAST_CHUNK` flag on the final piece — `OutboundConnection._send_file`
/ `InboundConnection._receive_payloads`. Small control messages
(paired-key frames, the introduction/response themselves) use the same
`PAYLOAD_TRANSFER` mechanism but with payload type `BYTES` instead of
`FILE` (`_ConnectionBase._send_sharing_frame` / `_recv_sharing_frame`).
A background task sends `KEEP_ALIVE` frames every 10 s
(`KEEP_ALIVE_INTERVAL`); 30 s without any frame
(`KEEP_ALIVE_TIMEOUT`) is treated as a dead connection. Either side can
end the session cleanly with a `DISCONNECTION` frame.

### Sequence diagram

```mermaid
sequenceDiagram
    participant S as Sender
    participant R as Receiver

    Note over S,R: Discovery (mdns.py)
    R->>S: mDNS advertise (_FC9F5ED42C8A._tcp, TXT n=endpoint-info)
    S->>R: TCP connect to advertised host:port

    Note over S,R: Connection handshake (connection.py)
    S->>R: OfflineFrame CONNECTION_REQUEST (endpoint id/name/info)

    Note over S,R: UKEY2 key exchange (crypto.py)
    S->>R: Ukey2Message CLIENT_INIT (P256_SHA512 commitment)
    R->>S: Ukey2Message SERVER_INIT (P-256 public key)
    S->>R: Ukey2Message CLIENT_FINISH (reveals public key + commitment check)
    Note over S,R: both derive dhs, auth_string (-> PIN), D2D + SecureMessage keys

    S->>R: OfflineFrame CONNECTION_RESPONSE (ACCEPT)
    R->>S: OfflineFrame CONNECTION_RESPONSE (ACCEPT)

    Note over S,R: Encrypted from here (SecureMessage/AES-256-CBC+HMAC-SHA256)
    S->>R: PairedKeyEncryption (random signed data)
    R->>S: PairedKeyEncryption (random signed data)
    S->>R: PairedKeyResult UNABLE
    R->>S: PairedKeyResult UNABLE

    S->>R: Frame INTRODUCTION (file names/sizes/mime)
    Note over R: shows PIN + files, human accepts/declines
    R->>S: Frame RESPONSE (ACCEPT)

    loop each file, 512 KiB chunks
        S->>R: PAYLOAD_TRANSFER FILE (offset, bytes)
    end
    S->>R: PAYLOAD_TRANSFER FILE (LAST_CHUNK)

    S->>R: OfflineFrame DISCONNECTION
```

## Install

Target platform: Ubuntu 24.04 and later / GNOME, on x86-64 (amd64) and
ARM64 (aarch64) machines alike. The application is pure Python, so the code is
the same on both; only the snap's compiled dependencies differ per
architecture.

### Packages

**Snap**, built for `amd64` and `arm64`:

```bash
sudo snap install nearshare
sudo snap connect nearshare:bluez            # optional: Bluetooth LE beacon
sudo snap connect nearshare:network-manager  # optional: Direct mode
```

The app lists these two commands, each with a copy button, until the
interfaces are connected. A third one adds "Send with NearShare" to the
right-click menu, see [Right-click sharing](#right-click-sharing).

**Debian package** from the Dhiva Labs PPA, built for Ubuntu 24.04, 26.04
and 26.10. It is `Architecture: all`, so one package serves both `amd64`
and `arm64`, and it also adds "Send with NearShare" to the right-click
menu of Files, Nemo, Dolphin and Thunar:

```bash
sudo add-apt-repository ppa:dhiva-labs/apps
sudo apt install nearshare
```

On an arm64 machine this only works once the PPA publishes for arm64
(its owner enables ARM in the PPA's *Change details* page, under
*Processors*); until then `apt` reports that the repository does not
support the `arm64` architecture.

Every push and pull request is built and tested on both architectures
(`ubuntu-24.04` and `ubuntu-24.04-arm`) by the
[CI workflow](.github/workflows/ci.yml), which uploads the `.deb`
(`nearshare-deb-built-on-x64`, `nearshare-deb-built-on-arm64`) and the
snaps (`nearshare-snap-amd64`, `nearshare-snap-arm64`) as run artifacts.
Those artifacts are unsigned test builds, not releases.

**Fedora, RHEL, openSUSE, Arch, and Flatpak.** CI also builds these from the
`.deb` and tests each on its distribution (on Fedora, openSUSE Tumbleweed
and Arch Linux; the Flatpak on Ubuntu with the Flathub runtime): imports,
the protocol tests and the GTK app started headlessly. They are attached to
each [GitHub release](https://github.com/Dhiva-Labs/NearShare/releases),
with the `.deb`, both snaps and a `SHA256SUMS` file:

| Distribution | File | Install |
|---|---|---|
| Fedora, RHEL/Rocky/Alma | `nearshare-<version>-1.noarch.rpm` | `sudo dnf install ./nearshare-<version>-1.noarch.rpm` |
| openSUSE Tumbleweed | the same `.rpm` | `sudo zypper install --allow-unsigned-rpm ./nearshare-<version>-1.noarch.rpm` |
| Arch, Manjaro, EndeavourOS | `nearshare-<version>-1-any.pkg.tar.zst` | `sudo pacman -U ./nearshare-<version>-1-any.pkg.tar.zst` |
| AUR | `nearshare-<version>-aur.tar.gz` (PKGBUILD + .SRCINFO) | `nearshare` in the AUR once published |
| any distribution with Flatpak | `nearshare-<version>-x86_64.flatpak` / `-aarch64.flatpak` | `flatpak install --user ./nearshare-<version>-x86_64.flatpak` (the GNOME runtime comes from Flathub) |

The `.rpm` and the Arch package are architecture-independent and use the
distribution's Python 3.12+, PyGObject, GTK4, libadwaita, zeroconf and
cryptography, like the `.deb`; NetworkManager, BlueZ and nautilus-python
are optional (rpm Recommends, Arch optdepends). Unlike the `.deb`, they
carry their own pure-Python protobuf runtime and bindings generated for it
in `/usr/share/nearshare`: Fedora's protobuf is too old for the `.deb`'s
bindings and openSUSE's and Arch's are too new. The AUR PKGBUILD instead
builds from source against Arch's own protobuf. The `.rpm` is unsigned.

The Flatpak (`dev.dhivalabs.nearshare`) covers the GTK app: discovery,
sending through the file chooser, receiving into `~/Downloads`, and the BLE
trigger through BlueZ. It has no Direct mode (the sandbox cannot run the
host's `nmcli`), and the right-click item takes
[one command](#right-click-sharing); see
[packaging/flatpak/README.md](packaging/flatpak/README.md). There is no
AppImage: it would have to carry Python, PyGObject, GTK4, libadwaita and
the whole GLib stack, which the Flatpak's GNOME runtime already provides.

### From source

```bash
# System package for the GTK4/libadwaita GUI bindings (not available via pip).
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1

# Project virtualenv for everything else.
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-build.txt
bash tools/genproto.sh .venv/bin/python

# Wire NearShare into the desktop: PATH symlink, .desktop launchers,
# and the right-click "Send with NearShare" item.
bin/nearshare install
```

`bin/nearshare install` is idempotent (safe to re-run any time, e.g.
after moving the checkout) and prints each step as it goes:

- Symlinks `bin/nearshare` to `~/.local/bin/nearshare` (and warns if
  `~/.local/bin` isn't on your `PATH` — it is by default on Ubuntu for
  login shells).
- Installs `dev.dhivalabs.nearshare.desktop` and `nearshare-toggle.desktop`
  into `~/.local/share/applications/`, with `Exec=` rewritten to the
  absolute installed launcher path, then best-effort refreshes the
  desktop database.
- Adds "Send with NearShare" to the right-click menu of the file managers
  it finds — see [Right-click sharing](#right-click-sharing). Restart Files
  (`nautilus -q`) for it to show up.
- Takes NearShare out of your list of default applications, should an
  earlier version have ended up there.
- Binds
  Ctrl+Alt+N to the visibility toggle — see
  [docs/SHORTCUT.md](docs/SHORTCUT.md) for the full explanation and a
  point-and-click alternative.

Run `bin/nearshare uninstall` to remove everything `install` set up
(same idempotent, step-by-step style).

`bin/nearshare` is a small shell wrapper that resolves this project's
own path and execs `.venv/bin/python -m nearshare.cli` — it works
whether you call it via the full path or the `~/.local/bin` symlink
above, and it's what the desktop entry's `Exec=nearshare gui` and
the keyboard shortcut in [docs/SHORTCUT.md](docs/SHORTCUT.md) both rely
on being on `PATH`.

The GUI itself is launched as `python -m nearshare` (the `nearshare`
package's `__main__.py`); `nearshare gui` (and the desktop file) just
exec that for you inside the project's venv.

## Usage

### GUI

```bash
nearshare gui
```

Opens the main window: a visibility switch, this computer with the devices
nearby around it, and the transfers. Each device has a shape and colour made
from its name, so you recognise it; the PIN is what proves who it is.

- **Send**: click a device and choose files, or drop files on it. Dropped
  anywhere else, pasted (Ctrl+V), chosen with Ctrl+O or opened with
  `nearshare gui FILE...`, they wait in front of you until you pick a
  device. The PIN appears while the other person decides, then a ring around
  the device shows the progress. A transfer can be cancelled, and tried
  again if it failed.
- **Receive**: a request shows who wants to send what, and the PIN, at the
  bottom of the window, whatever page is open. If the window is closed or
  behind another one it does not jump up: a notification has the same text
  with Accept and Decline. After Accept the same place shows the progress and
  then Open and Show in Files. Several requests come one after the other.
- **QR code**: **Show QR Code** shows it at once; scan it with the phone's
  camera and open the link. Choose the files before or after. The phone need
  not be visible or have Bluetooth on, but it has to be on the same Wi-Fi.
  This is for sending to a phone; a phone that wants to send finds this
  computer in its share sheet while it is visible.
- **Nobody there?** Look Again (F5) starts the search over.
- **Trust another computer**: see [Trusted devices](#trusted-devices).
- **Settings** (the gear, or Ctrl+,) are pages of the window: the name other
  devices see, for how long to stay visible, where received files are saved,
  trusted devices, and running in the background. Changes apply at once.

### In the background

Closing the window quits NearShare unless **Settings → Keep running in the
background** is on; NearShare asks once, after the first transfer. **Start
when I log in** is right below it. While it runs in the background:

- Ubuntu, KDE, Xfce, MATE and Cinnamon show an icon in the top bar or tray:
  visible, hidden, sharing, or somebody waiting for an answer. Its menu
  switches visibility, sends files, and quits. In Ubuntu a click opens the menu
  and a double click the window.
- Plain GNOME, for example in Fedora, has no place for icons. The Flatpak is
  listed there under Background Apps in the quick settings; the other
  packages are not, because GNOME lists only sandboxed apps. Open NearShare
  again to see or quit it, or use the AppIndicator extension.

Notifications: GNOME keeps a request on screen until it is answered or
withdrawn, except with Do Not Disturb, when it waits in the list. KDE does
the same with its own setting. Desktops whose notifications have no buttons
show the text; click it to open the window.

### Which networks

NearShare announces this computer and looks for others on real networks
only: Wi-Fi, cable, a hotspot, a bridge with a network card in it. The
networks of containers and virtual machines on this computer (`docker0`,
`lxdbr0`, `virbr0`, ...) and VPN tunnels are left out, or every container
with NearShare in it would look like a nearby device. To share with a
virtual machine on purpose, give it a bridged network card, or start
NearShare with `NEARSHARE_NETWORK=all`. `NEARSHARE_NETWORK=loopback` keeps
it to this computer; the tests use that.

A device that disappears without a word leaves the list within a minute
while the window is open.

### Trusted devices

Files between two of your own computers need no question each time. On one of
them, right-click the other in the window and choose **Trust This Device**.
Both show a PIN; if it is the same, agree on both. From then on:

- what one sends, the other saves to its download folder without asking, and
  shows a notification. Nothing is opened by itself, and size, name and disk
  space are checked as always;
- the computers prove who they are with a key, not with their name. If a
  device with the name of a trusted one cannot do that, you get a warning
  before anything is received or sent.

Trust is off until you do this, works per device, and can be taken back in
**Trusted Devices** in the menu. Both computers need NearShare 1.2.

**Why not phones?** Quick Share gives a phone no lasting proof of who it is
that NearShare could check. It has one for devices of the same Google account
and for contacts, but the certificates needed to check it come from Google's
servers and change every three days; to everybody else the phone sends random
bytes. What is left is its name, and anybody can choose the same name. So
NearShare asks every time. The quickest safe way is the **Accept** button in
the notification, which shows the PIN next to it.

### CLI

All CLI subcommands talk to the *running* app over a Unix control
socket, so open the GUI first for anything except `send` (see below,
which can also work standalone):

```bash
nearshare status          # visibility, device name, peer count, BLE state
nearshare on               # become visible
nearshare off               # hide from nearby devices
nearshare toggle            # flip visibility (fires a desktop notification)
nearshare gui report.pdf    # open the window with a file ready to send
nearshare peers             # list currently-discoverable nearby devices
nearshare send photo.jpg report.pdf --to "Pixel 8"
nearshare send photo.jpg    # only one nearby peer? --to is optional
```

Every subcommand accepts `--json` for scripting (raw JSON response
instead of the human-readable summary). `status`'s response includes a
`ble` field (`"on"`, `"off"`, or `"unavailable: <reason>"`) — see
[BLE trigger advertising](#1a-ble-trigger-advertising-nearsharecoreblepy).

`on` and `toggle` are special-cased: if the app isn't running yet, they
launch it for you (`python -m nearshare`, detached) instead of failing
— so a keyboard shortcut bound to `nearshare toggle` always does
something useful. Every other subcommand (`off`, `status`, `peers`)
just prints `NearShare app is not running` and exits non-zero if
there's no app to talk to.

`send` prints the PIN as soon as there is one, so you can compare it with
the receiving screen, and returns when the transfer has finished. It works
even with no app running: it then looks for devices itself, for up to
20 s.

**Reality check**: to *send* to something (an Android phone, a Windows
PC, another Linux box), it only shows up in `nearshare peers` / the
GUI's device list while *its* Quick Share receive screen or share sheet
is open — sending is one-directional discovery, this machine doesn't
broadcast a BLE wake-up trigger *to* other devices, it only advertises
one for others to notice *this* machine. See
[Limitations](#limitations).

### Right-click sharing

Right-click one or more files and choose **Send with NearShare**. A small
window shows the devices nearby; click one to send. It works whether or not
NearShare is already open.

| Installed as | What to do |
|---|---|
| `.deb`, `.rpm`, Arch | Nothing: Files, Nemo, Dolphin and Thunar (under *Send To*) have it after a restart. Files needs `python3-nautilus` (`nautilus-python` on Fedora and Arch), which `apt` installs along. |
| Snap | Run `nearshare menu-script \| sh` once |
| Flatpak | Run `flatpak run dev.dhivalabs.nearshare menu-script \| sh` once |
| Source checkout | `bin/nearshare install` |

The snap and the Flatpak are not allowed to add to a file manager's menu
from inside their sandbox. `menu-script` prints a shell script that does it
from outside, for your user only and without `sudo`; leave out `| sh` to
read it first, and use `menu-script --remove | sh` to undo it. Without
`python3-nautilus`, Files shows the item under **Scripts**.

In every version **Open With → NearShare** works too. NearShare never opens
files on a double click by itself. Versions before 1.2 could end up as the
default application for file types no other program claimed; updating undoes
that. `nearshare fix-defaults` (in the snap and Flatpak, the script above)
also removes the leftover entries, and only NearShare's, from your list of
default applications.

### Keyboard shortcut

See [docs/SHORTCUT.md](docs/SHORTCUT.md) for exact GNOME Settings steps
and a copy-paste `gsettings` one-liner to bind a key (suggested:
Ctrl+Alt+N) to `nearshare toggle` — or just run `nearshare
install`, which sets it up (not in the snap; see [Install](#install)).

## Direct mode (experimental)

When there's no WiFi network in common with the other device (hotel,
train), Direct mode has NearShare stand up its own WiFi hotspot via
`nmcli`, show a QR code (standard `WIFI:` format) for the phone to scan,
and once the phone joins, the normal mDNS + transfer flow above runs on
that subnet. It's labeled experimental because hotspot creation depends
on NetworkManager permissions and AP-capable WiFi hardware, and it
temporarily takes the laptop off its regular network. This piece lives
outside `nearshare/core/` (see the GUI's hotspot integration) and isn't
covered further here.

## Limitations

- **Same-LAN (or Direct mode hotspot) only** — no internet-relayed
  transfers.
- **Receiving (phone → Linux) needs BLE for proactive discovery** —
  while visible, this machine broadcasts a BLE trigger (see
  [BLE trigger advertising](#1a-ble-trigger-advertising-nearsharecoreblepy))
  so an Android phone's share sheet notices it without the phone doing
  anything first. That requires BlueZ and an LE-capable adapter; if
  either is missing, NearShare falls back to mDNS-only automatically
  (`nearshare status`'s `ble` field, and a banner in the GUI, both flag
  this), and in that fallback case the phone's Quick Share sheet must
  already be open for it to see this machine at all.
- **Sending (Linux → phone) always needs the phone's screen open** —
  this machine has no way to wake up the *other* device; to send
  something to a phone (or any peer), its Quick Share receive screen
  (or share sheet) must already be open so it shows up in
  `nearshare peers` / the device list in the first place.
- **No contact-based visibility** — v1 only implements "Everyone"-style
  visibility; there's no "Contacts only" or "Your devices" mode, and
  the phone will show this machine under its "Everyone" list.
- **No Google account trust** — see [Security notes](#security-notes);
  every transfer from a phone needs a manual PIN confirmation. Between two
  computers with NearShare, [Trusted devices](#trusted-devices) do without.

## Security notes

- **End-to-end encryption**: every frame after the UKEY2 handshake is
  AES-256-CBC encrypted and HMAC-SHA256 signed per direction
  (`crypto.D2DCipher`), with keys derived from an ECDH exchange over
  P-256 that neither side could have influenced ahead of time.
- **PIN verification is the trust anchor**: the commitment scheme in
  UKEY2 (§4 above) guarantees that if both screens show the same
  4-digit PIN, the key exchange wasn't tampered with. NearShare has no
  other identity check for phones — always compare the PIN before accepting a
  transfer from a device you don't recognize. Names, shapes and colours are
  no proof: anyone can choose a name.
- **QR codes** ([qr.py](nearshare/core/qr.py)): every code has a key of its
  own, for one device and two minutes; a new one appears in time, and the
  phone that scanned it has ten minutes to get its files. The phone can check that it talks to
  the computer whose code it scanned. The other way round there is no such
  check: the phone announces on the network that it scanned the code, and
  somebody on the same network could repeat that. If a second address does,
  nothing is sent. Compare the PIN if in doubt.
- **Hidden means unreachable**: with visibility off, connections are refused,
  not only unannounced.
- **What `PairedKeyResult.UNABLE` means**: Quick Share normally lets
  devices signed into the same Google account skip PIN confirmation
  ("paired key" trust). NearShare doesn't implement Google account
  certificates at all, so it always reports `UNABLE` to pair that way,
  which forces PIN confirmation on every transfer with a phone.
- **How trusted computers prove themselves**
  ([trust.py](nearshare/core/trust.py)): each has an Ed25519 key, exchanged
  once inside a session whose PIN both people compared. In every later
  session each side signs the UKEY2 auth string, which only the two ends of
  that session share, together with its role. A recorded or passed-on
  signature does not fit any other session. It travels in a field that other
  Quick Share programs ignore; leaving it out only leads back to the
  question. The key and the list are in
  `~/.config/nearshare/trusted-devices.json`, readable by you alone. Like
  the rest, this has had no independent review.

## Development and tests

Set up the virtualenv as in [From source](#from-source). Each test module is
a standalone script that exits non-zero on failure; CI runs them like this:

```bash
for t in tests/test_*.py; do
  .venv/bin/python -m "tests.$(basename "$t" .py)" || exit 1
done
```

or one at a time, for example `.venv/bin/python -m tests.test_loopback`.
`tools/gui-smoke.py` starts the real GTK application for a few seconds and
checks its window and receive service; CI runs it under Xvfb against the
installed `.deb`, snap, `.rpm`, Arch package and Flatpak.
`tests/test_window.py` drives the real window (receive, send, cancel, a
second start) and `tools/screenshot.py` renders all of its states; both say
at the top how to run them on a virtual display.

Releases are cut from a `v*` tag and published by CI; see
[packaging/RELEASING.md](packaging/RELEASING.md).
The protobuf bindings in `nearshare/proto/` are generated from `protos/` by
`tools/genproto.sh`.

## Trademarks and credits

**Quick Share** and **Nearby Share** are trademarks of Google LLC and
Samsung Electronics Co., Ltd. This project is **not** affiliated with,
endorsed by, or sponsored by Google or Samsung. Those names are used
here only nominatively — to describe the protocol this software
interoperates with — and not as branding for this application or as any
claim of origin.

This is an independent, unofficial client that implements the publicly
documented and community-reverse-engineered Nearby Share wire protocol
for interoperability purposes.

### Credits

- **Google LLC** — the Nearby Connections / Nearby Share wire-format
  schemas in `protos/` are Apache-2.0 licensed and are used unmodified,
  with their original copyright headers intact. See `debian/copyright`.
- **[NearDrop](https://github.com/grishka/NearDrop)** by Grishka — the
  reference macOS implementation whose published protocol notes and
  protobuf schema set documented the UKEY2 handshake, the paired-key
  `UNABLE` fallback, and the mDNS instance-name encoding.
- **[rnearshare](https://github.com/Martichou/rnearshare)** by
  Martichou — the reference Rust implementation, source of the BLE
  trigger beacon payload and service UUID used in
  `nearshare/core/ble.py`.

Without those two projects' public documentation of the protocol, this
implementation would not exist.

## Sponsors

Dhiva Labs is an independent, self-funded lab. [Sponsorships](https://github.com/sponsors/Dhiva-Labs) help bring this project and the rest of Dhiva Labs to every platform, iPhone and Mac included.

[![Sponsor Dhiva Labs](https://img.shields.io/badge/Sponsor-Dhiva%20Labs-ea4aaa?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/Dhiva-Labs)

Monthly sponsors at $10 and up are listed here:

<!-- sponsors -->
*Be the first: [sponsor Dhiva Labs](https://github.com/sponsors/Dhiva-Labs).*
<!-- sponsors -->
