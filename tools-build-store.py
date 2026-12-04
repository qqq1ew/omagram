"""Build the store version of widget.owl.

The helper (omagram.py) is written into the widget as plain text, in a few
parts because one command cannot be much longer than 128 KB. Telethon is not
bundled: the widget installs the pinned wheel from PyPI with pip, which checks
its sha256 (--require-hashes). Usage: python3 tools-build-store.py <out>
"""
import hashlib, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "store-widget.owl")
src = open(os.path.join(HERE, "widget", "widget.owl"), encoding="utf-8").read()
py = open(os.path.join(HERE, "omagram.py"), "rb").read()

TELETHON = "1.46.0"
TELETHON_SHA256 = "c56e55e4a1f95fde556fe13459a542fc758e8ba501c0bf76f2fc5d8409fa81cb"
LIMIT = 80000

lines = py.decode("utf-8").split("\n")
chunks, cur, size = [], [], 0
for line in lines:
    if size + len(line.encode()) + 1 > LIMIT and cur:
        chunks.append("\n".join(cur) + "\n")
        cur, size = [], 0
    cur.append(line)
    size += len(line.encode()) + 1
chunks.append("\n".join(cur))
assert "".join(chunks) == py.decode("utf-8") + ("" if py.endswith(b"\n") else "")
n = len(chunks)
for c in chunks:
    assert "OMAGRAM_PART" not in c

tag = hashlib.sha256(py + TELETHON_SHA256.encode()).hexdigest()[:12]
names = ["pk%d" % (i + 1) for i in range(n)]

t = src.replace("~/.local/bin/omagram", "python3 ~/.cache/omagram/omagram.py")
assert "~/.local/bin" not in t

blocks = []
for i, (chunk, name) in enumerate(zip(chunks, names)):
    blocks.append('''  source %s = cmd("""
[ "$(cat ~/.cache/omagram/tag 2>/dev/null)" != "%s" ] || { echo '{"ok": true}'; exit 0; }
mkdir -p ~/.cache/omagram
cat > ~/.cache/omagram/%s.part <<'OMAGRAM_PART'
%s
OMAGRAM_PART
echo '{"ok": true}'
  """) every 1h json timeout 60s
''' % (name, tag, name, chunk.rstrip("\n")))

install = '''  source setup = cmd("""
[ "$(cat ~/.cache/omagram/tag 2>/dev/null)" != "%(tag)s" ] || { echo '{"ok": true}'; exit 0; }
cd ~/.cache/omagram || exit 1
for i in %(idx)s; do [ -s pk$i.part ] || { echo '{"ok": false, "error": "waiting for part pk'$i'"}'; exit 0; }; done
cat %(files)s > omagram.py.new || exit 1
mv omagram.py.new omagram.py
rm -f pk*.part
pipwheel=$(python3 -c 'import ensurepip,os;print(os.path.join(os.path.dirname(ensurepip.__file__),"_bundled","pip-26.2.2-py3-none-any.whl"))' 2>/dev/null)
[ -f "$pipwheel" ] || pipwheel=$(ls /usr/lib/python3*/ensurepip/_bundled/pip-*.whl 2>/dev/null | head -1)
printf 'telethon==%(ver)s --hash=sha256:%(sha)s\\n' > requirements.txt
rm -rf lib.new
PYTHONPATH="$pipwheel" python3 -m pip install --quiet --require-hashes --no-deps --only-binary=:all: --root-user-action=ignore --disable-pip-version-check --target lib.new -r requirements.txt >pip.log 2>&1 || { echo '{"ok": false, "error": "telethon install failed, see ~/.cache/omagram/pip.log"}'; exit 0; }
rm -rf lib
mv lib.new lib
printf '%%s' '%(tag)s' > tag
echo '{"ok": true}'
  """) every 1m json timeout 120s
''' % {"tag": tag, "idx": " ".join(str(i + 1) for i in range(n)),
       "files": " ".join("pk%d.part" % (i + 1) for i in range(n)),
       "ver": TELETHON, "sha": TELETHON_SHA256}

setup_idx = t.index("  // status, folders, chats of the folder")
head = '''  // The helper (the Python program this widget runs) is written out below as
  // plain text and copied to ~/.cache/omagram/omagram.py on the first run, and
  // again whenever this widget's copy changes (the tag file). One command can't
  // be longer than about 128 KB, so it comes in %d parts (pk1..pk%d); `setup`
  // joins them. Telethon, the Telegram client library (MIT), is installed with
  // pip at the pinned version %s, and pip checks its sha256 before it
  // unpacks it (--require-hashes). Its two dependencies, python-rsa and
  // python-pyaes, come from pacman (see requires). The session, keys and cache
  // stay in ~/.config/omagram, never in the cache folder.
''' % (n, n, TELETHON)
t = t[:setup_idx] + head + "".join(blocks) + install + "\n" + t[setup_idx:]

parts_list = ", ".join(names)
t = t.replace("  let st = liveStatus.error",
              "  let parts = [%s]\n  let ready = setup != null && setup.ok == true && len(parts) == %d\n  let st = !ready ? null : liveStatus.error" % (parts_list, n), 1)
t = t.replace('description: "Telegram client: folders, chats, channel feed, media, reactions, proxy and QR login"',
              'description: "Unofficial Telegram client with your own API keys: folders, chats, channel feed, media, reactions, proxy, QR login"')
t = t.replace('requires { pacman: ["python", "iputils", "iproute2"] }',
              'requires { pacman: ["python", "python-cryptography", "python-qrcode", "python-pypng", "python-python-socks", "python-rsa", "python-pyaes", "python-pyasn1", "iputils", "iproute2"] }')
assert not re.search(r"\b(dd|mkfs|shred)\b|\beval\b|\bsudo\b", t), "reviewer pattern hit"
open(OUT, "w", encoding="utf-8").write(t)
print(len(t.encode()), "bytes,", n, "parts, tag", tag)
