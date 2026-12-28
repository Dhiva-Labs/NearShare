"""NearShare is easy to reach from a file and never what opens one.

Up to 1.1.0 a desktop entry listed some sixty MIME types so that it showed
under "Open With". For every type nothing else claims, that made NearShare
the default application, and a double click started sharing.

Run:  .venv/bin/python -m tests.test_file_manager
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from nearshare import cli, filemanager

ROOT = Path(__file__).resolve().parent.parent
SNAP = filemanager.Command(("/snap/bin/nearshare.send",))
# What 1.1.0 installed, reduced to the part that did the harm.
OLD_ENTRY = """[Desktop Entry]
Type=Application
Name=NearShare (send to phone)
Exec=true %F
MimeType=application/octet-stream;text/plain;image/heic;
"""


def _packaging_files() -> list[Path]:
    return [ROOT / "snap" / "snapcraft.yaml", ROOT / "debian" / "rules",
            *(p for p in (ROOT / "packaging").rglob("*") if p.is_file()
              and "tree" not in p.parts and p.suffix != ".md")]


def test_no_entry_claims_a_type() -> None:
    entries = list((ROOT / "data").glob("*.desktop"))
    assert entries
    for entry in entries:
        text = entry.read_text()
        assert not re.search(r"^MimeType", text, re.M), \
            f"{entry.name} lists MIME types and would become their default"
        assert "nearshare-send" not in entry.name, \
            "that name is what people's old associations point to"
    main = (ROOT / "data" / "dev.dhivalabs.nearshare.desktop").read_text()
    assert re.search(r"^Exec=nearshare gui %F$", main, re.M), \
        "without %F it is not offered under Open With at all"
    for path in _packaging_files():
        for line in path.read_text(errors="replace").splitlines():
            code = line.split("#")[0]
            assert "MimeType" not in code and "<mimetype>" not in code, (path, line)
            assert "nearshare-send.desktop" not in code, (path, line)
    # The snap's send command must not get a desktop entry back: snapd
    # would export it as nearshare_send.desktop again.
    snapcraft = (ROOT / "snap" / "snapcraft.yaml").read_text()
    send = snapcraft.split("\n  send:\n")[1].split("\n  gui:\n")[0]
    assert "desktop:" not in send
    print("desktop entries: none lists a MIME type")


def test_one_entry_in_the_app_grid() -> None:
    """Up to 1.1.0 there were two: NearShare, and "NearShare (send to
    phone)". Helpers may exist, but must not be shown."""
    shown = [entry.name for entry in (ROOT / "data").glob("*.desktop")
             if "\nNoDisplay=true\n" not in entry.read_text()]
    assert shown == ["dev.dhivalabs.nearshare.desktop"], shown
    snapcraft = (ROOT / "snap" / "snapcraft.yaml").read_text()
    assert re.findall(r"^    desktop: (.*)$", snapcraft, re.M) == [
        "usr/share/applications/dev.dhivalabs.nearshare.desktop"]
    flatpak = (ROOT / "packaging" / "flatpak" /
               "dev.dhivalabs.nearshare.yml").read_text()
    assert re.findall(r"/app/share/applications/(\S+)", flatpak) == [
        "dev.dhivalabs.nearshare.desktop"]
    # The .deb, .rpm and Arch packages install data/*.desktop, and nothing
    # NearShare writes for file managers goes where applications are listed.
    assert not [p for p in filemanager.system_files("x")
                if p.startswith("applications/")]
    # A source checkout removes the old second entry when installed again.
    assert "nearshare-send.desktop" in cli._LEGACY_DESKTOP_FILES
    print("app grid: one entry in every kind of package")


_QUERY = """
import sys
from gi.repository import Gio
for t in sys.argv[1:]:
    app = Gio.AppInfo.get_default_for_type(t, False)
    print(t, app.get_id() if app else None)
offered = [a.get_id() for a in Gio.AppInfo.get_all() if a.supports_files()]
print("offered", *offered)
print("shown", *[a.get_id() for a in Gio.AppInfo.get_all() if a.should_show()])
"""


