#!/bin/bash
# Try this checkout on your own desktop, next to an installed NearShare.
#
#   tools/try.sh           open the window
#   tools/try.sh --reset   forget the settings of earlier tries first
#
# Installs nothing and needs no sudo. Settings, trusted devices and the
# list of names are kept apart from the installed version's; received files
# go to "NearShare test" in your download folder; other devices see this
# computer with " (test)" after its name.
set -euo pipefail

here="$(dirname "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")")"
data="$HOME/.local/share/nearshare-test"
received="$(xdg-user-dir DOWNLOAD 2>/dev/null || echo "$HOME/Downloads")/NearShare test"
python="$here/.venv/bin/python"

if [[ ! -x "$python" || ! -f "$here/nearshare/proto/nearshare_trust_pb2.py" ]]; then
    echo "This checkout is not set up yet. See \"From source\" in README.md." >&2
    exit 1
fi
if [[ "${1:-}" == --reset ]]; then
    rm -rf "$HOME/.local/share/nearshare-test"
fi

# Another NearShare that is not the snap (which has a place of its own)
# would answer instead of this one.
if "$python" - "${XDG_RUNTIME_DIR:?}/nearshare.sock" <<'PY'
import socket, sys
s = socket.socket(socket.AF_UNIX)
s.settimeout(2)
try:
    s.connect(sys.argv[1])
except OSError:
    sys.exit(1)
PY
then
    echo "Another NearShare (or an earlier try) is already running and would get"
    echo "in the way. Open its window, choose Quit in the menu (or press Ctrl+Q),"
    echo "then start this again. Closing the window may not be enough: NearShare can"
    echo "keep running so that it can receive."
    exit 1
fi
if pgrep -u "$(id -u)" -f '/snap/nearshare/.*nearshare' > /dev/null; then
    echo "The installed NearShare snap is running as well. That works: other"
    echo "devices list this computer twice, and the one ending in \"(test)\" is this"
    echo "one. To see only this one, quit the other from its menu first."
fi

mkdir -p "$data/config/nearshare" "$data/data" "$received"
state="$data/config/nearshare/ui-state.json"
if [[ ! -f "$state" ]]; then
    PYTHONPATH="$here" "$python" - "$state" "$received" <<'PY'
import json, sys
from nearshare.core.names import default_name, shorten
json.dump({"device_name": shorten(default_name(), 25) + " (test)",
           "download_dir": sys.argv[2], "setup_dismissed": True},
          open(sys.argv[1], "w"))
PY
fi
# So that Open finds the usual applications.
if [[ -f "$HOME/.config/mimeapps.list" ]]; then
    ln -sfn "$HOME/.config/mimeapps.list" "$data/config/mimeapps.list"
fi

echo "NearShare $("$here/bin/nearshare" --version | cut -d' ' -f2) from $here"
echo "Received files: $received"
echo "Leave \"Set Up Now\" and \"Start when I log in\" alone while trying: they belong to a real installation."

# GSETTINGS_BACKEND: nothing here may change the desktop's own settings.
export XDG_CONFIG_HOME="$data/config" XDG_DATA_HOME="$data/data"
export GSETTINGS_BACKEND=memory PYTHONSAFEPATH=1 PYTHONPATH="$here"
exec "$python" -m nearshare
