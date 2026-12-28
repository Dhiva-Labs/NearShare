"""The "Send with NearShare" item in file managers' right-click menus.

NearShare must be easy to reach from a file, and must never be what opens
it. The two are easy to confuse: an application that lists MIME types in
its desktop entry shows up under "Open With", but it also becomes the
default for every listed type nothing else claims, and then a double click
starts sharing. So no desktop entry of ours has a MimeType line, and the
menu item comes from each file manager's own extension point instead:

  * GNOME Files: a nautilus-python extension (an item in the menu itself),
    or a script (under Scripts) where nautilus-python is not installed.
  * Nemo: an action. Dolphin: a service menu. Thunar: a "Send To" entry.

Packages install these for everyone (`python3 -m nearshare.filemanager
DESTINATION LAUNCHER`), a source checkout installs them for one user
(`nearshare install`). A snap or Flatpak can do neither: the sandbox keeps
it away from those folders. There the person runs one command in a
terminal, `nearshare menu-script | sh`, which is a script this module
prints and which does the same from outside.

Only the standard library is used here: packages run this at build time.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

LABEL = "Send with NearShare"
TIP = "Send the selected files to a nearby device"
ICON = "dev.dhivalabs.nearshare"
FLATPAK_ID = "dev.dhivalabs.nearshare"

# Every desktop entry NearShare has ever installed, under the names the
# packages and the snap give them.
OWN_DESKTOP_IDS = ("dev.dhivalabs.nearshare.desktop", "nearshare-send.desktop",
                   "nearshare-toggle.desktop", "nearshare.desktop",
                   "nearshare_gui.desktop", "nearshare_send.desktop")


@dataclass(frozen=True)
class Command:
    """How to open the send window: the selected files go in between."""
    before: tuple[str, ...]
    after: tuple[str, ...] = ()

    def desktop(self, files: str = "%F") -> str:
        """As the Exec line of a desktop entry."""
        def quote(arg: str) -> str:
            if re.fullmatch(r"[\w@%+=:,./-]+", arg):
                return arg
            return '"' + re.sub(r'(["`$\\])', r"\\\1", arg) + '"'
        return " ".join([*map(quote, self.before), files,
                         *map(quote, self.after)])

    def shell(self, files: str) -> str:
        return " ".join([shlex.join(self.before), files,
                         *([shlex.join(self.after)] if self.after else [])])


def launcher_command(launcher: str) -> Command:
    return Command((launcher, "send-picker"))


def flatpak_command() -> Command:
    # @@ ... @@ marks the files the sandbox is given access to.
    return Command(("flatpak", "run", "--file-forwarding", FLATPAK_ID,
                    "send-picker", "@@"), ("@@",))


# ------------------------------------------------------- what is installed

_NAUTILUS_EXTENSION = '''"""Adds "Send with NearShare" to the right-click menu of GNOME Files.