def test_defaults_with_a_real_desktop_database() -> None:
    """The bug, and its absence, as GIO (GNOME, Nautilus) resolves it."""
    python = next((p for p in (sys.executable, "/usr/bin/python3")
                   if subprocess.run([p, "-c", "from gi.repository import Gio"],
                                     capture_output=True).returncode == 0), None)
    if python is None or not shutil.which("update-desktop-database"):
        print("defaults: SKIPPED (needs PyGObject and update-desktop-database)")
        return
    tmp = Path(tempfile.mkdtemp(prefix="ns-mime-"))
    apps = tmp / "data" / "applications"
    apps.mkdir(parents=True)
    (tmp / "config").mkdir()
    # The MIME database itself, but none of this machine's applications.
    os.symlink("/usr/share/mime", tmp / "data" / "mime")
    env = {**os.environ, "XDG_DATA_HOME": str(tmp / "data"),
           "XDG_DATA_DIRS": str(tmp / "none"), "HOME": str(tmp),
           "XDG_CONFIG_HOME": str(tmp / "config"),
           "XDG_CONFIG_DIRS": str(tmp / "none")}
    types = ["application/octet-stream", "text/plain", "image/heic",
             "application/x-something-new"]

    def defaults() -> dict[str, str]:
        subprocess.run(["update-desktop-database", str(apps)], check=True)
        out = subprocess.run([python, "-c", _QUERY, *types], env=env,
                             capture_output=True, text=True, check=True).stdout
        return dict(line.split(" ", 1) for line in out.splitlines() if " " in line)

    # 1.1.0, with an association its user made on top.
    (apps / "nearshare_send.desktop").write_text(OLD_ENTRY)
    (tmp / "config" / "mimeapps.list").write_text(
        "[Default Applications]\nimage/heic=nearshare_send.desktop\n"
        "[Added Associations]\ntext/plain=nearshare_send.desktop;\n")
    before = defaults()
    assert before["application/octet-stream"] == "nearshare_send.desktop", before
    assert before["shown"] == "nearshare_send.desktop", before
    assert before["image/heic"] == "nearshare_send.desktop", before

    # The update: the old entry is gone, the new ones are there. Nobody
    # has touched the user's list, and still nothing opens with NearShare.
    (apps / "nearshare_send.desktop").unlink()
    for entry in (ROOT / "data").glob("*.desktop"):
        text = entry.read_text().replace("Exec=nearshare", "Exec=true")
        (apps / entry.name).write_text(text)
    after = defaults()
    assert all(after[t] == "None" for t in types), after
    assert "dev.dhivalabs.nearshare.desktop" in after["offered"], after
    assert after["shown"] == "dev.dhivalabs.nearshare.desktop", after
    print("defaults: 1.1.0 took over unclaimed types; now nothing opens with "
          "NearShare, and it is still offered under Open With")


MIMEAPPS = """# my list
[Default Applications]
text/html=firefox.desktop
application/octet-stream=nearshare_send.desktop
image/png=nearshare-send.desktop;eog.desktop;

[Added Associations]
image/png=eog.desktop;nearshare_send.desktop;gimp.desktop;
application/zip=nearshare_send.desktop;
text/plain=not-nearshare_send.desktop;

[Removed Associations]
image/heic=nearshare_send.desktop;
"""
MIMEAPPS_FIXED = """# my list
[Default Applications]
text/html=firefox.desktop
image/png=eog.desktop;

[Added Associations]
image/png=eog.desktop;gimp.desktop;
text/plain=not-nearshare_send.desktop;

[Removed Associations]
image/heic=nearshare_send.desktop;
"""


@contextlib.contextmanager
def _home():
    home = Path(tempfile.mkdtemp(prefix="ns-fm-"))
    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
           "XDG_DATA_HOME": str(home / ".local" / "share")}
    with mock.patch.dict(os.environ, env):
        yield home


def test_repair_touches_only_our_entries() -> None:
    assert filemanager.without_own_entries(MIMEAPPS) == MIMEAPPS_FIXED
    assert filemanager.without_own_entries(MIMEAPPS_FIXED) == MIMEAPPS_FIXED
    with _home() as home:
        # Kept as a link, the way dotfile managers do it.
        real = home / "dotfiles.list"
        real.write_bytes(MIMEAPPS.encode() + b"x/y=\xff.desktop\n")
        (home / ".config").mkdir()
        (home / ".config" / "mimeapps.list").symlink_to(real)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(cli, "_in_snap", return_value=False), \
                mock.patch.object(cli, "_in_flatpak", return_value=False):
            assert cli.main(["fix-defaults"]) == 0
            assert cli.main(["fix-defaults"]) == 0
        assert real.read_bytes() == MIMEAPPS_FIXED.encode() + b"x/y=\xff.desktop\n"
        assert (home / ".config" / "mimeapps.list").is_symlink()
        assert "not set to open" in out.getvalue()
    print("repair: only NearShare's own entries are removed")


