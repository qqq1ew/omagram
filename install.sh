#!/bin/sh
# OmaGram Widget installer: venv with Telethon, the helper script, the wrapper and the widget.
# Safe to run again: it never touches your session, keys, config or cache.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
base="${HOME:?}/.local/share/omagram"
bin="$HOME/.local/bin"
widgets="$HOME/.config/omalauncher/widgets"

need() { command -v "$1" >/dev/null 2>&1 || { echo "missing: $1 (pacman -S $2)" >&2; missing=1; }; }
missing=0
need python3 python
need ping iputils
need ip iproute2
[ "$missing" = 0 ] || exit 1

mkdir -p "$base" "$bin" "$widgets"
chmod 700 "$base"

if [ ! -x "$base/venv/bin/python" ]; then
    python3 -m venv "$base/venv"
fi
"$base/venv/bin/python" -m pip install --quiet --upgrade pip
"$base/venv/bin/python" -m pip install --quiet -r "$here/requirements.txt"

install -m 700 "$here/omagram.py" "$base/omagram.py"

cat > "$bin/omagram" <<'WRAP'
#!/bin/sh
# omagram: the Telegram helper behind the OmaGram widget.
base="${HOME:?}/.local/share/omagram"
exec "$base/venv/bin/python" "$base/omagram.py" "$@"
WRAP
chmod 755 "$bin/omagram"

install -m 644 "$here/widget/widget.owl" "$widgets/omagram.owl"

"$base/venv/bin/python" -m py_compile "$base/omagram.py"
echo "OmaGram installed. Open the widget and enter your own API keys (my.telegram.org/apps)."
