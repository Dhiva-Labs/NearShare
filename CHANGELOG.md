# Changelog

Versions up to 1.0.8 are described in `debian/changelog`. The snap and the application have
shared one version number since then; the Debian package keeps its own `~noble1` revision.

## Unreleased

## 1.2.0 - 2026-12-29

### Changed
- NearShare is never what opens a file. A desktop entry listed some sixty file types so that it
  showed under "Open With", which also made NearShare the default application for every type nothing
  else claimed: a double click started sharing. The entry is gone and defaults made with it stop
  working by themselves. `nearshare fix-defaults` also cleans up the leftover entries.
- A new main window: this computer in front, the devices nearby around it, each with a shape and
  colour of its own. Files wait in front until you pick a device, also when only one is nearby. The PIN
  is shown as four separate digits and progress as a ring around the device.
- The window fits every tile: one column when narrow, two when wide, and a plain list of devices
  where the picture has no room. Nothing overlaps or is cut off from 360x294 up, also with large text.
- Only one NearShare shows in the app grid. "NearShare (send to phone)" goes away on update.
- The send window opened from the right-click menu uses the same picture.
- Requests no longer open a dialog or bring the window up. They appear at the bottom of the window,
  with every file, its size and the PIN, turn into the progress and then into Open and Show in Files.
  With the window closed, one notification does the same, stays until it is answered, and goes away
  when the sender gives up. Several requests wait for their turn. Accept works after a moment and is
  not the default button.
- Preferences, trusted devices, setup and Direct mode are pages of the window instead of dialogs, one
  click away with the gear button. Changes apply at once.
- Closing the window quits NearShare unless it is told to keep running. It asks once, after the first
  transfer. Whoever used 1.1 and closed its window keeps the old behaviour.
- While this computer is hidden it refuses connections, instead of only not announcing itself.
- Dependencies: cryptography 51.0.1, zeroconf 0.154.1, protobuf 7.37.1.

### Added
- Send with a QR code to a phone that does not show up: the phone scans it and receives, without
  being visible to others first. Files can be chosen before or after scanning. Each code is good for
  one device and two minutes, and is renewed while it is shown. If the phone stops waiting before
  files are chosen, the window says so and shows a new code.
- An icon in the top bar (Ubuntu, KDE, Xfce, MATE, Cinnamon) that shows whether this computer is
  visible, a running transfer or a waiting request, with a menu.
- Stay visible for ten minutes or an hour instead of always.
- When nobody is found for a while, the window says what is usually the matter.
- Trusted devices: pair two computers with NearShare 1.2 once, by comparing the PIN on both, and
  files between them are accepted without asking. A page lists them, to rename or remove. A
  device that only has the same name is asked about, with a warning. Phones cannot be trusted this
  way; the window and the README say why.
- "Send with NearShare" in the right-click menu of Files, Nemo, Dolphin and Thunar with the `.deb`,
  `.rpm` and Arch packages. The snap and the Flatpak add it with one command, shown in the app:
  `nearshare menu-script | sh`.
- Paste files with Ctrl+V, open files with NearShare (`nearshare gui FILE...` or Open With), try a
  failed transfer again, look for devices again (F5), open or drag received files.
- `nearshare send` shows the PIN and waits until the transfer has finished.

### Fixed
- Computers with long names did not appear on phones, and could not send to them. Android silently
  ignores names of more than 32 bytes; the old default, user@host, was often longer. Names are now
  shortened for others, at whole letters and words, and the default is the computer's own name.
  The settings show the name as a phone will show it.
- The snap never showed a notification, and a second start did not bring up the running window.
- Devices that left without a goodbye stayed in the list for up to an hour. While the window is open
  they now go within a minute. A program that was restarted shows once, not once per start.
- NearShare in containers and virtual machines on this computer is no longer listed as a nearby
  device. `NEARSHARE_NETWORK=all` brings that back.
- Files with a colon or backslash in the name could not be sent to phones.
- After joining another Wi-Fi network, or starting before there was one, NearShare could neither be
  found nor find anyone until it was restarted.
- Direct mode and computers with a VPN advertised an address other devices cannot reach.
- Files with long names in non-Latin scripts could not be received.
- A transfer cancelled by the sender, or stopped by a full disk, stayed "receiving" for ever. Every
  failure is now reported, in words.
- The sender is told when the receiver cancels. A file that arrives incomplete is not reported as
  received.
- `nearshare send photo.jpg` in the snap looked for the file in the wrong folder, and reported a
  failure after five seconds while the transfer was still running.