Installed by NearShare; needs the nautilus-python package (python3-nautilus
on Debian and Ubuntu). Do not edit: it is replaced on update.
"""
import subprocess

from gi.repository import GObject, Nautilus

BEFORE = @BEFORE@
AFTER = @AFTER@


class @CLASS@(GObject.GObject, Nautilus.MenuProvider):
    def get_file_items(self, *args):
        paths = []
        for info in args[-1]:
            path = info.get_location().get_path()
            if path is None or info.is_directory():
                return []
            paths.append(path)
        if not paths:
            return []
        item = Nautilus.MenuItem(name="@CLASS@::send", label="@LABEL@",
                                 tip="@TIP@")
        item.connect("activate", self._activate, paths)
        return [item]

    def _activate(self, _item, paths):
        subprocess.Popen(BEFORE + paths + AFTER, start_new_session=True)
'''

_NAUTILUS_SCRIPT = '''#!/bin/bash
# Installed by NearShare for GNOME Files: right-click, Scripts,
# "Send with NearShare". Do not edit: it is replaced on update.
files=()
while IFS= read -r line; do
    [[ -n "$line" ]] && files+=("$line")
done <<< "${NAUTILUS_SCRIPT_SELECTED_FILE_PATHS:-}"
[[ ${#files[@]} -eq 0 ]] && exit 0
exec @SHELL@
'''

_NEMO_ACTION = '''[Nemo Action]
Name=@LABEL@
Comment=@TIP@
Exec=@EXEC@
Icon-Name=@ICON@
Selection=notnone
Extensions=nodirs;
Quote=double
'''

_DOLPHIN_MENU = '''[Desktop Entry]
Type=Service
MimeType=all/allfiles;
Actions=nearshareSend;
X-KDE-Priority=TopLevel

[Desktop Action nearshareSend]
Name=@LABEL@
Icon=@ICON@
Exec=@EXEC@
'''

_THUNAR_SENDTO = '''[Desktop Entry]
Type=Application
Name=NearShare
Comment=@TIP@
Exec=@EXEC@
Icon=@ICON@
Terminal=false
'''


def _fill(template: str, command: Command, class_name: str = "") -> str:
    # Nemo replaces %F itself and quotes each file with Quote=double.
    for key, value in (("LABEL", LABEL), ("TIP", TIP), ("ICON", ICON),
                       ("CLASS", class_name),
                       ("BEFORE", json.dumps(list(command.before))),
                       ("AFTER", json.dumps(list(command.after))),
                       ("SHELL", command.shell('"${files[@]}"')),
                       ("EXEC", command.desktop())):
        template = template.replace(f"@{key}@", value)
    return template


def nautilus_extension(command: Command, class_name: str = "NearShareMenu") -> str:
    return _fill(_NAUTILUS_EXTENSION, command, class_name)


def nautilus_script(command: Command) -> str:
    return _fill(_NAUTILUS_SCRIPT, command)


NAUTILUS_EXTENSION_PATH = "nautilus-python/extensions/nearshare_menu.py"
# Another name for the copy the menu script installs, because Python would
# load only one of two extensions with the same module name.
NAUTILUS_USER_EXTENSION_PATH = "nautilus-python/extensions/nearshare_user_menu.py"
NAUTILUS_SCRIPT_PATH = f"nautilus/scripts/{LABEL}"


def other_managers(command: Command) -> dict[str, tuple[str, str, int]]:
    """program: (path below share/, content, mode) for all but Files."""
    return {
        "nemo": ("nemo/actions/nearshare-send.nemo_action",
                 _fill(_NEMO_ACTION, command), 0o644),
        # Plasma runs a service menu in a home folder only if executable.
        "dolphin": ("kio/servicemenus/nearshare-send.desktop",
                    _fill(_DOLPHIN_MENU, command), 0o755),
        "thunar": ("Thunar/sendto/nearshare-send.desktop",
                   _fill(_THUNAR_SENDTO, command), 0o644),
    }


def system_files(launcher: str) -> dict[str, tuple[str, int]]:
    """What a distribution package puts below /usr/share."""
    command = launcher_command(launcher)
    files = {NAUTILUS_EXTENSION_PATH: (nautilus_extension(command), 0o644)}
    for path, content, _mode in other_managers(command).values():
        files[path] = (content, 0o644)
    return files


# --------------------------------------------------------- wrong defaults

def without_own_entries(text: str) -> str:
    """A mimeapps.list without NearShare as default or added application.

    Everything else stays byte for byte, including "Removed Associations",
    which is where a person says they do not want us.
    """
    kept, section = [], ""
    for line in text.splitlines(keepends=True):
        header = re.match(r"\s*\[(.*)\]", line)
        if header:
            section = header.group(1)
        elif (section in ("Default Applications", "Added Associations")
              and "=" in line and not line.lstrip().startswith("#")):
            key, _, value = line.rstrip("\r\n").partition("=")
            apps = [a for a in value.split(";") if a.strip()]
            others = [a for a in apps if a.strip() not in OWN_DESKTOP_IDS]
            if len(others) != len(apps):
                if others:
                    end = ";" if value.rstrip().endswith(";") else ""
                    kept.append(f"{key}={';'.join(others)}{end}\n")
                continue
        kept.append(line)
    return "".join(kept)


def mimeapps_files() -> list[Path]:
    """The per-user files that say which application opens what."""
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    data = Path(os.environ.get("XDG_DATA_HOME")
                or Path.home() / ".local" / "share")
    return [p for folder in (config, data / "applications")
            for p in sorted(folder.glob("*mimeapps.list")) if p.is_file()]


def remove_wrong_defaults() -> list[Path]:
    """Take NearShare out of the user's defaults; the files changed."""
    changed = []
    for path in mimeapps_files():
        path = path.resolve()  # may be a link into a dotfiles folder
        text = path.read_bytes().decode("utf-8", "surrogateescape")
        fixed = without_own_entries(text)
        if fixed == text:
            continue
        tmp = path.with_name(path.name + ".nearshare-tmp")
        tmp.write_bytes(fixed.encode("utf-8", "surrogateescape"))
        tmp.chmod(path.stat().st_mode & 0o777)
        os.replace(tmp, path)
        changed.append(path)
    return changed


# The same as without_own_entries, for the script below, which cannot count
# on Python.
_AWK_FIX = r'''
BEGIN { n = split(ids, list, " "); for (i = 1; i <= n; i++) own[list[i]] = 1 }
/^[ \t]*\[/ { section = $0; gsub(/^[ \t]*\[|\].*$/, "", section); print; next }
(section == "Default Applications" || section == "Added Associations") &&
index($0, "=") && $0 !~ /^[ \t]*#/ {
  eq = index($0, "="); value = substr($0, eq + 1)
  n = split(value, apps, ";"); out = ""; found = 0
  for (i = 1; i <= n; i++) {
    if (apps[i] ~ /^[ \t]*$/) continue
    if (apps[i] in own) found = 1
    else out = out (out == "" ? "" : ";") apps[i]
  }
  if (found) {
    if (out != "")
      print substr($0, 1, eq) out (value ~ /;[ \t]*$/ ? ";" : "")
    next
  }
}
{ print }
'''


# --------------------------------------------- the script for a sandbox