def _run_menu_script(home: Path, script: str, *programs: str) -> str:
    """Run it as the user would, with these file managers installed."""
    tools = home / "bin"
    tools.mkdir(exist_ok=True)
    for old in tools.iterdir():
        old.unlink()
    for name in ("mktemp", "awk", "cmp", "cat", "rm", "mkdir", "dirname",
                 "sed", "chmod"):
        (tools / name).symlink_to(shutil.which(name))
    for name in programs:
        (tools / name).symlink_to("/bin/true")
    result = subprocess.run(["/bin/sh"], input=script, text=True,
                            capture_output=True,
                            env={"HOME": str(home), "PATH": str(tools)})
    assert not result.returncode or not programs, result
    return result.stdout + result.stderr


def test_menu_script() -> None:
    with _home() as home:
        marker = home / "snap" / "nearshare" / "common" / "right-click-menu"
        (home / ".config").mkdir()
        mimeapps = home / ".config" / "mimeapps.list"
        mimeapps.write_text(MIMEAPPS)
        script = filemanager.menu_script(SNAP, str(marker),
                                         "nearshare menu-script | sh")
        out = _run_menu_script(home, script, "nautilus", "nemo", "dolphin",
                               "thunar")
        assert mimeapps.read_text() == MIMEAPPS_FIXED, mimeapps.read_text()
        assert marker.exists(), out
        share = home / ".local" / "share"
        made = {str(p.relative_to(share)) for p in share.rglob("*") if p.is_file()}
        managers = {path for path, _c, _m
                    in filemanager.other_managers(SNAP).values()}
        assert managers < made and len(made) == 4 or "already has" in out, made
        bin_dir = "/snap/bin" if Path("/snap/bin").is_dir() \
            else "/var/lib/snapd/snap/bin"
        for path in managers:
            assert f"Exec={bin_dir}/nearshare.send %F" in (share / path).read_text()
        assert os.access(share / "kio/servicemenus/nearshare-send.desktop", os.X_OK)

        again = _run_menu_script(home, script, "nautilus", "nemo")
        assert "no longer opens" not in again
        removal = filemanager.menu_script(SNAP, str(marker), "x", remove=True)
        _run_menu_script(home, removal, "nautilus")
        assert not marker.exists()
        assert not [p for p in share.rglob("*") if p.is_file()]
        # Nothing it could help with: says so, and does not claim success.
        if not list(Path("/usr/lib").glob("*/nautilus/extensions-4/*python*")):
            out = _run_menu_script(home, script)
            assert "No supported file manager" in out and not marker.exists()
    print("menu script: adds, repeats and removes only its own files")


def test_menu_script_command() -> None:
    with _home() as home:
        common = home / "snap" / "nearshare" / "common"
        env = {"SNAP": "/snap/nearshare/x1", "SNAP_USER_COMMON": str(common),
               "SNAP_INSTANCE_NAME": "nearshare"}
        with mock.patch.dict(os.environ, env):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                assert cli.main(["menu-script"]) == 0
            assert subprocess.run(["sh", "-n"], input=out.getvalue(),
                                  text=True).returncode == 0
            assert str(common / "right-click-menu") in out.getvalue()
            with mock.patch.object(cli, "_run_gsettings", return_value=
                                   subprocess.CompletedProcess([], 1, "", "")):
                status = cli.integration_status()
                assert status["menu_command"] == "nearshare menu-script | sh"
                assert not status["nautilus"] and not status["complete"]
                common.mkdir(parents=True)
                (common / "right-click-menu").touch()
                assert cli.integration_status()["nautilus"]
        with mock.patch.object(cli, "_in_flatpak", return_value=True):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                assert cli.main(["menu-script"]) == 0
            assert ("--file-forwarding dev.dhivalabs.nearshare send-picker "
                    '@@ "${files[@]}" @@') in out.getvalue()
        with contextlib.redirect_stderr(io.StringIO()):
            assert cli.cmd_menu_script(argparse.Namespace(remove=False)) == 1
    print("menu-script: snap and Flatpak print one, others say what to do")