- The keyboard shortcut did nothing with the `.deb`, `.rpm` and Arch packages.
- Messages with a device name containing `&` or `<` were not shown.
- Two devices with the same name could end each other's transfers in the window.
- Memory grew with every device that came and went and every transfer. In the same test (60 transfers,
  90 times opened and closed) 1.1.0 grew from 98 to 122 MB and kept growing; 1.2 levels off at 108 MB.
- Quitting during a transfer took several seconds; other devices kept listing this computer.

### Security
- Check what other devices send more strictly: names, sizes, and how much and how often they may ask
  before anyone has accepted.
- The `nearshare` command finds its own files the same way in every folder.

## 1.1.0 - 2026-11-14

### Added
- Drag and drop: drop files on a device to send them, or anywhere on the window to pick the device
  afterwards. A Send Files button in the header (Ctrl+O) does the same.
- The PIN is shown while sending from the main window, so it can be compared with the receiver's.
  Before, only the right-click send dialog showed it.
- Transfers can be cancelled. The button on a running transfer used to remove only the row and
  leave the transfer running.
- Incoming transfers can be accepted or declined from the desktop notification, and a notification
  with a Show in Files button says when files have arrived while the window is hidden.
- Preferences (Ctrl+,): the device name others see, the folder received files are saved to, and
  Start at login, which starts NearShare hidden. In the snap this uses the snap's own autostart.
- About dialog with the version and troubleshooting details. `nearshare --version`.
- The snap shows the command for each interface that is not connected yet (`bluez`,
  `network-manager`), with a copy button.
- Releases are published by CI from a `v*` tag: a GitHub release with the `.deb`, both snaps and the
  other packages plus checksums, the Snap Store upload for amd64 and arm64, and the PPA upload for
  every supported Ubuntu series. See `packaging/RELEASING.md`.
- Packages for other distributions, built from the `.deb` and tested in CI on each: a noarch
  `.rpm` (Fedora, RHEL, openSUSE), an Arch Linux package, an AUR PKGBUILD (built from source
  against Arch's protobuf) and a Flatpak bundle (`dev.dhivalabs.nearshare`, GNOME 51 runtime) for
  x86-64 and arm64. The `.rpm`, Arch package and Flatpak carry a pure-Python protobuf runtime
  with bindings generated for it. A published GitHub release gets them attached.

### Changed
- Device rows show an icon for the kind of device and are clickable as a whole. Transfer rows have a
  full-width progress bar, and the speed no longer counts the time spent waiting for the other
  person to accept.
- Setup tips are a single collapsed row that can be dismissed, instead of a block above the device
  list.
- The send dialog opened from Files shows the files and their size, the PIN, speed and time left, has
  a Cancel button, and offers another device after a failure instead of only Close.
- PPA packages are built for Ubuntu 24.04, 26.04 and 26.10.

### Fixed
- The receiver now notices when the sender gives up before an answer: the accept dialog closes
  instead of staying up until its 60 second timeout, and it also closes when that timeout passes.
- Device names containing `&` or `<` no longer break the device list.
- A text-only transfer finishing could mark an unrelated send as complete.

### Performance
- Progress updates reach the window at most ten times a second instead of once per 512 KB chunk.
- The desktop-integration checks (several `gsettings` calls) run off the main thread, so they no
  longer delay the window's first frame.
- The snap and the `.deb` ship compiled bytecode. Both install to read-only locations, so Python
  recompiled every module on every launch.
- The snap no longer carries the NetworkManager daemon and the libraries only it uses, or the
  build's `pip`: only `nmcli` and `libnm` are needed.

## 1.0.10 - 2026-10-16

### Added
- Linux arm64: the snap is built for `amd64` and `arm64` (core24 `platforms`). CI builds each on
  a native runner, checks that every ELF file in it is for that architecture, installs it confined
  and starts the GTK app headlessly inside the snap.
- CI builds and tests on x64 and arm64: the test suite, the `.deb` (`Architecture: all`, checked to
  hold identical files whichever architecture builds it) and both snaps.
- A UI screenshot and an animated transfer GIF in `docs/screenshots/`, and the tools that render them.
- Drafts in `packaging/` for the bluez auto-connect request and the announcement.

### Changed
- README and `packaging/SNAP.md` describe the arm64 snap and the PPA's arm64 requirement.
- No application code changed since 1.0.9.

## 1.0.9 - 2026-08-06

### Fixed
- The send picker never opened from the file manager.