def _heredoc(path: str, content: str, mode: int) -> str:
    return (f'put {path} {mode:o} <<\'NEARSHARE_END\'\n'
            f"{content}NEARSHARE_END\n")


def menu_script(command: Command, marker: str | None, again: str,
                remove: bool = False) -> str:
    """A shell script that adds (or removes) the menu item for one user.

    marker: a file the sandboxed app can see, so that it knows. again: the
    command that printed this script, for the messages.
    """
    everything = [NAUTILUS_USER_EXTENSION_PATH, NAUTILUS_SCRIPT_PATH,
                  *(path for path, _c, _m in other_managers(command).values())]
    lines = [f'''#!/bin/sh
# {"Removes" if remove else "Adds"} "{LABEL}" {"from" if remove else "to"} the right-click menu of your file
# manager. Printed by NearShare, which cannot do this from its sandbox.
# It changes only NearShare's own files below ~/.local/share and
# NearShare's own entries in your list of default applications.
# No administrator rights are needed.
set -eu
data="${{XDG_DATA_HOME:-$HOME/.local/share}}"
config="${{XDG_CONFIG_HOME:-$HOME/.config}}"
''']
    lines.append(f'''
# NearShare must never be what opens a file on a double click.
for list in "$config"/*mimeapps.list "$data"/applications/*mimeapps.list; do
  [ -f "$list" ] || continue
  fixed="$(mktemp)"
  awk -v ids={shlex.quote(" ".join(OWN_DESKTOP_IDS))} {shlex.quote(_AWK_FIX)} "$list" > "$fixed"
  if ! cmp -s "$fixed" "$list"; then
    cat "$fixed" > "$list"
    echo "NearShare no longer opens files by default ($list)"
  fi
  rm -f "$fixed"
done
''')
    lines.append("".join(f'rm -f "$data"/{shlex.quote(path)}\n'
                         for path in everything))
    if remove:
        if marker:
            lines.append(f"rm -f {shlex.quote(marker)}\n")
        lines.append(f'echo "Removed \\"{LABEL}\\" from the right-click menu."\n')
        return "".join(lines)

    snap_bin = command.before[0].startswith("/snap/bin/")
    lines.append('''
# Some distributions keep the snap commands elsewhere.
bin=/snap/bin
[ -d "$bin" ] || bin=/var/lib/snapd/snap/bin
put() {
  mkdir -p "$(dirname "$data/$1")"
  sed "s#/snap/bin/#$bin/#g" > "$data/$1"
  chmod "$2" "$data/$1"
}
''' if snap_bin else '''
put() {
  mkdir -p "$(dirname "$data/$1")"
  cat > "$data/$1"
  chmod "$2" "$data/$1"
}
''')
    lines.append('''done=
python_extension=
for lib in /usr/lib*/nautilus/extensions-4/libnautilus-python.so \\
           /usr/lib/*/nautilus/extensions-4/libnautilus-python.so; do
  if [ -e "$lib" ]; then python_extension=1; fi
done
if [ -e /usr/share/nautilus-python/extensions/nearshare_menu.py ] &&
   [ -n "$python_extension" ]; then
  echo "Files already has the item from another NearShare package."
  done=1
elif [ -n "$python_extension" ]; then
''')
    lines.append(_heredoc(shlex.quote(NAUTILUS_USER_EXTENSION_PATH),
                          nautilus_extension(command, "NearShareUserMenu"),
                          0o644))
    lines.append(f'''  echo "Files: right-click a file, then {LABEL}"
  done=1
elif command -v nautilus > /dev/null; then
''')
    lines.append(_heredoc(shlex.quote(NAUTILUS_SCRIPT_PATH),
                          nautilus_script(command), 0o755))
    lines.append(f'''  echo "Files: right-click a file, then Scripts > {LABEL}"
  echo "  To have it in the menu itself, install python3-nautilus (on Fedora"
  echo "  and Arch: nautilus-python), then run this again:"
  echo "    {again}"
  done=1
fi
''')
    for program, (path, content, mode) in other_managers(command).items():
        where = "Send To > NearShare" if program == "thunar" else LABEL
        lines.append(f"if command -v {program} > /dev/null; then\n"
                     + _heredoc(shlex.quote(path), content, mode)
                     + f'  echo "{program.capitalize()}: right-click a file, '
                       f'then {where}"\n  done=1\nfi\n')
    lines.append('''if [ -z "$done" ]; then
  echo "No supported file manager found (Files, Nemo, Dolphin, Thunar)." >&2
  exit 1
fi
''')
    if marker:
        lines.append(f'mkdir -p {shlex.quote(os.path.dirname(marker))}\n'
                     f": > {shlex.quote(marker)}\n")
    lines.append('echo "If it does not show up, close all file manager windows '
                 'or run: nautilus -q"\n')
    return "".join(lines)


# ----------------------------------------------------------- packaging

def install_system(share: Path, launcher: str) -> None:
    for name, (content, mode) in system_files(launcher).items():
        path = share / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        path.chmod(mode)
        print(f"installed {path}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("usage: python3 -m nearshare.filemanager SHARE_DIR LAUNCHER")
    install_system(Path(sys.argv[1]), sys.argv[2])