def test_package_files() -> None:
    share = Path(tempfile.mkdtemp(prefix="ns-share-"))
    subprocess.run([sys.executable, "-B", "-m", "nearshare.filemanager",
                    str(share), "/usr/bin/nearshare"], check=True, cwd=ROOT,
                   capture_output=True)
    extension = (share / filemanager.NAUTILUS_EXTENSION_PATH).read_text()
    ast.parse(extension)
    assert '["/usr/bin/nearshare", "send-picker"]' in extension
    assert "@" not in extension
    assert not (share / "applications").exists()
    assert len([p for p in share.rglob("*") if p.is_file()]) == 4
    odd = filemanager.launcher_command("/home/a b/near$hare")
    assert odd.desktop() == '"/home/a b/near\\$hare" send-picker %F'
    assert odd.shell("X") == "'/home/a b/near$hare' send-picker X"
    print("packages: extension, Nemo, Dolphin and Thunar entries")


def test_nautilus_script_passes_files_on() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="ns-script-"))
    fake = tmp / "fake launcher"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    fake.chmod(0o755)
    script = tmp / "script"
    script.write_text(filemanager.nautilus_script(
        filemanager.launcher_command(str(fake))))
    out = subprocess.run(
        ["bash", str(script)], text=True, capture_output=True, check=True,
        env={**os.environ, "NAUTILUS_SCRIPT_SELECTED_FILE_PATHS":
             "/tmp/a b.txt\n/tmp/$(id).txt\n"}).stdout
    assert out.splitlines() == ["send-picker", "/tmp/a b.txt", "/tmp/$(id).txt"]
    print("Files script: names with spaces and shell characters arrive intact")


def test_launchers_ignore_the_current_folder() -> None:
    """A received file called argparse.py must not run because someone
    typed `nearshare` in, or right-clicked in, the download folder. File
    names on the command line stay relative to that folder."""
    tmp = Path(tempfile.mkdtemp(prefix="ns-cwd-"))
    (tmp / "argparse.py").write_text("raise SystemExit('PLANTED FILE RAN')")
    (tmp / "nearshare").mkdir()
    (tmp / "nearshare" / "__init__.py").write_text(
        "raise SystemExit('PLANTED FILE RAN')")
    texts = {"deb": ROOT / "debian" / "nearshare.wrapper",
             "flatpak": ROOT / "packaging" / "flatpak" / "nearshare.sh"}
    scripts = {name: path.read_text() for name, path in texts.items()}
    snapcraft = (ROOT / "snap" / "snapcraft.yaml").read_text()
    wrappers = re.findall(r"<<'WRAP'\n(.*?)\n      WRAP\n", snapcraft, re.S)
    assert len(wrappers) == 3
    for text in wrappers:
        assert "export PYTHONSAFEPATH=1" in text and "cd " not in text
        if "nearshare.cli \"" in text:
            scripts["snap"] = re.sub("^      ", "", text, flags=re.M)
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "PYTHONSAFEPATH")}
    env["XDG_RUNTIME_DIR"] = str(tmp)
    for name, text in scripts.items():
        for prefix in ("/usr/share/nearshare", "/app/share/nearshare",
                       "$SNAP/app"):
            text = text.replace(prefix, str(ROOT))
        text = re.sub(r'"\$SNAP/bin/python3"|/usr/bin/python3|(?<=exec )python3',
                      f'"{sys.executable}"', text)
        script = tmp / f"run-{name}"
        script.write_text(text)
        out = subprocess.run(["sh", str(script), "--version"], cwd=tmp, env=env,
                             capture_output=True, text=True)
        assert out.stdout.startswith("NearShare "), (name, out)
        out = subprocess.run(["sh", str(script), "send", "missing.txt", "nearshare"],
                             cwd=tmp, env=env, capture_output=True, text=True)
        assert "Folders can't be sent: nearshare" in out.stderr, (name, out)
    print("launchers: nothing is loaded from the current folder")


def main() -> int:
    test_no_entry_claims_a_type()
    test_one_entry_in_the_app_grid()
    test_defaults_with_a_real_desktop_database()
    test_repair_touches_only_our_entries()
    test_menu_script()
    test_menu_script_command()
    test_package_files()
    test_nautilus_script_passes_files_on()
    test_launchers_ignore_the_current_folder()
    print("\nFILE MANAGER TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
