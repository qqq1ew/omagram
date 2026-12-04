#!/usr/bin/env python3
'''omagram — OmaGram Widget, a small Telegram client for the omalauncher widget.

Every call is a short-lived process: connect with the saved session, do one
thing, print JSON on stdout, exit. No daemon, no systemd.

Commands (all print one JSON object):
  status                      who is signed in, what is pending, proxy
  overview [limit]            status, folders and the top chats, in one connection
  login phone <number>        send the login code
  login code <code>           sign in with it
  login password <password>   the 2FA password, if asked
  login reset                 forget a half-done login
  logout
  folders                     folders with unread counts
  chats [folder] [limit]      chats of a folder (0 = all)
  feed [limit] [media|text]   recent channel posts for the home tile
  messages <peer> [limit]     the last messages of a chat
  send <peer> <text>          send a text
  reply <peer> <message> <text> reply to a message
  replyfile <peer> <message> <path> send a file as a reply
  vote <peer> <message> <option_hex[,option_hex...]> vote in a poll
  react <peer> <message> <emoji> toggle a reaction
  read <peer>                 mark a chat read
  proxy mtproxy <host> <port> <secret>
  proxy socks5 <host> <port> [user] [password]
  proxy off
  proxy test                  connect and say how long it took
  archive on|off              show or hide archived chats in All
  cache clear all|chats|folders|media|permissions
  cache ttl <kind> <seconds>
  logging on|off             enable or disable the private rotating log
  apikeys <api_id> <api_hash>
  qr start|status|cancel|show  create, inspect, cancel or display a QR login
  demo on|off                 canned data, for checking the layout
'''

import base64
import fcntl
import json
import logging
import re
import subprocess
from contextlib import contextmanager
import os
import sys
import time
from pathlib import Path
import importlib


class _Lazy:
    '''Module that is imported on first use. A start from the cache (chats,
    folders, status) needs none of these, and importing asyncio alone costs
    about 0.3 s of every short-lived process.'''

    def __init__(self, name):
        self._name = name

    def __getattr__(self, attr):
        module = importlib.import_module(self._name)
        globals()[self._name.split(".")[0]] = module
        return getattr(module, attr)


asyncio = _Lazy("asyncio")
tempfile = _Lazy("tempfile")
uuid = _Lazy("uuid")
ipaddress = _Lazy("ipaddress")
socket = _Lazy("socket")

# The widget from the store installs Telethon into lib/ next to this file.
_LIB = Path(__file__).resolve().parent / "lib"
if _LIB.is_dir():
    sys.path.insert(0, str(_LIB))

DEFAULT_DIR = Path.home() / ".config" / "omagram"
DIR = Path(os.environ.get("OMAGRAM_DIR") or os.environ.get("TG_MINI_DIR") or DEFAULT_DIR)
STATE_DIR = Path.home() / ".local" / "state" / "omagram"


def _migrate_old_dirs():
    # Before 0.6 the folders were called tgmini: move them once, so the
    # session, keys and cache carry over.
    if DIR != DEFAULT_DIR:
        return
    for old, new in ((Path.home() / ".config" / "tgmini", DEFAULT_DIR),
                     (Path.home() / ".local" / "state" / "tgmini", STATE_DIR)):
        try:
            if old.is_dir() and not new.exists():
                new.parent.mkdir(parents=True, exist_ok=True)
                os.rename(old, new)
        except OSError:
            pass


_migrate_old_dirs()
CONFIG = DIR / "config.json"
TTL_CONFIG = DIR / "cache-ttl.json"
TTL_LOCK = DIR / "cache-ttl.lock"
SESSION = DIR / "session.txt"
PEERS = DIR / "peers.json"
PENDING = DIR / "pending.json"
QR_STATE = DIR / "qr-login.json"
QR_BROWSER = DIR / "qr-browser.json"
CACHE = DIR / "cache.json"
CACHE_KEY = (STATE_DIR if DIR == DEFAULT_DIR else DIR) / "cache.key"
CACHE_HEADER = b"OmaGram/Fernet/1\n"
SESSION_KEY = CACHE_KEY.with_name("session.key")
CONFIG_KEY = CACHE_KEY.with_name("config.key")
SESSION_HEADER = b"OmaGram/Session/1\n"
RECENT_MESSAGE_CHATS = DIR / "recent-message-chats.json"
PREFETCH_LOCK = DIR / "message-prefetch.lock"
PERMISSIONS = DIR / "permissions.json"
MEDIA_DIR = DIR / "media"
LOG_DIR = DIR / "logs"
LOG_FILE = LOG_DIR / "omagram.log"
DEFAULT_CACHE_TTL = {
    "chats": 15, "text": 2592000, "folders": 30,
    "media": 604800, "permissions": 600,
}
LOGGER = logging.getLogger("omagram")
LOGGER.propagate = False
_LOG_HANDLER = None
CACHE_VERSION = 4
LOCK = DIR / "lock"
SYNC_LOCK = DIR / "dialog-sync.lock"
FEED_LOCK = DIR / "feed-sync.lock"
ACTIVE_CHAT = DIR / "active-chat.json"
ACTIVE_CHAT_SECONDS = 12
ACTIVE_CHAT_POLL = 5
FEED_REFRESH_SECONDS = 60
DIALOG_REFRESH_SECONDS = {"chats": 60, "folders": 120}
FULL_DIALOG_REFRESH_SECONDS = 300

# No API keys ship with the program: everyone uses their own from
# my.telegram.org. The public Telegram Desktop pair that older versions
# defaulted to counts as "not set".
LEGACY_API_ID = 2040


# ---------------------------------------------------------------- files

def ensure_dir():
    DIR.mkdir(parents=True, exist_ok=True)


def read_json(path, default=None):
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return default if default is not None else {}


def write_json(path, data, *, private=False):
    ensure_dir()
    tmp = path.with_suffix(path.suffix + ".tmp")
    if private:
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, ensure_ascii=False)
    else:
        tmp.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    os.replace(tmp, path)


def write_private_bytes(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def cache_cipher(*, create=False):
    from cryptography.fernet import Fernet

    try:
        key = CACHE_KEY.read_bytes()
    except FileNotFoundError:
        if not create:
            raise RuntimeError("Encrypted cache key is missing") from None
        key = Fernet.generate_key()
        write_private_bytes(CACHE_KEY, key)
    return Fernet(key)


def read_cache():
    from cryptography.fernet import InvalidToken

    try:
        contents = CACHE.read_bytes()
    except FileNotFoundError:
        return {}
    if contents.startswith(CACHE_HEADER):
        try:
            contents = cache_cipher().decrypt(contents[len(CACHE_HEADER):])
        except InvalidToken:
            raise RuntimeError("Encrypted cache failed verification") from None
    cache = json.loads(contents)
    if not isinstance(cache, dict):
        raise RuntimeError("Invalid cache format")
    return cache


def write_cache(cache):
    payload = json.dumps(cache, ensure_ascii=False).encode("utf-8")
    cipher = cache_cipher(create=True)
    write_private_bytes(CACHE, CACHE_HEADER + cipher.encrypt(payload))


def encrypt_existing_cache():
    try:
        with CACHE.open("rb") as stream:
            encrypted = stream.read(len(CACHE_HEADER)) == CACHE_HEADER
    except FileNotFoundError:
        return {"ok": True, "migrated": False}
    cache = read_cache()
    if not encrypted:
        write_cache(cache)
    return {"ok": True, "encrypted": True, "migrated": not encrypted}


def config():
    cfg = read_json(CONFIG, {})
    proxy = cfg.get("proxy")
    if proxy and any(proxy.get(f) and not str(proxy[f]).startswith(PROXY_ENC_PREFIX) for f in PROXY_SECRET_FIELDS):
        write_json(CONFIG, {**cfg, "proxy": seal_proxy(proxy)}, private=True)
    if proxy:
        cfg["proxy"] = open_proxy(proxy)
        if cfg["proxy"] is None:
            # Key lost: the proxy cannot be used until it is set again.
            cfg.pop("proxy")
            cfg["proxy_unreadable"] = True
    cfg.setdefault("archive_in_all", True)
    cfg.setdefault("logging_enabled", True)
    ttl = {**DEFAULT_CACHE_TTL, **cfg.get("cache_ttl", {}), **read_json(TTL_CONFIG, {})}
    cfg["cache_ttl"] = ttl
    return cfg


def cache_ttl(kind):
    return int(config().get("cache_ttl", {}).get(kind, DEFAULT_CACHE_TTL[kind]))


def save_config(cfg):
    cfg = {k: v for k, v in cfg.items() if k != "proxy_unreadable"}
    if cfg.get("proxy"):
        cfg = {**cfg, "proxy": seal_proxy(cfg["proxy"])}
    write_json(CONFIG, cfg, private=True)


def make_log_handler(path):
    from logging.handlers import RotatingFileHandler

    class PrivateRotatingFileHandler(RotatingFileHandler):
        def _open(self):
            stream = super()._open()
            try:
                os.chmod(self.baseFilename, 0o600)
            except OSError:
                pass
            return stream

    return PrivateRotatingFileHandler(path, maxBytes=2 * 1024 * 1024,
                                      backupCount=3, encoding="utf-8")


def log_exception(message):
    # Type and place only. The text of an exception (and a full traceback with
    # its code lines) can carry a phone number, a name or a message from a
    # chat, so neither goes to the log.
    exc = sys.exception()
    frame = exc.__traceback__
    while frame is not None and frame.tb_next is not None:
        frame = frame.tb_next
    where = "-"
    if frame is not None:
        where = "%s:%d" % (Path(frame.tb_frame.f_code.co_filename).name, frame.tb_lineno)
    LOGGER.error("%s error=%s at=%s", message, type(exc).__name__, where)


def configure_logging(enabled=None):
    global _LOG_HANDLER
    if enabled is None:
        enabled = config().get("logging_enabled", True)
    if not enabled:
        if _LOG_HANDLER is not None:
            LOGGER.info("logging disabled")
            LOGGER.removeHandler(_LOG_HANDLER)
            _LOG_HANDLER.close()
            _LOG_HANDLER = None
        return
    if _LOG_HANDLER is not None:
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(LOG_DIR, 0o700)
        fd = os.open(LOG_FILE, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        os.close(fd)
        os.chmod(LOG_FILE, 0o600)
    except OSError:
        return
    handler = make_log_handler(LOG_FILE)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.INFO)
    _LOG_HANDLER = handler


def get_cached(key, ttl):
    cache = read_cache()
    item = cache.get(key)
    if (not isinstance(item, dict) or item.get("version") != CACHE_VERSION
            or item.get("dirty") or time.time() - item.get("time", 0) > ttl):
        return None
    return item.get("value")


def get_cached_any(key):
    cache = read_cache()
    item = cache.get(key)
    if not isinstance(item, dict) or item.get("version") != CACHE_VERSION:
        return None
    return item.get("value")


def cached_history_entries(peer_id):
    prefix = f"messages:{peer_id}:"
    return sorted(
        (item for key, item in read_cache().items()
         if key.startswith(prefix) and isinstance(item, dict)
         and item.get("version") == CACHE_VERSION
         and isinstance(item.get("value"), dict)),
        key=lambda item: item.get("time", 0),
    )


def get_latest_message_cache(peer_id):
    '''Return the newest stored history for a peer, regardless of page size.'''
    entries = cached_history_entries(peer_id)
    return entries[-1]["value"] if entries else None


def merge_history_rows(old_rows, new_rows):
    rows = {}
    for row in [*old_rows, *new_rows]:
        group = row.get("grouped_id")
        key = ("album", group) if group is not None else ("message", row["id"])
        previous = rows.get(key)
        if previous is not None and group is not None:
            album = {item["id"]: item for item in previous.get("album", [])}
            album.update((item["id"], item) for item in row.get("album", []))
            row = {**row, "album": [album[i] for i in sorted(album)]}
        rows[key] = row
    return sorted(rows.values(), key=lambda row: row["id"])


def history_window(history, limit):
    rows = history.get("messages", [])
    return {**history, "messages": rows[-max(1, limit):],
            "has_older": history.get("has_older", False) or len(rows) > limit}


def record_message_chat_visit(peer_id):
    state = read_json(RECENT_MESSAGE_CHATS, {})
    if "visits" not in state:
        state = {"visits": state, "active_peer": None, "active_since": 0}
    visits = state.get("visits", {})
    now = time.time()
    if str(state.get("active_peer")) != str(peer_id) or now - state.get("active_since", 0) > 300:
        record = visits.get(str(peer_id), {})
        visits[str(peer_id)] = {"count": int(record.get("count", 0)) + 1, "time": now}
        state["active_peer"] = peer_id
        state["active_since"] = now
    # Keep a bounded, privacy-local list for lightweight prefetching.
    state["visits"] = dict(sorted(visits.items(), key=lambda pair: pair[1].get("time", 0), reverse=True)[:30])
    write_json(RECENT_MESSAGE_CHATS, state)


def schedule_message_prefetch(exclude_peer_id):
    '''Occasionally prefetch histories for a couple of recently used peers.'''
    ensure_dir()
    try:
        if PREFETCH_LOCK.exists():
            age = time.time() - PREFETCH_LOCK.stat().st_mtime
            if age < 60:
                return
            PREFETCH_LOCK.unlink()
        fd = os.open(PREFETCH_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, str(int(time.time())).encode("ascii"))
        os.close(fd)
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "_prefetch-messages", str(exclude_peer_id)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
        )
    except (FileExistsError, OSError):
        return


def schedule_dialog_refresh(*, feed=False):
    '''Refresh expired caches in a detached helper, keeping UI requests fast.'''
    lock_path = FEED_LOCK if feed else SYNC_LOCK
    command = "_refresh-feed" if feed else "_refresh-dialogs"
    ensure_dir()
    try:
        if lock_path.exists() and time.time() - lock_path.stat().st_mtime > 180:
            lock_path.unlink()
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, str(int(time.time())).encode("ascii"))
        os.close(fd)
    except FileExistsError:
        return
    except OSError:
        return
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), command],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True,
        )
    except Exception:
        try:
            lock_path.unlink()
        except OSError:
            pass
        log_exception("could not start background dialog refresh")


def active_chat():
    state = read_json(ACTIVE_CHAT, {})
    return state if state.get("expires", 0) > time.time() else {}


def active_chat_waiting():
    state = active_chat()
    if not state:
        return False
    lock_path = DIR / f"message-sync-{state['peer']}-{state['limit']}.lock"
    try:
        return time.time() - lock_path.stat().st_mtime < 45
    except OSError:
        return False


def active_chat_reply(peer_id, limit):
    if not session_string():
        return err("not signed in", peer_id=peer_id)
    previous = active_chat()
    entered = (previous.get("peer"), previous.get("limit")) != (peer_id, limit)
    marker = {"peer": peer_id, "limit": limit, "expires": time.time() + ACTIVE_CHAT_SECONDS}
    write_private_bytes(ACTIVE_CHAT, json.dumps(marker).encode())
    key = f"messages:{peer_id}:{limit}"
    cached = get_cached_any(key)
    if entered or get_cached(key, ACTIVE_CHAT_POLL) is None:
        schedule_message_refresh(peer_id, limit, recent=cached is not None)
    if cached is None:
        cached = get_latest_message_cache(peer_id)
    if cached is None:
        return err("sync_busy", peer_id=peer_id)
    return prepare_cached_messages(cached, peer_id, limit)


def schedule_message_refresh(peer_id, limit, *, recent=False):
    '''Refresh an expired cached history without delaying the cached view.'''
    ensure_dir()
    lock_path = DIR / f"message-sync-{peer_id}-{limit}.lock"
    try:
        if lock_path.exists() and time.time() - lock_path.stat().st_mtime > 180:
            lock_path.unlink()
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, str(int(time.time())).encode("ascii"))
        os.close(fd)
    except (FileExistsError, OSError):
        return
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()),
             "_refresh-messages", str(peer_id), str(limit), "recent" if recent else "full"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
        )
    except Exception:
        try:
            lock_path.unlink()
        except OSError:
            pass
        log_exception("could not start background message refresh")


def prepare_cached_messages(result, peer_id, limit):
    '''Keep cached text, but hide expired/missing media and refresh it.'''
    if not isinstance(result, dict):
        return result
    result = json.loads(json.dumps(history_window(result, limit), ensure_ascii=False))
    media_refresh_required = False
    custom_refresh_required = False
    ttl = cache_ttl("media")

    def check(item):
        nonlocal media_refresh_required
        path = item.get("media_path") if isinstance(item, dict) else None
        if not path:
            return
        try:
            needs_larger_thumb = (item.get("media") in ("фото", "видео", "кружок")
                                  and not Path(path).name.endswith("_hq.jpg"))
            if not preview_is_valid(Path(path), ttl) or needs_larger_thumb:
                item["media_path"] = None
                media_refresh_required = True
        except OSError:
            item["media_path"] = None
            media_refresh_required = True

    for message in result.get("messages", []):
        check(message)
        if message.get("media") in ("фото", "видео", "кружок", "гиф", "стикер") and not message.get("media_path"):
            media_refresh_required = True
        emoji_ids = message.get("custom_emoji_ids") or []
        if emoji_ids:
            images = message.get("custom_emoji_images", [])
            valid = message.get("custom_emoji_text_stripped") and len(images) == len(emoji_ids) and all(
                image.get("path") and preview_is_valid(Path(image["path"]), ttl) for image in images)
            if not valid:
                message["custom_emoji_images"] = []
                if message.get("text_with_emoji") is not None:
                    message["text"] = message["text_with_emoji"]
                custom_refresh_required = True
        for reaction in message.get("reactions", []):
            path = reaction.get("image_path")
            if reaction.get("custom") and (not path or not preview_is_valid(Path(path), ttl)):
                reaction["image_path"] = None
                custom_refresh_required = True
        for album_item in message.get("album", []):
            check(album_item)
    if media_refresh_required or custom_refresh_required:
        schedule_message_refresh(peer_id, limit)
    return result


def put_cached(key, value):
    cache = read_cache()
    cache[key] = {"version": CACHE_VERSION, "time": time.time(), "value": value}
    write_cache(cache)


@contextmanager
def session_lock():
    ensure_dir()
    with (DIR / "session.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def session_cipher(create=False):
    from cryptography.fernet import Fernet

    try:
        key = SESSION_KEY.read_bytes()
    except FileNotFoundError:
        if not create:
            raise RuntimeError("Отсутствует ключ шифрования сессии") from None
        key = Fernet.generate_key()
        write_private_bytes(SESSION_KEY, key)
    return Fernet(key)


def config_cipher(create=False):
    # Own key: logout removes the session key, but the proxy settings stay.
    from cryptography.fernet import Fernet

    try:
        key = CONFIG_KEY.read_bytes()
    except FileNotFoundError:
        if not create:
            raise RuntimeError("config key is missing") from None
        key = Fernet.generate_key()
        write_private_bytes(CONFIG_KEY, key)
    return Fernet(key)


PROXY_SECRET_FIELDS = ("secret", "password")
PROXY_ENC_PREFIX = "enc:"


def seal_proxy(proxy):
    '''Copy of a proxy entry with its secret fields encrypted for config.json.'''
    sealed = dict(proxy)
    for field in PROXY_SECRET_FIELDS:
        value = sealed.get(field)
        if value and not str(value).startswith(PROXY_ENC_PREFIX):
            sealed[field] = PROXY_ENC_PREFIX + config_cipher(create=True).encrypt(str(value).encode()).decode()
    return sealed


def open_proxy(proxy):
    '''Copy of a proxy entry with secret fields decrypted, for connecting.'''
    if not proxy:
        return proxy
    opened = dict(proxy)
    for field in PROXY_SECRET_FIELDS:
        value = opened.get(field)
        if isinstance(value, str) and value.startswith(PROXY_ENC_PREFIX):
            try:
                opened[field] = config_cipher().decrypt(value[len(PROXY_ENC_PREFIX):].encode()).decode()
            except Exception:
                return None
    return opened


def public_proxy(proxy):
    '''What the interface may see: no secret, no password.'''
    if not proxy:
        return None
    return {k: v for k, v in proxy.items() if k not in PROXY_SECRET_FIELDS}


def session_string():
    from cryptography.fernet import InvalidToken

    with session_lock():
        try:
            contents = SESSION.read_bytes()
        except FileNotFoundError:
            return ""
        if contents.startswith(SESSION_HEADER):
            try:
                return session_cipher().decrypt(contents[len(SESSION_HEADER):]).decode()
            except InvalidToken:
                raise RuntimeError("Не удалось проверить зашифрованную сессию") from None
        value = contents.decode().strip()
        if value:
            write_private_bytes(SESSION, SESSION_HEADER + session_cipher(create=True).encrypt(value.encode()))
        return value


def save_session(client):
    if client.session is None:
        return
    value = client.session.save()
    if value:
        with session_lock():
            create = not SESSION.exists() or not SESSION.read_bytes().startswith(SESSION_HEADER)
            token = session_cipher(create=create).encrypt(value.encode())
            write_private_bytes(SESSION, SESSION_HEADER + token)


def peers():
    return read_json(PEERS, {})


def text_of(value):
    if value is None:
        return ""
    return getattr(value, "text", value)


# ---------------------------------------------------------------- client

DIALOG_TRANSPORT_ERRORS = (EOFError, ConnectionError, TimeoutError)


async def retry_dialog_read(read, reconnect, request_name):
    for attempt in range(1, 4):
        try:
            return await read()
        except DIALOG_TRANSPORT_ERRORS as exc:
            if attempt == 3:
                raise
            LOGGER.warning("dialog read interrupted request=%s error=%s retry=%d",
                           request_name, type(exc).__name__, attempt)
            await reconnect()


def patch_telethon_dialogs():
    # Telegram may return community entries without `peer` among ordinary
    # dialogs, and Telethon 1.46 fails on them (AttributeError:
    # 'DialogCommunity' object has no attribute 'peer'). Keep only entries
    # with a peer before Telethon walks the reply. This replaces the old edit
    # of telethon/client/dialogs.py inside the venv, so it survives upgrades.
    from telethon.client import dialogs
    from telethon.tl import functions

    iterator = dialogs._DialogsIter
    if getattr(iterator, "_omagram_patched", False):
        return
    original = iterator._load_next_chunk

    async def load_next_chunk(self):
        client = self.client
        real_call = type(client).__call__

        async def call(request, *args, **kwargs):
            reply = await real_call(client, request, *args, **kwargs)
            if isinstance(request, functions.messages.GetDialogsRequest):
                items = getattr(reply, "dialogs", None)
                if items is not None:
                    reply.dialogs = [d for d in items if hasattr(d, "peer")]
            return reply

        self.client = _CallProxy(client, call)
        try:
            return await original(self)
        finally:
            self.client = client

    iterator._load_next_chunk = load_next_chunk
    iterator._omagram_patched = True


class _CallProxy:
    def __init__(self, client, call):
        self._client = client
        self._call = call

    def __call__(self, request, *args, **kwargs):
        return self._call(request, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._client, name)


def build_client(session=None):
    from telethon import TelegramClient
    patch_telethon_dialogs()
    from telethon.sessions import StringSession
    from telethon.network import ConnectionTcpMTProxyRandomizedIntermediate
    from telethon.tl.functions.messages import GetDialogsRequest, GetDialogFiltersRequest, GetPeerDialogsRequest

    cfg = config()
    kwargs = dict(
        timeout=10, connection_retries=1, request_retries=1,
        auto_reconnect=False,
        # Telegram shows device_model as the session name in "Active sessions".
        device_model="OmaGram Widget",
        system_version="omalauncher",
        app_version="0.5",
    )
    proxy = cfg.get("proxy") or None
    client_class = TelegramClient
    if proxy:
        kind = proxy.get("type")
        if kind == "mtproxy":
            kwargs["connection"] = ConnectionTcpMTProxyRandomizedIntermediate
            kwargs["proxy"] = (proxy["host"], int(proxy["port"]), proxy.get("secret", ""))

            class MTProxyClient(TelegramClient):
                async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
                    call = super().__call__
                    if not isinstance(request, (GetDialogsRequest, GetDialogFiltersRequest, GetPeerDialogsRequest)):
                        return await call(request, ordered, flood_sleep_threshold)

                    async def reconnect():
                        await self.disconnect()
                        await connect_diagnostic(self, "dialog-resume", proxy)

                    return await retry_dialog_read(
                        lambda: call(request, ordered, flood_sleep_threshold),
                        reconnect, type(request).__name__)

            client_class = MTProxyClient
        elif kind == "socks5":
            kwargs["proxy"] = {
                "proxy_type": "socks5",
                "addr": proxy["host"],
                "port": int(proxy["port"]),
                "username": proxy.get("user") or None,
                "password": proxy.get("password") or None,
                "rdns": True,
            }
    if not api_keys_ok(cfg):
        raise ApiKeysMissing()
    return client_class(
        StringSession(session_string() if session is None else session),
        cfg["api_id"],
        cfg["api_hash"],
        **kwargs,
    )


def api_keys_ok(cfg):
    api_id, api_hash = cfg.get("api_id"), cfg.get("api_hash")
    return (isinstance(api_id, int) and api_id != LEGACY_API_ID
            and isinstance(api_hash, str) and bool(re.fullmatch(r"[0-9a-f]{32}", api_hash)))


class ApiKeysMissing(Exception):
    pass


def err(message, **extra):
    out = {"ok": False, "error": str(message)}
    out.update(extra)
    return out


def kind_of(entity):
    from telethon.tl import types
    if isinstance(entity, types.User):
        return "user"
    if isinstance(entity, types.Channel):
        return "channel"
    return "group"


def peer_record(entity):
    from telethon import utils
    from telethon.tl import types
    rec = {
        "kind": kind_of(entity),
        "broadcast": bool(getattr(entity, "broadcast", False)),
        "id": entity.id,
        "access_hash": getattr(entity, "access_hash", None),
        "title": utils.get_display_name(entity) or "",
        "username": getattr(entity, "username", None),
    }
    if isinstance(entity, types.Channel):
        rec["megagroup"] = bool(entity.megagroup)
        rec["broadcast"] = bool(entity.broadcast)
    return rec


def input_peer(peer_id):
    from telethon.tl import types
    rec = peers().get(str(peer_id))
    if not rec:
        raise ValueError("unknown chat")
    if rec["kind"] == "user":
        return types.InputPeerUser(rec["id"], rec["access_hash"])
    if rec["kind"] == "channel":
        return types.InputPeerChannel(rec["id"], rec["access_hash"])
    return types.InputPeerChat(rec["id"])


def is_muted(dialog):
    settings = getattr(dialog, "notify_settings", None)
    until = getattr(settings, "mute_until", None) if settings else None
    try:
        return bool(until and until.timestamp() > time.time())
    except Exception:
        return bool(until)


def folder_matches(dialog, folder):
    from telethon import utils
    from telethon.tl import types

    entity = dialog.entity
    pid = utils.get_peer_id(entity)
    include = {
        utils.get_peer_id(p)
        for p in ((getattr(folder, "include_peers", None) or [])
                  + (getattr(folder, "pinned_peers", None) or []))
    }
    exclude = {utils.get_peer_id(p) for p in (getattr(folder, "exclude_peers", None) or [])}

    if pid in exclude:
        return False
    if pid in include:
        return True

    cats = [name for name in ("contacts", "non_contacts", "groups", "broadcasts", "bots")
            if getattr(folder, name, False)]
    if not cats:
        return not include

    matched = False
    if getattr(folder, "contacts", False) and isinstance(entity, types.User) and getattr(entity, "contact", False):
        matched = True
    if getattr(folder, "non_contacts", False) and isinstance(entity, types.User) and not getattr(entity, "contact", False):
        matched = True
    if getattr(folder, "bots", False) and isinstance(entity, types.User) and getattr(entity, "bot", False):
        matched = True
    if getattr(folder, "groups", False) and (
        isinstance(entity, types.Chat)
        or (isinstance(entity, types.Channel) and entity.megagroup)
    ):
        matched = True
    if getattr(folder, "broadcasts", False) and isinstance(entity, types.Channel) and entity.broadcast:
        matched = True

    if not matched:
        return False
    if getattr(folder, "exclude_muted", False) and is_muted(dialog):
        return False
    if getattr(folder, "exclude_read", False) and not (
        getattr(dialog, "unread_count", 0) or getattr(dialog, "unread_mark", False)
    ):
        return False
    if getattr(folder, "exclude_archived", False) and dialog.folder_id == 1:
        return False
    return True


def message_kind(message):
    for attr, word in (
        ("photo", "фото"),
        ("sticker", "стикер"),
        ("gif", "гиф"),
        ("voice", "голосовое"),
        ("video_note", "кружок"),
        ("video", "видео"),
        ("audio", "аудио"),
        ("document", "файл"),
        ("web_preview", "ссылка"),
        ("geo", "гео"),
        ("contact", "контакт"),
        ("poll", "опрос"),
    ):
        if getattr(message, attr, None):
            return word
    return None


def message_json(message, reply_to=None):
    from telethon.tl import types
    service = isinstance(message, types.MessageService)
    text = "" if service else (message.message or "")
    sender = None
    try:
        if message.sender is not None:
            from telethon import utils
            sender = utils.get_display_name(message.sender)
    except Exception:
        sender = None
    file = getattr(message, "file", None)
    reply_id = getattr(message, "reply_to_msg_id", None)
    reply = None
    if reply_id:
        reply = {"id": reply_id, "sender": None, "text": "сообщение недоступно"}
        if reply_to is not None:
            try:
                reply_sender = reply_to.sender
                if reply_sender is not None:
                    from telethon import utils
                    reply["sender"] = utils.get_display_name(reply_sender)
            except Exception:
                pass
            reply["text"] = (getattr(reply_to, "message", "") or "")[:240]
            if not reply["text"]:
                reply["text"] = message_kind(reply_to) or "медиа"
    poll_data = None
    media_poll = getattr(message, "poll", None)
    if media_poll is not None:
        poll = media_poll.poll
        results = media_poll.results
        result_by_option = {
            item.option: item for item in (getattr(results, "results", None) or [])
        }
        answers = []
        for answer in poll.answers:
            result = result_by_option.get(answer.option)
            answers.append({
                "text": text_of(answer.text),
                "option": answer.option.hex(),
                "chosen": bool(getattr(result, "chosen", False)) if result else False,
                "correct": bool(getattr(result, "correct", False)) if result else False,
                "voters": getattr(result, "voters", None) if result else None,
            })
        poll_data = {
            "question": text_of(poll.question),
            "answers": answers,
            "multiple": bool(getattr(poll, "multiple_choice", False)),
            "quiz": bool(getattr(poll, "quiz", False)),
            "closed": bool(getattr(poll, "closed", False)),
            "revoting_disabled": bool(getattr(poll, "revoting_disabled", False)),
            "total_voters": getattr(results, "total_voters", None),
            "solution": getattr(results, "solution", None),
        }
    reactions = []
    message_reactions = getattr(message, "reactions", None)
    if message_reactions is not None:
        for result in (getattr(message_reactions, "results", None) or []):
            reaction = getattr(result, "reaction", None)
            emoji = getattr(reaction, "emoticon", None)
            custom_id = getattr(reaction, "document_id", None)
            if emoji or custom_id:
                reactions.append({
                    "emoji": emoji,
                    "count": getattr(result, "count", 0),
                    "chosen": getattr(result, "chosen_order", None) is not None,
                    "custom": bool(custom_id),
                    "document_id": custom_id,
                    "alt": None,
                })
    custom_emoji_ids = []
    custom_emoji_ranges = []
    custom_emoji_text_stripped = False
    for entity in getattr(message, "entities", None) or []:
        document_id = getattr(entity, "document_id", None)
        if document_id:
            custom_emoji_ids.append(document_id)
            custom_emoji_ranges.append((getattr(entity, "offset", 0), getattr(entity, "length", 0)))
    original_text = text if custom_emoji_ranges else None
    if custom_emoji_ranges and text:
        # Telegram entity offsets count UTF-16 code units; Python slices by
        # Unicode code points. Convert the ranges, then remove from right to
        # left so ordinary emoji and surrounding text retain their positions.
        boundaries = {0: 0}
        units = 0
        for index, character in enumerate(text, 1):
            units += len(character.encode("utf-16-le")) // 2
            boundaries[units] = index
        ranges = []
        for offset, length in custom_emoji_ranges:
            start = boundaries.get(offset)
            end = boundaries.get(offset + length)
            if start is not None and end is not None:
                ranges.append((start, end))
        for start, end in sorted(ranges, reverse=True):
            text = text[:start] + text[end:]
        custom_emoji_text_stripped = len(ranges) == len(custom_emoji_ranges)
    return {
        "id": message.id,
        "text": text[:4000],
        "date": int(message.date.timestamp()),
        "out": bool(message.out),
        "sender": sender,
        "media": None if service else message_kind(message),
        "media_name": getattr(file, "name", None) if file else None,
        "media_size": getattr(file, "size", None) if file else None,
        "media_width": getattr(file, "width", None) if file else None,
        "media_height": getattr(file, "height", None) if file else None,
        "has_media": bool(file and not service),
        "grouped_id": getattr(message, "grouped_id", None),
        "media_path": None,
        "poll": poll_data,
        "reactions": reactions,
        "custom_emoji_ids": custom_emoji_ids,
        "custom_emoji_ranges": custom_emoji_ranges,
        "text_with_emoji": original_text[:4000] if original_text is not None else None,
        "custom_emoji_text_stripped": custom_emoji_text_stripped,
        "custom_emoji_images": [],
        "service": service,
        "reply_to": reply,
    }


def preview_is_valid(path, ttl):
    try:
        if time.time() - path.stat().st_mtime > ttl:
            return False
        with path.open("rb") as stream:
            return is_preview_image(stream.read(12))
    except OSError:
        return False


def is_preview_image(data):
    return isinstance(data, bytes) and (
        data.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a"))
        or (data.startswith(b"RIFF") and data[8:12] == b"WEBP"))


async def download_image_preview(client, source, thumbs, path, *, original=False):
    from telethon.tl import types

    if preview_is_valid(path, cache_ttl("media")):
        return str(path)
    raster = [thumb for thumb in (thumbs or [])
              if isinstance(thumb, (types.PhotoSize, types.PhotoSizeProgressive,
                                    types.PhotoCachedSize, types.PhotoStrippedSize))]
    raster.sort(key=lambda thumb: (getattr(thumb, "w", 0) * getattr(thumb, "h", 0),
                                   getattr(thumb, "size", 0)), reverse=True)
    inline = next((thumb for thumb in raster
                   if isinstance(thumb, (types.PhotoCachedSize, types.PhotoStrippedSize))), None)
    choices = ([raster[0]] if raster else []) + ([inline] if inline is not None and inline is not raster[0] else [])
    if not choices and original:
        choices = [None]
    last_error = None
    for thumb in choices:
        try:
            data = await asyncio.wait_for(
                client.download_media(source, file=bytes, thumb=thumb.type if thumb is not None else None),
                timeout=5)
            if is_preview_image(data):
                write_private_bytes(path, data)
                return str(path)
        except Exception as exc:
            last_error = type(exc).__name__
    if last_error:
        LOGGER.debug("media preview unavailable error=%s", last_error)
    return None


async def media_preview_path(client, message, peer_id):
    photo = getattr(message, "photo", None)
    document = getattr(message, "document", None)
    video = getattr(message, "video", None) or getattr(message, "video_note", None) or getattr(message, "gif", None)
    sticker = getattr(message, "sticker", None)
    if photo:
        thumbs = getattr(photo, "sizes", [])
    elif document and (video or sticker):
        thumbs = getattr(document, "thumbs", [])
    else:
        return None
    quality = "hq" if photo or video else "preview"
    path = MEDIA_DIR / f"{peer_id}_{message.id}_{quality}.jpg"
    original = bool(photo or (sticker and getattr(document, "mime_type", "").startswith("image/")))
    return await download_image_preview(client, message, thumbs, path, original=original)


async def custom_emoji_preview_path(client, document):
    path = MEDIA_DIR / f"custom_emoji_{document.id}.jpg"
    return await download_image_preview(
        client, document, getattr(document, "thumbs", []), path,
        original=getattr(document, "mime_type", "").startswith("image/"))


async def load_dialogs(client):
    from telethon import functions
    from telethon.tl import types

    # Fetch the complete dialog set. Telegram accounts can have far more than
    # the 200 most recent chats, and custom folders are filtered from this set.
    dialogs = await client.get_dialogs(limit=None)
    response = await client(functions.messages.GetDialogFiltersRequest())
    folders = [f for f in (response.filters or [])
               if isinstance(f, (types.DialogFilter, types.DialogFilterChatlist))]
    cache = peers()
    for dialog in dialogs:
        cache[str(dialog.id)] = peer_record(dialog.entity)
    write_json(PEERS, cache)
    return dialogs, folders


def all_chats_order(chat):
    return (chat.get("archived", False) or not chat.get("pinned", False), -chat.get("date", 0))


async def load_explicit_folder_dialogs(client, folders, known_ids):
    from telethon import utils
    from telethon.errors import RPCError
    from telethon.tl import custom, functions, types

    requested = {}
    for folder in folders:
        for peer in [*(getattr(folder, "pinned_peers", None) or []),
                     *(getattr(folder, "include_peers", None) or [])]:
            peer_id = utils.get_peer_id(peer)
            if peer_id not in known_ids:
                requested[peer_id] = types.InputDialogPeer(peer)
    dialogs = await load_peer_dialogs(client, list(requested.values()), known_ids)
    LOGGER.info("explicit folder dialogs saved=%d requested=%d", len(dialogs), len(requested))
    return dialogs


async def load_peer_dialogs(client, inputs, known_ids):
    from telethon import utils
    from telethon.errors import RPCError
    from telethon.tl import custom, functions, types

    dialogs = []
    for offset in range(0, len(inputs), 40):
        try:
            response = await client(functions.messages.GetPeerDialogsRequest(inputs[offset:offset + 40]))
        except (RPCError, *DIALOG_TRANSPORT_ERRORS) as exc:
            LOGGER.warning("explicit folder dialogs unavailable error=%s", type(exc).__name__)
            continue
        entities = {utils.get_peer_id(entity): entity for entity in [*response.users, *response.chats]
                    if not isinstance(entity, (types.UserEmpty, types.ChatEmpty))}
        messages = {(utils.get_peer_id(msg.peer_id), msg.id): msg for msg in response.messages
                    if getattr(msg, "peer_id", None) is not None}
        for dialog in response.dialogs:
            if not isinstance(dialog, types.Dialog):
                continue
            peer_id = utils.get_peer_id(dialog.peer)
            if peer_id not in entities or peer_id in known_ids:
                continue
            message = messages.get((peer_id, dialog.top_message))
            if message is not None:
                message._finish_init(client, entities, None)
            dialogs.append(custom.Dialog(client, dialog, entities, message))
            known_ids.add(peer_id)
    return dialogs


async def refresh_recent_dialog_cache(client, archive_in_all=True, *, limit=None, yield_to_chat=False):
    '''Refresh the dialog cache, retaining unseen rows after a bounded fetch.'''
    from telethon import utils, functions
    from telethon.tl import types

    if yield_to_chat:
        dialogs = []
        async for dialog in client.iter_dialogs(limit=limit):
            if active_chat_waiting():
                raise InterruptedError("active chat waiting")
            dialogs.append(dialog)
    else:
        dialogs = await client.get_dialogs(limit=limit)
    response = await client(functions.messages.GetDialogFiltersRequest())
    folders = [f for f in (response.filters or [])
               if isinstance(f, (types.DialogFilter, types.DialogFilterChatlist))]

    if limit is not None:
        dialogs = list(dialogs)
        dialogs.extend(await load_explicit_folder_dialogs(client, folders, {d.id for d in dialogs}))

    peer_cache = peers()
    for dialog in dialogs:
        peer_cache[str(dialog.id)] = peer_record(dialog.entity)
    write_json(PEERS, peer_cache)
    try:
        os.chmod(PEERS, 0o600)
    except OSError:
        pass

    cache = read_cache()
    refreshed_ids = {d.id for d in dialogs}
    folder_ids = [0, 1] + [f.id for f in folders]
    updated_by_folder = {}
    for folder_id in folder_ids:
        key = f"chats:{folder_id}:2000"
        item = cache.get(key)
        if folder_id == 0:
            selected = [d for d in dialogs if archive_in_all or d.folder_id != 1]
        elif folder_id == 1:
            selected = [d for d in dialogs if d.folder_id == 1]
        else:
            folder = next((f for f in folders if f.id == folder_id), None)
            selected = [d for d in dialogs if folder_matches(d, folder)] if folder else []

        pinned_ids = set()
        if folder_id not in (0, 1):
            folder = next((f for f in folders if f.id == folder_id), None)
            if folder:
                pinned_ids = {utils.get_peer_id(p) for p in (getattr(folder, "pinned_peers", None) or [])}
        new_chats = [dialog_json(d, pinned=(utils.get_peer_id(d.entity) in pinned_ids))
                     for d in selected]
        combined = new_chats
        if limit is not None and isinstance(item, dict) and item.get("version") == CACHE_VERSION:
            old_chats = item.get("value", {}).get("chats", [])
            combined.extend(chat for chat in old_chats if chat["id"] not in refreshed_ids)
        if folder_id == 0:
            combined.sort(key=all_chats_order)
        else:
            combined.sort(key=lambda c: (not c.get("pinned", False), -c.get("date", 0)))
        value = {"ok": True, "folder": folder_id, "chats": combined,
                 "unread": sum(c.get("unread", 0) for c in combined)}
        cache[key] = {"version": CACHE_VERSION, "time": time.time(), "value": value}
        updated_by_folder[folder_id] = combined

    folder_rows = []
    all_chats = updated_by_folder.get(0, [])
    folder_rows.append({"id": 0, "title": "Все", "emoji": None,
                        "unread": sum(c.get("unread", 0) for c in all_chats),
                        "count": len(all_chats)})
    for folder in folders:
        chats = updated_by_folder.get(folder.id, [])
        folder_rows.append({**folder_json(folder),
                            "unread": sum(c.get("unread", 0) for c in chats),
                            "count": len(chats)})
    cache["folders"] = {"version": CACHE_VERSION, "time": time.time(),
                        "value": {"ok": True, "folders": folder_rows}}
    write_cache(cache)
    return len(dialogs), len(folders)


def folder_json(folder):
    return {
        "id": folder.id,
        "title": text_of(folder.title),
        "emoji": getattr(folder, "emoticon", None),
    }


def unread_of(dialog):
    count = getattr(dialog, "unread_count", 0) or 0
    if not count and getattr(dialog, "unread_mark", False):
        return 1
    return count


def dialog_json(dialog, pinned=False):
    from telethon import utils

    entity = dialog.entity
    last = dialog.message
    return {
        "id": dialog.id,
        "kind": kind_of(entity),
        # A channel can be either a broadcast channel or a megagroup. The feed
        # must include only broadcast channels, never group conversations.
        "broadcast": bool(getattr(entity, "broadcast", False)),
        "title": utils.get_display_name(entity) or "?",
        "username": getattr(entity, "username", None),
        "unread": unread_of(dialog),
        "muted": is_muted(dialog),
        "pinned": bool(dialog.pinned or pinned),
        "archived": dialog.folder_id == 1,
        "date": int(dialog.date.timestamp()) if dialog.date else 0,
        "lastMessageId": getattr(last, "id", None),
        "lastMediaType": message_kind(last),
        "last": (getattr(last, "message", "") or "")[:200],
        "lastOut": bool(getattr(last, "out", False)),
        "lastMedia": None if getattr(last, "message", None) else message_kind(last),
    }


def folders_payload(dialogs, folders, archive_in_all=True):
    visible = dialogs if archive_in_all else [d for d in dialogs if d.folder_id != 1]
    out = [{"id": 0, "title": "Все", "emoji": None,
            "unread": sum(unread_of(d) for d in visible), "count": len(visible)}]
    for folder in folders:
        chats = [d for d in dialogs if folder_matches(d, folder)]
        out.append({
            **folder_json(folder),
            "unread": sum(unread_of(d) for d in chats),
            "count": len(chats),
        })
    return out


def cache_dialog_results(dialogs, folders, archive_in_all=True):
    '''Prime the full local cache from one Telegram dialog fetch.'''
    from telethon import utils

    folder_rows = folders_payload(dialogs, folders, archive_in_all)
    put_cached("folders", {"ok": True, "folders": folder_rows})
    for folder_id in [0, 1] + [f.id for f in folders]:
        if folder_id == 0:
            chosen = list(dialogs) if archive_in_all else [d for d in dialogs if d.folder_id != 1]
        elif folder_id == 1:
            chosen = [d for d in dialogs if d.folder_id == 1]
        else:
            folder = next((f for f in folders if f.id == folder_id), None)
            chosen = [d for d in dialogs if folder_matches(d, folder)] if folder else []
        pinned_ids = set()
        if folder_id not in (0, 1):
            folder = next((f for f in folders if f.id == folder_id), None)
            if folder:
                pinned_ids = {utils.get_peer_id(p) for p in (getattr(folder, "pinned_peers", None) or [])}
                chosen.sort(key=lambda d: utils.get_peer_id(d.entity) not in pinned_ids)
        chats = [dialog_json(d, pinned=(utils.get_peer_id(d.entity) in pinned_ids)) for d in chosen]
        if folder_id == 0:
            chats.sort(key=all_chats_order)
        put_cached(f"chats:{folder_id}:2000", {
            "ok": True, "folder": folder_id,
            "unread": sum(c["unread"] for c in chats), "chats": chats,
        })


def update_cached_chat(peer_id, fields, *, read_through=None):
    '''Upsert fresh fields for one peer in every cached folder/list.'''
    cache = read_cache()
    changed = read_through is not None
    if changed:
        cache[f"read-through:{peer_id}"] = {"version": CACHE_VERSION, "time": time.time(),
                                           "value": read_through}
    for key, item in cache.items():
        if not key.startswith("chats:") or not isinstance(item, dict):
            continue
        if item.get("version") != CACHE_VERSION:
            continue
        result = item.get("value")
        if not isinstance(result, dict):
            continue
        chats = result.get("chats", [])
        updated = []
        found = False
        for chat in chats:
            if chat.get("id") == peer_id and (read_through is None or (chat.get("lastMessageId") or 0) <= read_through):
                chat = {**chat, **fields}
                found = True
            updated.append(chat)
        if found:
            result = {**result, "chats": updated,
                      "unread": sum(c.get("unread", 0) for c in updated)}
            cache[key] = {**item, "value": result}
            changed = True

    folders_item = cache.get("folders")
    if isinstance(folders_item, dict) and folders_item.get("version") == CACHE_VERSION:
        folders_result = folders_item.get("value", {})
        rows = folders_result.get("folders", [])
        updated_rows = []
        rows_changed = False
        for row in rows:
            chats_item = cache.get(f"chats:{row.get('id')}:2000")
            chats_value = chats_item.get("value", {}) if isinstance(chats_item, dict) else {}
            chats = chats_value.get("chats", [])
            if chats:
                updated_rows.append({**row, "count": len(chats),
                                     "unread": sum(c.get("unread", 0) for c in chats)})
                rows_changed = True
            else:
                updated_rows.append(row)
        if rows_changed:
            folders_item["value"] = {**folders_result, "folders": updated_rows}
            cache["folders"] = folders_item
            changed = True
    if changed:
        write_cache(cache)


def mark_cached_read(peer_id, max_id=None):
    '''Update cached badges only through the server-confirmed message ID.'''
    update_cached_chat(peer_id, {"unread": 0}, read_through=max_id)


async def acknowledge_open_chat(client, peer, peer_id, message_id):
    if active_chat().get("peer") != peer_id:
        return
    key = f"read-through:{peer_id}"
    if message_id <= (get_cached_any(key) or 0):
        return
    try:
        confirmed = await asyncio.wait_for(client.send_read_acknowledge(peer, max_id=message_id), 5)
    except Exception as exc:
        LOGGER.warning("open chat read acknowledgement failed error=%s", type(exc).__name__)
        return
    if confirmed is not False:
        mark_cached_read(peer_id, message_id)


def login_pending_json(pending):
    return {"phone": bool(pending.get("phone")), "password": bool(pending.get("need_password")),
            "resend_at": pending.get("resend_at"), "alternate_delivery": pending.get("alternate_delivery")}


def status_base(cfg, pending):
    proxy = public_proxy(cfg.get("proxy"))
    return {
        "ok": True,
        "authorized": False,
        "me": None,
        "notice": cfg.get("notice"),
        "blocked_until": cfg.get("login_blocked_until"),
        "blocked_phone": cfg.get("login_blocked_phone"),
        "proxy": proxy or None,
        "proxy_unreadable": bool(cfg.get("proxy_unreadable")),
        "api_missing": not api_keys_ok(cfg),
        "archive_in_all": cfg.get("archive_in_all", True),
        "logging_enabled": cfg.get("logging_enabled", True),
        "cache_ttl": cfg.get("cache_ttl", DEFAULT_CACHE_TTL),
        "pending": login_pending_json(pending),
    }


def me_json(me):
    from telethon import utils
    return {
        "id": me.id,
        "name": utils.get_display_name(me),
        "username": me.username,
        "phone": me.phone,
    }


# ---------------------------------------------------------------- commands

async def cmd_status(client):
    cfg = config()
    pending = read_json(PENDING, {})
    out = status_base(cfg, pending)
    if not session_string():
        return out
    me = await client.get_me()
    if me is not None:
        out["authorized"] = True
        out["me"] = me_json(me)
    return out


async def cmd_folders(client):
    if not await client.is_user_authorized():
        return err("not signed in")
    dialogs, folders = await load_dialogs(client)
    archive_in_all = config().get("archive_in_all", True)
    cache_dialog_results(dialogs, folders, archive_in_all)
    result = {"ok": True, "folders": folders_payload(dialogs, folders, archive_in_all)}
    return result


async def cmd_chats(client, folder_id=0, limit=50):
    from telethon import utils

    if not await client.is_user_authorized():
        return err("not signed in")
    dialogs, folders = await load_dialogs(client)
    archive_in_all = config().get("archive_in_all", True)
    cache_dialog_results(dialogs, folders, archive_in_all)
    if folder_id:
        if folder_id == 1:
            chosen = [d for d in dialogs if d.folder_id == 1]
        else:
            folder = next((f for f in folders if f.id == folder_id), None)
            if folder is None:
                return err("no such folder")
            chosen = [d for d in dialogs if folder_matches(d, folder)]
    else:
        chosen = list(dialogs) if archive_in_all else [d for d in dialogs if d.folder_id != 1]

    pinned_ids = set()
    if folder_id not in (0, 1):
        folder = next((f for f in folders if f.id == folder_id), None)
        if folder:
            pinned_ids = {utils.get_peer_id(p) for p in (getattr(folder, "pinned_peers", None) or [])}
            chosen.sort(key=lambda d: utils.get_peer_id(d.entity) not in pinned_ids)
    if folder_id == 0:
        out = sorted((dialog_json(d) for d in chosen), key=all_chats_order)[:limit]
    else:
        out = [dialog_json(d, pinned=(utils.get_peer_id(d.entity) in pinned_ids)) for d in chosen[:limit]]
    result = {"ok": True, "folder": folder_id, "unread": sum(c["unread"] for c in out), "chats": out}
    put_cached(f"chats:{folder_id}:{limit}", result)
    return result


async def cmd_overview(client, limit=3):
    '''Everything the home widget shows, from one connection: status, folders, chats.'''
    cfg = config()
    pending = read_json(PENDING, {})
    out = status_base(cfg, pending)
    if not session_string() or not await client.is_user_authorized():
        return out
    me = await client.get_me()
    dialogs, folders = await load_dialogs(client)
    visible = [d for d in dialogs if d.folder_id != 1]
    out["authorized"] = True
    out["me"] = me_json(me)
    out["folders"] = folders_payload(dialogs, folders)
    out["unread"] = sum(unread_of(d) for d in visible)
    out["chats"] = [dialog_json(d) for d in visible[:limit]]
    return out


FEED_MEDIA_TYPES = ("фото", "видео", "кружок", "гиф")


def feed_local_preview(item, ttl):
    if (item.get("lastMediaType") not in FEED_MEDIA_TYPES or item.get("id") is None
            or item.get("lastMessageId") is None):
        return None
    path = MEDIA_DIR / f"{item['id']}_{item['lastMessageId']}_hq.jpg"
    return str(path) if preview_is_valid(path, ttl) else None


def feed_from_cache(limit=8):
    cached = get_cached_any("chats:0:2000")
    if not isinstance(cached, dict):
        return {"ok": True, "items": []}
    chats = cached.get("chats", [])
    channels = [c for c in chats if c.get("kind") == "channel"
                and c.get("broadcast") is True]
    channels.sort(key=lambda c: c.get("date", 0), reverse=True)
    fields = ("id", "title", "date", "last", "lastMedia", "lastMediaType", "lastMessageId")
    items = [{key: channel.get(key) for key in fields} for channel in channels[:max(1, limit)]]
    ttl = cache_ttl("media")
    for item in items:
        item["media_path"] = feed_local_preview(item, ttl)
    return {"ok": True, "items": items}


def request_feed_refresh():
    if get_cached("feed-refresh", FEED_REFRESH_SECONDS) is None:
        schedule_dialog_refresh(feed=True)


async def refresh_channel_posts(client):
    from telethon.tl import types

    cache = read_cache()
    snapshot = cache.get("chats:0:2000", {}).get("value", {})
    channels = [chat for chat in snapshot.get("chats", []) if chat.get("broadcast")]
    if not channels:
        schedule_dialog_refresh()
        return {"ok": True, "channels": 0}
    records = peers()
    channel_ids = sorted({chat["id"] for chat in channels if str(chat["id"]) in records
                          and records[str(chat["id"])].get("access_hash") is not None})
    if not channel_ids:
        schedule_dialog_refresh()
        return {"ok": True, "channels": 0}
    marker = cache.get("feed-refresh", {}).get("value", {})
    offset = marker.get("offset", 0) % len(channel_ids)
    rotated = channel_ids[offset:] + channel_ids[:offset]
    head = [item["id"] for item in feed_from_cache(9)["items"] if item["id"] in channel_ids]
    batch = list(dict.fromkeys(head + rotated[:60]))
    inputs = [types.InputDialogPeer(types.InputPeerChannel(records[str(peer)]["id"],
                                                           records[str(peer)]["access_hash"]))
              for peer in batch]
    dialogs = await load_peer_dialogs(client, inputs, set())
    summaries = {dialog.id: dialog_json(dialog) for dialog in dialogs if dialog.message is not None}
    for key, entry in cache.items():
        if not key.startswith("chats:") or entry.get("version") != CACHE_VERSION:
            continue
        result = entry.get("value", {})
        rows = result.get("chats", [])
        for i, row in enumerate(rows):
            summary = summaries.get(row["id"])
            if summary is not None and summary["date"] >= row.get("date", 0):
                rows[i] = {**row, **summary, "pinned": row.get("pinned", False)}
        if result.get("folder") == 0:
            rows.sort(key=all_chats_order)
        else:
            rows.sort(key=lambda row: (not row.get("pinned", False), -row.get("date", 0)))
        result["unread"] = sum(row.get("unread", 0) for row in rows)
    folders = cache.get("folders", {}).get("value", {}).get("folders", [])
    for folder in folders:
        result = cache.get(f"chats:{folder['id']}:2000", {}).get("value", {})
        if "unread" in result:
            folder["unread"] = result["unread"]
    # Retain general snapshot timestamps; this is only a channel refresh.
    cache["feed-refresh"] = {"version": CACHE_VERSION, "time": time.time(),
                             "value": {"offset": (offset + 60) % len(channel_ids)}}
    write_cache(cache)
    LOGGER.info("feed channels refreshed=%d requested=%d known=%d", len(summaries), len(batch), len(channel_ids))
    return {"ok": True, "channels": len(summaries)}


def cached_media_feed(limit):
    current = feed_from_cache(limit)
    needs_preview = any(item.get("lastMediaType") in FEED_MEDIA_TYPES and not item.get("media_path")
                        for item in current["items"])
    if not needs_preview:
        return current
    cached = get_cached(f"feed-media:{limit}", 12)
    if cached is None:
        return None

    def signature(result):
        return [(item["id"], item.get("lastMessageId")) for item in result.get("items", [])]

    return current if signature(cached) == signature(current) else None


async def cmd_feed(client, limit=8):
    if not await client.is_user_authorized():
        return err("not signed in")
    cached = cached_media_feed(limit)
    if cached is not None:
        return cached
    result = feed_from_cache(limit)
    candidates = [item for item in result["items"] if item.get("lastMediaType") in FEED_MEDIA_TYPES
                  and item.get("lastMessageId") is not None and not item.get("media_path")]
    slots = asyncio.Semaphore(3)

    async def fill_preview(item):
        async with slots:
            try:
                peer_id = item["id"]
                message = await asyncio.wait_for(
                    client.get_messages(input_peer(peer_id), ids=item["lastMessageId"]), timeout=6)
                if message is not None:
                    item["media_path"] = await media_preview_path(client, message, peer_id)
            except Exception as exc:
                LOGGER.warning("feed preview unavailable error=%s", type(exc).__name__)

    await asyncio.gather(*(fill_preview(item) for item in candidates))
    LOGGER.info("feed previews downloaded=%d requested=%d",
                sum(bool(item.get("media_path")) for item in candidates), len(candidates))
    put_cached(f"feed-media:{limit}", result)
    return result


async def can_send_to(client, peer_id, entity):
    from telethon.tl import types

    if isinstance(entity, types.User):
        return True
    if isinstance(entity, types.Channel) and entity.broadcast:
        rights = getattr(entity, "admin_rights", None)
        return bool(getattr(entity, "creator", False) or getattr(rights, "post_messages", False))

    cache = read_json(PERMISSIONS, {})
    saved = cache.get(str(peer_id))
    if isinstance(saved, dict) and time.time() - saved.get("time", 0) < cache_ttl("permissions"):
        return bool(saved.get("can_send", True))

    try:
        permission = await client.get_permissions(entity, "me")
        participant = getattr(permission, "participant", None)
        banned = getattr(participant, "banned_rights", None)
        allowed = not getattr(permission, "has_left", False) and not getattr(banned, "send_messages", False)
    except Exception:
        default = getattr(entity, "default_banned_rights", None)
        allowed = not getattr(default, "send_messages", False)

    cache[str(peer_id)] = {"time": time.time(), "can_send": allowed}
    write_json(PERMISSIONS, cache)
    try:
        os.chmod(PERMISSIONS, 0o600)
    except OSError:
        pass
    return allowed


def render_history(messages, reply_targets, previews, custom_alts, custom_paths):
    rendered = []
    for message in reversed(messages):
        item = message_json(message, reply_targets.get(getattr(message, "reply_to_msg_id", None)))
        item["media_path"] = previews.get(message.id)
        for reaction in item.get("reactions", []):
            if reaction.get("custom"):
                reaction["alt"] = custom_alts.get(reaction.get("document_id"), "")
                reaction["image_path"] = custom_paths.get(reaction.get("document_id"))
        item["custom_emoji_images"] = [
            {"id": document_id, "path": custom_paths.get(document_id)}
            for document_id in item.get("custom_emoji_ids", [])
            if item.get("custom_emoji_text_stripped") and custom_paths.get(document_id)
        ]
        if item.get("text_with_emoji") is not None and len(item["custom_emoji_images"]) != len(item["custom_emoji_ids"]):
            item["text"] = item["text_with_emoji"]
            item["custom_emoji_images"] = []
        grouped_id = item.get("grouped_id")
        if grouped_id is not None:
            album_item = {
                "id": message.id,
                "media": item["media"],
                "media_name": item["media_name"],
                "media_path": item["media_path"],
                "media_width": item["media_width"],
                "media_height": item["media_height"],
                "has_media": item["has_media"],
            }
            if rendered and rendered[-1].get("grouped_id") == grouped_id:
                album = rendered[-1].setdefault("album", [])
                album.append(album_item)
                if item["text"]:
                    caption = rendered[-1].get("text", "")
                    rendered[-1]["text"] = (caption + "\n" + item["text"] if caption else item["text"])[:4000]
                rendered[-1]["has_media"] = rendered[-1]["has_media"] or item["has_media"]
                continue
            item["album"] = [album_item]
        else:
            item["album"] = []
        rendered.append(item)
    return rendered


async def cmd_messages(client, peer_id, limit=40, *, recent=False):
    from telethon import functions, utils
    from telethon.tl import types

    if not await client.is_user_authorized():
        return err("not signed in")
    if not peer_id:
        return {"ok": True, "chat": None, "messages": []}
    peer = input_peer(peer_id)
    entity = await client.get_entity(peer)
    fetch_limit = min(limit, 20) if recent else limit
    messages = await client.get_messages(peer, limit=fetch_limit)
    can_send = await can_send_to(client, peer_id, entity)
    if messages:
        latest = messages[0]
        summary = message_json(latest)
        update_cached_chat(peer_id, {
            "last": summary["text"][:200],
            "lastOut": summary["out"],
            "lastMessageId": summary["id"],
            "lastMedia": summary["media"] if not summary["text"] else None,
            "date": summary["date"],
        })
    reply_ids = {getattr(m, "reply_to_msg_id", None) for m in messages}
    reply_ids.discard(None)
    reply_targets = {}
    if reply_ids:
        targets = await client.get_messages(peer, ids=list(reply_ids))
        if not isinstance(targets, (list, tuple)):
            targets = [targets]
        reply_targets = {m.id: m for m in targets if m is not None}
    cache_key = f"messages:{peer_id}:{limit}"
    rec = peers().get(str(peer_id)) or {}
    result = {
        "ok": True, "peer_id": peer_id,
        "chat": {"id": peer_id, "title": rec.get("title") or utils.get_display_name(entity),
                 "kind": rec.get("kind") or kind_of(entity), "can_send": can_send},
        "has_older": len(messages) >= fetch_limit if not recent else bool(
            (get_cached_any(cache_key) or {}).get("has_older") or len(messages) >= fetch_limit),
    }
    previous_rows = merge_history_rows(
        [], [row for entry in cached_history_entries(peer_id) for row in entry["value"].get("messages", [])])
    previews_cached = {entry["id"]: entry["media_path"]
                       for row in previous_rows
                       for entry in [row, *row.get("album", [])] if entry.get("media_path")}
    images_cached = {entry["id"]: entry["path"] for row in previous_rows
                     for entry in row.get("custom_emoji_images", [])}
    alts_cached = {}
    for row in previous_rows:
        for reaction in row.get("reactions", []):
            if reaction.get("custom"):
                document_id = reaction.get("document_id")
                if reaction.get("image_path"):
                    images_cached[document_id] = reaction["image_path"]
                if reaction.get("alt"):
                    alts_cached[document_id] = reaction["alt"]
    result["messages"] = merge_history_rows(previous_rows, render_history(
        messages, reply_targets, previews_cached, alts_cached, images_cached))
    put_cached(cache_key, result)
    if messages:
        await acknowledge_open_chat(client, peer, peer_id, messages[0].id)

    # Older posts in the visible history need previews too. The old hard cap
    # of four left every later photo/video looking like a missing attachment.
    media_messages = [m for m in messages if (
        getattr(m, "photo", None) or getattr(m, "video", None)
        or getattr(m, "video_note", None) or getattr(m, "gif", None) or getattr(m, "sticker", None)
    )]
    preview_limit = asyncio.Semaphore(4)

    async def preview_for(message):
        async with preview_limit:
            path = await media_preview_path(client, message, peer_id)
            return message.id, path

    previews = {message_id: path for message_id, path in
                await asyncio.gather(*(preview_for(m) for m in media_messages))
                if path}
    custom_ids = {
        getattr(getattr(result, "reaction", None), "document_id", None)
        for message in messages
        for result in (getattr(getattr(message, "reactions", None), "results", None) or [])
    }
    custom_ids.update(
        document_id
        for message in messages
        for document_id in message_json(message).get("custom_emoji_ids", [])
    )
    custom_ids.discard(None)
    custom_alts = {}
    custom_paths = {}
    if custom_ids:
        try:
            documents = await client(functions.messages.GetCustomEmojiDocumentsRequest(list(custom_ids)))
            for document in documents:
                custom_paths[document.id] = await custom_emoji_preview_path(client, document)
                for attribute in getattr(document, "attributes", []) or []:
                    if isinstance(attribute, types.DocumentAttributeCustomEmoji):
                        custom_alts[document.id] = getattr(attribute, "alt", "")
                        break
        except Exception as exc:
            LOGGER.debug("could not resolve custom reaction emoji error=%s", type(exc).__name__)
    result["messages"] = merge_history_rows(previous_rows, render_history(
        messages, reply_targets, {**previews_cached, **previews},
        {**alts_cached, **custom_alts}, {**images_cached, **{k: v for k, v in custom_paths.items() if v}}))
    put_cached(cache_key, result)
    return history_window(result, limit)


async def cmd_custom_reactions(client):
    from telethon import functions
    from telethon.tl import types

    if not await client.is_user_authorized():
        return err("not signed in")
    recent = await client(functions.messages.GetRecentStickersRequest(hash=0, attached=True))
    options = []
    for document in getattr(recent, "stickers", []) or []:
        for attribute in getattr(document, "attributes", []) or []:
            if isinstance(attribute, types.DocumentAttributeCustomEmoji):
                options.append({
                    "id": document.id,
                    "alt": getattr(attribute, "alt", ""),
                    "image_path": await custom_emoji_preview_path(client, document),
                })
                break
    return {"ok": True, "items": options[:24]}


def invalidate_message_cache(peer_id):
    cache = read_cache()
    prefix = f"messages:{peer_id}:"
    changed = False
    for key, entry in cache.items():
        if key.startswith(prefix) and isinstance(entry, dict) and entry.get("version") == CACHE_VERSION:
            entry["dirty"] = True
            changed = True
    if changed:
        write_cache(cache)


async def cmd_vote(client, peer_id, message_id, option_list):
    from telethon import functions

    if not await client.is_user_authorized():
        return err("not signed in")
    peer = input_peer(peer_id)
    message = await client.get_messages(peer, ids=message_id)
    if isinstance(message, list):
        message = message[0] if message else None
    poll_media = getattr(message, "poll", None) if message is not None else None
    if poll_media is None:
        return err("message is not a poll")
    if getattr(poll_media.poll, "closed", False):
        return err("poll is closed")
    try:
        options = [bytes.fromhex(value) for value in option_list.split(",") if value]
    except ValueError:
        return err("invalid poll option")
    valid_options = {answer.option for answer in poll_media.poll.answers}
    if any(option not in valid_options for option in options):
        return err("unknown poll option")
    await client(functions.messages.SendVoteRequest(
        peer=peer, msg_id=message_id, options=options,
    ))
    invalidate_message_cache(peer_id)
    return {"ok": True}


async def cmd_react(client, peer_id, message_id, emoji):
    from telethon import functions
    from telethon.tl import types

    if not await client.is_user_authorized():
        return err("not signed in")
    if not emoji:
        return err("reaction is empty")
    custom_id = None
    if emoji.startswith("custom:"):
        try:
            custom_id = int(emoji.split(":", 1)[1])
        except ValueError:
            return err("invalid custom reaction")
    peer = input_peer(peer_id)
    message = await client.get_messages(peer, ids=message_id)
    if isinstance(message, list):
        message = message[0] if message else None
    if message is None:
        return err("message not found")
    reactions = getattr(message, "reactions", None)
    chosen = []
    already_chosen = False
    for result in (getattr(reactions, "results", None) or []):
        reaction = getattr(result, "reaction", None)
        current_emoji = getattr(reaction, "emoticon", None)
        current_custom_id = getattr(reaction, "document_id", None)
        if (current_emoji or current_custom_id) and getattr(result, "chosen_order", None) is not None:
            if (custom_id is not None and current_custom_id == custom_id) or (custom_id is None and current_emoji == emoji):
                already_chosen = True
            else:
                chosen.append(reaction)
    if not already_chosen:
        chosen.append(types.ReactionCustomEmoji(custom_id) if custom_id is not None else types.ReactionEmoji(emoji))
    await client(functions.messages.SendReactionRequest(
        peer=peer, msg_id=message_id, reaction=chosen,
    ))
    # The background refresh only fetches the newest messages, so a reaction on
    # an older one would never reach the cache: write it there directly.
    try:
        updated = await client.get_messages(peer, ids=message_id)
        if isinstance(updated, list):
            updated = updated[0] if updated else None
        if updated is not None:
            update_cached_reactions(peer_id, message_id, message_json(updated).get("reactions", []))
    except Exception as exc:
        LOGGER.warning("reaction cache update failed error=%s", type(exc).__name__)
    invalidate_message_cache(peer_id)
    return {"ok": True, "emoji": emoji, "removed": already_chosen}


def update_cached_reactions(peer_id, message_id, reactions):
    cache = read_cache()
    prefix = f"messages:{peer_id}:"
    changed = False
    for key, entry in cache.items():
        if not key.startswith(prefix) or not isinstance(entry, dict) or entry.get("version") != CACHE_VERSION:
            continue
        for row in entry.get("value", {}).get("messages", []):
            for item in [row, *row.get("album", [])]:
                if item.get("id") != message_id:
                    continue
                known = {r.get("document_id"): r for r in item.get("reactions", []) if r.get("custom")}
                item["reactions"] = [
                    {**r, "alt": known.get(r.get("document_id"), {}).get("alt"),
                     "image_path": known.get(r.get("document_id"), {}).get("image_path")}
                    if r.get("custom") else r
                    for r in reactions
                ]
                changed = True
    if changed:
        write_cache(cache)


def remember_sent_message(peer_id, message):
    cache = read_cache()
    prefix = f"messages:{peer_id}:"
    changed = False
    for key, entry in cache.items():
        if not key.startswith(prefix) or not isinstance(entry, dict) or entry.get("version") != CACHE_VERSION:
            continue
        result = entry.get("value", {})
        rows = [row for row in result.get("messages", []) if row["id"] != message["id"]]
        rows.append(message)
        rows.sort(key=lambda row: row["id"])
        entry["value"] = {**result, "messages": rows}
        entry["dirty"] = True
        changed = True
    if changed:
        write_cache(cache)


async def cmd_send(client, peer_id, text, reply_to_id=None):
    if not await client.is_user_authorized():
        return err("not signed in")
    if not text.strip():
        return err("empty message")
    sent = await client.send_message(input_peer(peer_id), text, reply_to=reply_to_id)
    date = int(sent.date.timestamp()) if getattr(sent, "date", None) else int(time.time())
    update_cached_chat(peer_id, {"last": (sent.message or "")[:200], "lastOut": True,
                                 "lastMedia": None, "date": date, "lastMessageId": sent.id})
    item = message_json(sent)
    remember_sent_message(peer_id, item)
    return {"ok": True, "peer_id": peer_id, "message": item}


async def cmd_send_file(client, peer_id, filename, reply_to_id=None):
    if not await client.is_user_authorized():
        return err("not signed in")
    path = Path(filename).expanduser()
    if not path.is_file():
        return err("file not found")
    entity = await client.get_entity(input_peer(peer_id))
    if not await can_send_to(client, peer_id, entity):
        return err("нет прав на отправку")
    sent = await client.send_file(entity, str(path), reply_to=reply_to_id)
    if isinstance(sent, list):
        sent = sent[0] if sent else None
    if sent is None:
        return err("Telegram не принял файл")
    summary = message_json(sent)
    update_cached_chat(peer_id, {"last": summary["text"][:200], "lastOut": True,
                                 "lastMedia": summary["media"] or "файл",
                                 "date": summary["date"], "lastMessageId": sent.id})
    remember_sent_message(peer_id, summary)
    return {"ok": True, "peer_id": peer_id, "message": summary}


async def cmd_download(client, peer_id, message_id, include_album=True):
    if not await client.is_user_authorized():
        return err("not signed in")
    peer = input_peer(peer_id)
    message = await client.get_messages(peer, ids=message_id)
    if isinstance(message, list):
        message = message[0] if message else None
    if message is None or not getattr(message, "media", None):
        return err("у сообщения нет файла")
    dest_dir = Path("/sdcard/Download")
    dest_dir.mkdir(parents=True, exist_ok=True)
    album = [message]
    grouped_id = getattr(message, "grouped_id", None)
    if include_album and grouped_id is not None:
        try:
            recent = await client.get_messages(peer, limit=100)
            album = [m for m in recent if getattr(m, "grouped_id", None) == grouped_id] or album
        except Exception:
            pass
    paths = []
    for member in album:
        if not getattr(member, "media", None):
            continue
        file = getattr(member, "file", None)
        name = Path(getattr(file, "name", None) or "media").name
        dest = dest_dir / f"omagram-{abs(peer_id)}-{member.id}-{name}"
        result = await client.download_media(member, file=str(dest))
        if result:
            paths.append(str(dest))
    if not paths:
        return err("не удалось скачать файл")
    return {"ok": True, "path": paths[0], "paths": paths, "count": len(paths)}


async def cmd_read(client, peer_id):
    if not await client.is_user_authorized():
        return err("not signed in")
    await client.send_read_acknowledge(input_peer(peer_id))
    mark_cached_read(peer_id)
    return {"ok": True}


async def cmd_login(client, step, value):
    from telethon.errors import (
        ApiIdInvalidError,
        FloodWaitError,
        PasswordHashInvalidError,
        PhoneCodeEmptyError,
        PhoneCodeExpiredError,
        PhoneCodeHashEmptyError,
        PhoneCodeInvalidError,
        PhoneNumberFloodError,
        PhoneNumberInvalidError,
        PhonePasswordFloodError,
        SessionPasswordNeededError,
    )
    from telethon import utils

    cfg = config()
    pending = read_json(PENDING, {})

    def wait_text(seconds):
        seconds = max(1, int(seconds))
        hours, rest = divmod(seconds, 3600)
        minutes = max(1, rest // 60) if rest else 0
        if hours:
            return f"{hours} ч" + (f" {minutes} мин" if minutes else "")
        return f"{minutes} мин" if minutes else f"{seconds} с"

    def notice(word, ok=False, **extra):
        cfg["notice"] = word
        save_config(cfg)
        out = {"ok": ok, "notice": word, "authorized": ok}
        out.update(extra)
        return out

    def blocked(phone=None):
        until = cfg.get("login_blocked_until") or 0
        left = int(until - time.time())
        if left <= 0:
            cfg.pop("login_blocked_until", None)
            cfg.pop("login_blocked_phone", None)
            save_config(cfg)
            return None
        # The limit is per number. A different number may be tried at once.
        if phone and cfg.get("login_blocked_phone") and phone != cfg["login_blocked_phone"]:
            cfg.pop("login_blocked_until", None)
            cfg.pop("login_blocked_phone", None)
            save_config(cfg)
            return None
        return notice(
            f"Telegram временно заблокировал вход для этого номера. "
            f"Осталось {wait_text(left)}; не нажимайте «получить код» — "
            f"каждая новая попытка продлевает блокировку."
        )

    def block(seconds, word, phone=None):
        until = int(time.time()) + max(1, int(seconds))
        cfg["login_blocked_until"] = until
        cfg["login_blocked_phone"] = phone
        cfg["notice"] = word
        save_config(cfg)
        return {"ok": False, "notice": word, "authorized": False, "blocked_until": until}

    def flood(exc, phone=None):
        # PHONE_PASSWORD_FLOOD has no timer: Telegram's login limit is per day.
        if isinstance(exc, FloodWaitError):
            seconds = int(getattr(exc, "seconds", 0) or 0)
            return block(seconds, f"слишком часто, подождите {wait_text(seconds)}", phone)
        return block(86400, "слишком много попыток входа для этого номера. "
                            "Telegram не называет точный срок: попробуйте не раньше чем через сутки.",
                     phone)

    def clear():
        cfg.pop("login_blocked_until", None)
        cfg.pop("login_blocked_phone", None)
        cfg.pop("notice", None)
        save_config(cfg)

    def save_pending(data):
        write_json(PENDING, data)

    if step in ("phone", "resend"):
        if step == "resend":
            from telethon.tl.functions.auth import ResendCodeRequest

            phone = pending.get("phone")
            if not phone or not pending.get("phone_code_hash") or not pending.get("resend_at") or pending.get("need_password"):
                return err("no_alternate_delivery")
            if time.time() < pending["resend_at"]:
                return err("resend_not_ready")
        else:
            if await client.is_user_authorized():
                return {"ok": True, "authorized": True, "notice": "вход уже выполнен"}
            phone = "".join(ch for ch in value.strip() if ch.isdigit() or ch == "+")
            if len(phone.lstrip("+")) < 6:
                return notice("номер выглядит неполным")
        b = blocked(phone)
        if b:
            return b
        if step == "phone" and pending.get("phone") == phone and pending.get("phone_code_hash"):
            return {"ok": True, "authorized": False, "notice": cfg.get("notice"),
                    "pending": login_pending_json(pending)}
        try:
            if step == "resend":
                sent = await client(ResendCodeRequest(phone, pending["phone_code_hash"]))
            else:
                sent = await client.send_code_request(phone)
        except PhoneCodeExpiredError:
            save_pending({})
            return notice("Срок действия запроса истёк. Запросите новый код.",
                          pending=login_pending_json({}))
        except PhoneNumberInvalidError:
            LOGGER.info("login RPC step=%s error=%s", step, type(sys.exception()).__name__)
            return notice("Telegram не принимает этот номер")
        except ApiIdInvalidError:
            LOGGER.info("login RPC step=%s error=%s", step, type(sys.exception()).__name__)
            return notice("ключи API не подходят. Проверьте их в настройках OmaGram Widget.")
        except (FloodWaitError, PhoneNumberFloodError, PhonePasswordFloodError) as e:
            LOGGER.info("login RPC step=%s error=%s", step, type(sys.exception()).__name__)
            return flood(e, phone)
        except Exception as e:
            LOGGER.info("login RPC step=%s error=%s", step, type(sys.exception()).__name__)
            return notice(f"не вышло: {type(e).__name__}")
        delivery = type(sent.type).__name__
        LOGGER.info("login RPC step=%s result=code_requested delivery=%s next=%s timeout=%s",
                    step, delivery, type(sent.next_type).__name__, sent.timeout)
        delivery_notice = {
            "SentCodeTypeApp": "Telegram отправил код в служебный чат «Telegram» на уже авторизованном устройстве.",
            "SentCodeTypeSms": "Telegram выбрал доставку кода по SMS.",
            "SentCodeTypeSmsPhrase": "Telegram выбрал доставку фразы по SMS.",
            "SentCodeTypeSmsWord": "Telegram выбрал доставку слова по SMS.",
            "SentCodeTypeCall": "Telegram выбрал доставку кода звонком.",
            "SentCodeTypeFlashCall": "Telegram выбрал проверку входящим звонком.",
            "SentCodeTypeMissedCall": "Telegram выбрал проверку пропущенным звонком.",
            "SentCodeTypeEmailCode": "Telegram выбрал доставку кода по электронной почте.",
            "SentCodeTypeFragmentSms": "Telegram выбрал получение кода через Fragment.",
            "SentCodeTypeFirebaseSms": "Telegram запросил подтверждение приложения для доставки SMS.",
            "SentCodeTypeSetUpEmailRequired": "Telegram требует настроить электронную почту для входа.",
        }
        pending = {"phone": phone, "phone_code_hash": sent.phone_code_hash,
                   "alternate_delivery": sent.next_type is not None}
        if sent.next_type is not None:
            pending["resend_at"] = int(time.time()) + (sent.timeout or 0)
        save_pending(pending)
        save_session(client)
        clear()
        return notice(delivery_notice.get(delivery, f"Telegram принял запрос кода ({delivery})."),
                      ok=True, authorized=False, pending=login_pending_json(pending))

    if step == "code":
        phone = pending.get("phone")
        b = blocked(phone)
        if b:
            return b
        if not phone:
            return notice("сначала номер телефона")
        code = value.strip()
        compact = "".join(code.split())
        if compact.isdigit():
            code = compact
        if not code:
            return notice("введите код из сообщения")
        try:
            await client.sign_in(phone=phone, code=code,
                                 phone_code_hash=pending.get("phone_code_hash"))
        except SessionPasswordNeededError:
            LOGGER.info("login RPC step=%s error=%s", step, type(sys.exception()).__name__)
            pending["need_password"] = True
            save_pending(pending)
            save_session(client)
            return notice("нужен пароль двухэтапной проверки", ok=True, authorized=False,
                          pending={"phone": True, "password": True})
        except PhoneCodeInvalidError:
            LOGGER.info("login RPC step=%s error=PhoneCodeInvalidError", step)
            return notice("Telegram не принял код. Проверьте код из последнего запроса именно в OmaGram Widget.")
        except PhoneCodeExpiredError:
            LOGGER.info("login RPC step=%s error=PhoneCodeExpiredError", step)
            save_pending({})
            return notice("Срок действия кода истёк. Запросите новый код.",
                          pending=login_pending_json({}))
        except (PhoneCodeEmptyError, PhoneCodeHashEmptyError):
            LOGGER.info("login RPC step=%s error=%s", step, type(sys.exception()).__name__)
            return notice("код не подошёл, запросите новый: «другой номер» и номер снова")
        except (FloodWaitError, PhoneNumberFloodError, PhonePasswordFloodError) as e:
            LOGGER.info("login RPC step=%s error=%s", step, type(sys.exception()).__name__)
            return flood(e, phone)
        except Exception as e:
            LOGGER.info("login RPC step=%s error=%s", step, type(sys.exception()).__name__)
            return notice(f"не вышло: {type(e).__name__}")
        save_pending({})
        save_session(client)
        me = await client.get_me()
        clear()
        return {"ok": True, "authorized": True, "notice": f"вход: {utils.get_display_name(me)}"}

    if step == "password":
        phone = pending.get("phone")
        b = None if pending.get("qr") else blocked(phone)
        if b:
            return b
        if not phone and not pending.get("qr"):
            return notice("сначала номер телефона")
        try:
            await client.sign_in(password=value)
        except PasswordHashInvalidError:
            LOGGER.info("login RPC step=%s error=%s", step, type(sys.exception()).__name__)
            return notice("пароль неверный")
        except (FloodWaitError, PhoneNumberFloodError, PhonePasswordFloodError) as e:
            LOGGER.info("login RPC step=%s error=%s", step, type(sys.exception()).__name__)
            return flood(e, phone)
        except Exception as e:
            LOGGER.info("login RPC step=%s error=%s", step, type(sys.exception()).__name__)
            return notice(f"не вышло: {type(e).__name__}")
        save_pending({})
        save_session(client)
        me = await client.get_me()
        clear()
        return {"ok": True, "authorized": True, "notice": f"вход: {utils.get_display_name(me)}"}

    return err("unknown login step")


async def cmd_logout(client):
    server_closed = False
    try:
        if await client.is_user_authorized():
            server_closed = bool(await client.log_out())
        else:
            server_closed = True
    except Exception as exc:
        LOGGER.warning("logout: server session not closed error=%s", type(exc).__name__)
    with session_lock():
        SESSION.unlink(missing_ok=True)
        SESSION_KEY.unlink(missing_ok=True)
    for path in (PEERS, PENDING, PERMISSIONS):
        try:
            path.unlink()
        except Exception:
            pass
    cfg = config()
    cfg.pop("notice", None)
    save_config(cfg)
    try:
        CACHE.unlink()
    except OSError:
        pass
    LOGGER.info("logout: local session removed server_closed=%s", server_closed)
    return {"ok": True, "server_closed": server_closed}


def cmd_proxy(args):
    cfg = config()
    if not args or args[0] == "get":
        return {"ok": True, "proxy": public_proxy(cfg.get("proxy"))}
    what = args[0]
    if what == "off":
        cfg.pop("proxy", None)
        save_config(cfg)
        return {"ok": True, "proxy": None}
    if what == "mtproxy":
        if len(args) < 4:
            return err("usage: proxy mtproxy <host> <port> <secret>")
        cfg["proxy"] = {"type": "mtproxy", "host": args[1], "port": int(args[2]), "secret": args[3]}
        save_config(cfg)
        return {"ok": True, "proxy": {"type": "mtproxy", "host": args[1], "port": int(args[2])}}
    if what == "socks5":
        if len(args) < 3:
            return err("usage: proxy socks5 <host> <port> [user] [password]")
        cfg["proxy"] = {
            "type": "socks5",
            "host": args[1],
            "port": int(args[2]),
            "user": args[3] if len(args) > 3 else None,
            "password": args[4] if len(args) > 4 else None,
        }
        save_config(cfg)
        return {"ok": True, "proxy": {"type": "socks5", "host": args[1], "port": int(args[2])}}
    return err("unknown proxy type")


def cmd_archive(args):
    if not args or args[0] not in ("on", "off"):
        return err("usage: archive on|off")
    cfg = config()
    cfg["archive_in_all"] = args[0] == "on"
    save_config(cfg)
    # Rebuild the cached All list from the cached All + Archive lists so this
    # setting takes effect immediately without forcing a slow Telegram fetch.
    cache = read_cache()
    all_key = "chats:0:2000"
    archive_key = "chats:1:2000"
    all_item = cache.get(all_key)
    archive_item = cache.get(archive_key)
    if (isinstance(all_item, dict) and all_item.get("version") == CACHE_VERSION
            and isinstance(archive_item, dict) and archive_item.get("version") == CACHE_VERSION):
        all_result = all_item.get("value", {})
        archive_result = archive_item.get("value", {})
        all_chats = all_result.get("chats", [])
        archived = archive_result.get("chats", [])
        archived_ids = {c.get("id") for c in archived}
        ordinary = [c for c in all_chats if c.get("id") not in archived_ids and not c.get("archived")]
        chosen = sorted(archived + ordinary if cfg["archive_in_all"] else ordinary, key=all_chats_order)
        all_result = {**all_result, "folder": 0, "chats": chosen,
                      "unread": sum(c.get("unread", 0) for c in chosen)}
        cache[all_key] = {"version": CACHE_VERSION, "time": time.time(), "value": all_result}
        folders_item = cache.get("folders")
        if isinstance(folders_item, dict) and folders_item.get("version") == CACHE_VERSION:
            folders_result = folders_item.get("value", {})
            rows = [row for row in folders_result.get("folders", []) if row.get("id") != 1]
            if rows and rows[0].get("id") == 0:
                rows[0] = {**rows[0], "count": len(chosen),
                           "unread": sum(c.get("unread", 0) for c in chosen)}
            folders_item["value"] = {**folders_result, "folders": rows}
            folders_item["time"] = time.time()
            cache["folders"] = folders_item
        write_cache(cache)
    return {"ok": True, "archive_in_all": cfg["archive_in_all"]}


def clear_cache(scope):
    cache = read_cache() if scope in ("chats", "folders", "media") else {}
    if scope == "all":
        for path in (CACHE, PERMISSIONS, PEERS):
            try:
                path.unlink()
            except OSError:
                pass
        if MEDIA_DIR.exists():
            import shutil
            shutil.rmtree(MEDIA_DIR)
    elif scope == "chats":
        cache = {k: v for k, v in cache.items()
                 if not k.startswith(("chats:", "messages:", "read-through:"))}
        write_cache(cache)
    elif scope == "folders":
        cache.pop("folders", None)
        write_cache(cache)
    elif scope == "media":
        if MEDIA_DIR.exists():
            import shutil
            shutil.rmtree(MEDIA_DIR)
        cache = {k: v for k, v in cache.items()
                 if not k.startswith(("messages:", "feed-media:"))}
        write_cache(cache)
    elif scope == "permissions":
        try:
            PERMISSIONS.unlink()
        except OSError:
            pass
    else:
        return err("unknown cache type")
    return {"ok": True, "cleared": scope}


def cmd_cache(args):
    if not args:
        return err("usage: cache clear|ttl ...")
    if args == ["encrypt"]:
        return encrypt_existing_cache()
    if args[0] == "clear":
        return clear_cache(args[1] if len(args) > 1 else "all")
    if args[0] == "ttl":
        if len(args) not in (3, 5) or args[1] not in DEFAULT_CACHE_TTL:
            return err("usage: cache ttl <kind> <seconds> or cache ttl <kind> <hours> <minutes> <seconds>")
        if len(args) == 5:
            fields = [value.strip() or "0" for value in args[2:]]
            if any(not re.fullmatch(r"[0-9]{1,6}", value) for value in fields):
                return err("invalid_timer")
            hours, minutes, seconds = map(int, fields)
            if minutes > 59 or seconds > 59:
                return err("invalid_timer")
            seconds += hours * 3600 + minutes * 60
        else:
            try:
                seconds = int(args[2])
            except ValueError:
                return err("seconds must be a number")
        bounds = {"chats": (15, 31536000), "text": (60, 31536000),
                  "folders": (15, 31536000), "media": (60, 31536000),
                  "permissions": (60, 31536000)}
        low, high = bounds[args[1]]
        if not low <= seconds <= high:
            return err(f"lifetime must be {low}..{high} seconds")
        handle = wait_lock(timeout=3, path=TTL_LOCK)
        if handle is None:
            return err("ttl_busy")
        with handle:
            overrides = read_json(TTL_CONFIG, {})
            overrides[args[1]] = seconds
            write_json(TTL_CONFIG, overrides, private=True)
            return {"ok": True, "cache_ttl": config()["cache_ttl"]}
    return err("usage: cache clear|ttl ...")


def cmd_logging(args):
    if not args or args[0] not in ("on", "off"):
        return err("usage: logging on|off")
    cfg = config()
    was_enabled = cfg.get("logging_enabled", True)
    cfg["logging_enabled"] = args[0] == "on"
    save_config(cfg)
    configure_logging(cfg["logging_enabled"])
    if cfg["logging_enabled"] and not was_enabled:
        LOGGER.info("logging enabled by user")
    return {"ok": True, "logging_enabled": cfg["logging_enabled"], "log_file": str(LOG_FILE)}


async def connect_diagnostic(client, operation, proxy):
    try:
        tunnel_visible = any(name.startswith(("tun", "tap", "wg"))
                             for _, name in socket.if_nameindex())
    except OSError:
        tunnel_visible = "unknown"
    started = time.monotonic()
    LOGGER.info("connection start operation=%s transport=%s tunnel_visible=%s",
                operation, (proxy or {}).get("type", "direct"), tunnel_visible)
    attempts = 3 if (proxy or {}).get("type") == "mtproxy" else 1
    for attempt in range(1, attempts + 1):
        try:
            await client.connect()
        except Exception as exc:
            LOGGER.warning("connection failed operation=%s error=%s ms=%d attempt=%d/%d",
                           operation, type(exc).__name__, (time.monotonic() - started) * 1000,
                           attempt, attempts)
            if attempt == attempts or not isinstance(exc, (EOFError, ConnectionError)):
                raise
            await client.disconnect()
            await asyncio.sleep(0.35 * attempt)
        else:
            elapsed = int((time.monotonic() - started) * 1000)
            LOGGER.info("connection ready operation=%s ms=%d attempt=%d/%d",
                        operation, elapsed, attempt, attempts)
            return elapsed


async def proxy_host_ping(host):
    try:
        proc = await asyncio.create_subprocess_exec(
            "ping", "-n", "-q", "-c", "3", "-W", "1", "--", host,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "LC_ALL": "C"},
        )
    except OSError as exc:
        return {"error": type(exc).__name__}
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=6)
    except (TimeoutError, asyncio.CancelledError):
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        if asyncio.current_task().cancelling():
            raise
        return {"error": "TimeoutError"}
    output = stdout.decode(errors="replace")
    matches = re.search(r"(\d+) packets transmitted, (\d+) received", output)
    rtt = re.search(r"= [\d.]+/([\d.]+)/[\d.]+/[\d.]+ ms", output)
    if rtt and matches:
        sent, received = map(int, matches.groups())
        return {"ms": float(rtt.group(1)), "sent": sent, "received": received}
    return {"error": "NoReply" if proc.returncode == 1 else "PingUnavailable"}


async def proxy_tcp_probe(host, port):
    started = time.monotonic()
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5)
    except (OSError, TimeoutError) as exc:
        return {"error": type(exc).__name__, "ms": round((time.monotonic() - started) * 1000, 1)}
    try:
        peer = writer.get_extra_info("peername")[0]
        address = ipaddress.ip_address(peer.split("%", 1)[0])
        return {"ms": round((time.monotonic() - started) * 1000, 1),
                "local": address.is_loopback or bool(getattr(address, "ipv4_mapped", None)
                                                     and address.ipv4_mapped.is_loopback)}
    finally:
        writer.close()
        await writer.wait_closed()


async def cmd_proxy_test(client, proxy):
    from telethon.tl.functions import PingRequest

    LOGGER.info("proxy test started transport=%s", proxy["type"])
    icmp, tcp = await asyncio.gather(proxy_host_ping(proxy["host"]),
                                    proxy_tcp_probe(proxy["host"], int(proxy["port"])))
    LOGGER.info("proxy ICMP result=%s", icmp)
    LOGGER.info("proxy TCP result=%s", tcp)
    result = {"icmp": icmp, "tcp": tcp, "connected": False}
    stage = "telegram-connect"
    try:
        result["ms"] = await asyncio.wait_for(
            connect_diagnostic(client, "proxy-test", proxy), timeout=17)
        result["connected"] = client.is_connected()
        if not result["connected"]:
            return err("Disconnected", **result)
        stage = "telegram-ping"
        started = time.monotonic()
        LOGGER.info("proxy Telegram ping started")
        await asyncio.wait_for(client(PingRequest(ping_id=time.time_ns())), timeout=3)
        result["telegram_ms"] = round((time.monotonic() - started) * 1000, 1)
        LOGGER.info("proxy Telegram ping result ms=%s", result["telegram_ms"])

        if session_string():
            stage = "telegram-chats"
            started = time.monotonic()
            LOGGER.info("proxy Telegram chats check started")
            try:
                await asyncio.wait_for(client.get_dialogs(limit=1), timeout=4)
            except Exception:
                result["chats_ok"] = False
                raise
            result["chats_ok"] = True
            result["chats_ms"] = round((time.monotonic() - started) * 1000, 1)
            LOGGER.info("proxy Telegram chats check result ms=%s", result["chats_ms"])
    except Exception as exc:
        LOGGER.warning("proxy test failed stage=%s error=%s", stage, type(exc).__name__)
        return err(type(exc).__name__, **result)
    return {"ok": True, **result}


# ---------------------------------------------------------------- demo

def demo(cmd, args):
    folders = [
        {"id": 0, "title": "Все", "emoji": None, "unread": 21, "count": 5},
        {"id": 2, "title": "Работа", "emoji": "💼", "unread": 5, "count": 1},
        {"id": 3, "title": "Каналы", "emoji": "📣", "unread": 14, "count": 2},
    ]
    chats = [
        {"id": 1, "kind": "user", "title": "Мама", "unread": 2, "muted": False, "pinned": True,
         "date": int(time.time()) - 300, "last": "позвони как сможешь", "lastOut": False},
        {"id": 2, "kind": "channel", "title": "exteraGram", "unread": 14, "muted": False, "pinned": False,
         "date": int(time.time()) - 900, "last": "Новая бета: прокси и папки", "lastOut": False},
        {"id": 3, "kind": "channel", "title": "Omarchy", "unread": 0, "muted": False, "pinned": False,
         "date": int(time.time()) - 4000, "last": "Hyprland 0.5 вышел", "lastOut": True},
        {"id": 4, "kind": "group", "title": "работа · фронт", "unread": 5, "muted": True, "pinned": False,
         "date": int(time.time()) - 8000, "last": "Аня: макет в фигме обновила", "lastOut": False},
        {"id": 5, "kind": "user", "title": "Димка", "unread": 0, "muted": False, "pinned": False,
         "date": int(time.time()) - 9000, "last": "ок, до вечера", "lastOut": True},
    ]
    msgs = [
        {"id": 101, "text": "привет", "date": int(time.time()) - 900, "out": False, "sender": "Мама", "media": None, "service": False},
        {"id": 102, "text": "не забудь про документы", "date": int(time.time()) - 840, "out": False, "sender": "Мама", "media": None, "service": False},
        {"id": 103, "text": "хорошо, вечером заеду", "date": int(time.time()) - 600, "out": True, "sender": None, "media": None, "service": False},
        {"id": 104, "text": "и купи хлеба", "date": int(time.time()) - 300, "out": False, "sender": "Мама", "media": None, "service": False},
        {"id": 105, "text": "", "date": int(time.time()) - 200, "out": False, "sender": "Мама", "media": "фото", "service": False},
    ]

    def in_folder(folder_id):
        if folder_id == 2:
            return [c for c in chats if c["id"] == 4]
        if folder_id == 3:
            return [c for c in chats if c["kind"] == "channel"]
        return chats

    me = {"id": 1, "name": "Вы", "username": "you", "phone": "+7…"}
    base = {"ok": True, "authorized": True, "me": me, "notice": None, "proxy": None,
            "api_missing": False, "pending": {"phone": False, "password": False}}
    if cmd == "status":
        return base
    if cmd == "overview":
        limit = int(args[0]) if args else 3
        return {**base, "folders": folders, "unread": 21, "chats": chats[:limit]}
    if cmd == "folders":
        return {"ok": True, "folders": folders}
    if cmd == "chats":
        folder_id = int(args[0]) if args else 0
        limit = int(args[1]) if len(args) > 1 else 50
        chosen = in_folder(folder_id)
        return {"ok": True, "folder": folder_id,
                "unread": sum(c["unread"] for c in chosen), "chats": chosen[:limit]}
    if cmd == "messages":
        return {"ok": True, "chat": {"id": 1, "title": "Мама", "kind": "user"}, "messages": msgs}
    if cmd == "send":
        return {"ok": True, "message": {"id": 999, "date": int(time.time())}}
    if cmd in ("read", "logout"):
        return {"ok": True}
    return {"ok": True, "demo": True}


# ---------------------------------------------------------------- main

def wait_lock(timeout=170, *, path=LOCK, background=False):
    ensure_dir()
    handle = open(path, "a")
    deadline = time.monotonic() + timeout
    while True:
        if not background or not active_chat_waiting():
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return handle
            except BlockingIOError:
                pass
        if time.monotonic() >= deadline:
            handle.close()
            if timeout != 170:
                return None
            LOGGER.warning("helper lock remained busy")
            print(json.dumps({"ok": False, "error": "busy"}))
            raise SystemExit(0)
        time.sleep(0.2)


def cmd_qr(action):
    state = read_json(QR_STATE, {})
    if action == "status":
        if state.get("phase") == "waiting" and time.time() >= state["expires"]:
            return {"ok": True, "phase": "expired"}
        return {"ok": True, **state}
    if action == "cancel":
        if state.get("image"):
            Path(state["image"]).unlink(missing_ok=True)
        QR_STATE.unlink(missing_ok=True)
        QR_BROWSER.unlink(missing_ok=True)
        return {"ok": True}
    if action == "browser":
        return start_qr_browser()
    if action != "start":
        return err("unknown QR action")
    if state.get("phase") in ("starting", "waiting") and time.time() < state["expires"]:
        return {"ok": True, **state}
    if state.get("image"):
        Path(state["image"]).unlink(missing_ok=True)
    attempt = uuid.uuid4().hex
    state = {"attempt": attempt, "phase": "starting", "expires": int(time.time()) + 30}
    write_json(QR_STATE, state, private=True)
    try:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_qr-worker", attempt],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except OSError as exc:
        state = {"phase": "error", "error": type(exc).__name__}
        write_json(QR_STATE, state, private=True)
    return {"ok": True, **state}


def start_qr_browser():
    browser = read_json(QR_BROWSER, {})
    if browser.get("endpoint_only") and browser.get("expires", 0) > time.time():
        return {"ok": True}
    try:
        interfaces = json.loads(subprocess.check_output(
            ["ip", "-j", "-4", "addr", "show", "up"], stderr=subprocess.DEVNULL, timeout=3))
    except (OSError, subprocess.SubprocessError, ValueError):
        return err("local_network_unavailable")
    address = next((entry["local"] for interface in interfaces
                    if interface["ifname"].startswith(("wlan", "ap", "eth"))
                    for entry in interface.get("addr_info", [])
                    if entry.get("scope") == "global"
                    and ipaddress.IPv4Address(entry["local"]).is_private), None)
    if not address:
        return err("local_network_unavailable")
    control = {"attempt": uuid.uuid4().hex, "expires": int(time.time()) + 180,
               "address": address, "endpoint_only": True}
    write_json(QR_BROWSER, control, private=True)
    try:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_qr-browser", control["attempt"]],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except OSError:
        QR_BROWSER.unlink(missing_ok=True)
        return err("browser_start_failed")
    return {"ok": True}


def serve_qr_browser(attempt):
    from http.server import BaseHTTPRequestHandler, HTTPServer

    control = read_json(QR_BROWSER, {})
    if control.get("attempt") != attempt:
        return
    path = "/"
    first_view = True

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(2)
            super().setup()

        def log_message(self, *_):
            pass

        def do_GET(self):
            nonlocal first_view
            if (self.path not in (path, path + "?new=1") or time.time() >= control["expires"]
                    or read_json(QR_BROWSER, {}).get("attempt") != attempt):
                self.send_error(404)
                return
            if first_view or self.path.endswith("?new=1"):
                first_view = False
                with wait_lock():
                    if read_json(QR_BROWSER, {}).get("attempt") != attempt:
                        self.send_error(404)
                        return
                    state = cmd_qr("start")
            else:
                state = cmd_qr("status")
            phase = state.get("phase")
            refresh = ""
            if phase == "waiting":
                try:
                    png = Path(state["image"]).read_bytes()
                except OSError:
                    self.send_error(410)
                    return
                refresh = f'<meta http-equiv="refresh" content="{max(1, state["expires"] - int(time.time()))};url={path}">'
                encoded = base64.b64encode(png).decode("ascii")
                content = f'<img width="320" height="320" alt="QR Telegram" src="data:image/png;base64,{encoded}">'
            elif phase == "starting":
                refresh = f'<meta http-equiv="refresh" content="1;url={path}">'
                content = "Подключаюсь к Telegram…"
            elif phase in ("authorized", "password"):
                content = "QR подтверждён. Вернись в OmaGram Widget."
            else:
                content = f'QR недоступен или истёк. <a href="{path}?new=1">Создать новый</a>'
            page = (f'<!doctype html><meta charset="utf-8">{refresh}'
                    '<meta name="viewport" content="width=device-width">'
                    '<title>OmaGram Widget</title>'
                    '<main style="font:18px system-ui;text-align:center;padding:1rem">'
                    f'<h1>OmaGram Widget</h1>{content}</main>').encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(page)

    try:
        with HTTPServer((control["address"], 0), Handler) as server:
            server.timeout = 0.5
            with wait_lock():
                if read_json(QR_BROWSER, {}).get("attempt") != attempt:
                    return
                write_json(QR_BROWSER, {**control, "endpoint": f"{control['address']}:{server.server_port}"},
                           private=True)
            while time.time() < control["expires"] and read_json(QR_BROWSER, {}).get("attempt") == attempt:
                server.handle_request()
    except OSError as exc:
        LOGGER.warning("QR browser error=%s", type(exc).__name__)
    finally:
        with wait_lock():
            if read_json(QR_BROWSER, {}).get("attempt") == attempt:
                QR_BROWSER.unlink(missing_ok=True)


async def qr_worker(attempt):
    import qrcode
    from qrcode.image.pure import PyPNGImage
    from telethon.errors import SessionPasswordNeededError

    image = DIR / f"qr-{attempt}.png"

    def publish(state, *, client=None, password=False):
        with wait_lock():
            if read_json(QR_STATE, {}).get("attempt") != attempt:
                return False
            if client is not None:
                save_session(client)
                write_json(PENDING, {"need_password": True, "qr": True} if password else {})
                cfg = config()
                cfg.pop("notice", None)
                save_config(cfg)
            write_json(QR_STATE, {"attempt": attempt, **state}, private=True)
        LOGGER.info("QR login phase=%s error=%s", state["phase"], state.get("error", "-"))
        return True

    client = None
    try:
        cfg = config()
        if not api_keys_ok(cfg):
            publish({"phase": "error", "error": "api_keys_missing", "expires": int(time.time())})
            return
        client = build_client(session="")
        await asyncio.wait_for(connect_diagnostic(client, "login:qr", cfg.get("proxy")), 20)
        login = await asyncio.wait_for(client.qr_login(), 8)
        expires = int(login.expires.timestamp())
        with os.fdopen(os.open(image, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            qrcode.make(login.url, image_factory=PyPNGImage, box_size=8).save(stream)
        # Start listening before exposing the token to the UI.
        waiter = asyncio.create_task(login.wait())
        try:
            await asyncio.sleep(0)
            if publish({"phase": "waiting", "expires": expires, "image": str(image), "url": login.url}):
                await asyncio.wait_for(waiter, max(1, expires - time.time() + 8))
                publish({"phase": "authorized"}, client=client)
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
    except SessionPasswordNeededError:
        publish({"phase": "password"}, client=client, password=True)
    except TimeoutError:
        publish({"phase": "expired"})
    except Exception as exc:
        publish({"phase": "error", "error": type(exc).__name__})
    finally:
        image.unlink(missing_ok=True)
        if client is not None:
            await client.disconnect()


def cached_dialog_reply(cmd, args):
    folder_id = int(args[0]) if cmd == "chats" and args else 0
    key = "folders" if cmd == "folders" else f"chats:{folder_id}:2000"
    cached = get_cached(key, min(cache_ttl(cmd), DIALOG_REFRESH_SECONDS[cmd]))
    if cached is None:
        cached = get_cached_any(key)
        if cached is not None:
            schedule_dialog_refresh()
    if cached is None or cmd == "folders":
        return cached
    limit = int(args[1]) if len(args) > 1 else 50
    chats = cached.get("chats", [])
    if folder_id == 0:
        chats = sorted(chats, key=all_chats_order)
    reply = {**cached, "chats": chats[:limit]}
    # The folder list rides along, so the widget needs one process, not two.
    folders = get_cached_any("folders")
    if folders is not None:
        reply["folders"] = folders.get("folders", [])
    return reply


# Commands that open a Telegram connection; anything else is answered at once.
CLIENT_COMMANDS = frozenset((
    "status", "logout", "proxy", "login", "folders", "chats", "overview", "messages",
    "feed", "send", "reply", "sendfile", "replyfile", "download", "read", "vote", "react",
    "custom-reactions", "_refresh-dialogs", "_refresh-feed", "_refresh-messages",
    "_prefetch-messages",
))


async def run_async(cmd, args):
    cfg = config()
    if cmd == "qr":
        return cmd_qr(args[0] if args else "status")
    if cmd == "logging":
        return cmd_logging(args)
    if cmd == "archive":
        return cmd_archive(args)
    if cmd == "cache":
        return cmd_cache(args)
    if cmd == "feed":
        if not session_string():
            return err("not signed in")
        limit = int(args[0]) if args else 8
        mode = args[1] if len(args) > 1 else "text"
        request_feed_refresh()
        if mode != "media":
            return feed_from_cache(limit)
        cached_feed = cached_media_feed(limit)
        if cached_feed is not None:
            return cached_feed
    if cmd in ("proxy", "apikeys", "demo"):
        if cmd == "proxy" and args and args[0] == "test":
            if not cfg.get("proxy"):
                return err("proxy not configured")
            client = build_client()
            try:
                return await cmd_proxy_test(client, cfg["proxy"])
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass
        if cmd == "proxy":
            return cmd_proxy(args)
        if cmd == "apikeys":
            if len(args) != 2:
                return err("usage: apikeys <api_id> <api_hash>")
            api_id, api_hash = (arg.strip() for arg in args)
            if not re.fullmatch(r"[0-9]{1,10}", api_id) or not 1 <= int(api_id) <= 2147483647:
                return err("invalid_api_id")
            if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
                return err("invalid_api_hash")
            cfg["api_id"] = int(api_id)
            cfg["api_hash"] = api_hash.lower()
            save_config(cfg)
            if cfg["api_id"] == LEGACY_API_ID:
                return err("invalid_api_id")
            return {"ok": True, "api_missing": False}
        cfg["demo"] = (args and args[0] == "on")
        save_config(cfg)
        return {"ok": True, "demo": cfg["demo"]}

    if cfg.get("demo"):
        return demo(cmd, args)

    if cmd in ("folders", "chats") and session_string():
        result = cached_dialog_reply(cmd, args)
        if result is not None:
            return result

    if cmd == "messages" and session_string() and args and int(args[0]) != 0:
        peer_id = int(args[0])
        limit = int(args[1]) if len(args) > 1 else 40
        record_message_chat_visit(peer_id)
        schedule_message_prefetch(peer_id)
        key = f"messages:{peer_id}:{limit}"
        # Keep history available from disk, but refresh it often enough for
        # new messages and poll results to stay current.
        cached = get_cached(key, min(15, cache_ttl("text")))
        if cached is not None:
            return prepare_cached_messages(cached, peer_id, limit)
        stale = get_cached_any(key)
        if stale is not None:
            schedule_message_refresh(peer_id, limit)
            return prepare_cached_messages(stale, peer_id, limit)
        # A different history page size still contains useful messages for an
        # instant first paint. Refresh the requested page in the background.
        other_page = get_latest_message_cache(peer_id)
        if other_page is not None:
            schedule_message_refresh(peer_id, limit)
            return prepare_cached_messages(other_page, peer_id, limit)

    # The chat view asks for peer 0 while it is closed: answer without connecting.
    if cmd == "messages" and (not args or int(args[0]) == 0):
        return {"ok": True, "peer_id": 0, "chat": None, "messages": []}

    # The home widget asks for this while signed out too: answer, don't connect.
    if cmd == "overview" and not session_string():
        return status_base(cfg, read_json(PENDING, {}))

    if cmd in ("folders", "chats", "messages", "feed", "send", "reply", "sendfile", "replyfile", "download", "read", "vote", "react", "custom-reactions", "_refresh-dialogs", "_refresh-feed", "_refresh-messages", "_prefetch-messages") and not session_string():
        return err("not signed in")

    if cmd == "login" and args[:1] == ["reset"]:
        write_json(PENDING, {})
        cfg.pop("notice", None)
        save_config(cfg)
        return {"ok": True, "pending": {"phone": False, "password": False}}

    if cmd == "status":
        pending = read_json(PENDING, {})
        if pending.get("phone") or pending.get("need_password") or not session_string():
            return status_base(cfg, pending)

    if cmd not in CLIENT_COMMANDS:
        return err(f"unknown command: {cmd}")

    client = build_client()

    async def connect():
        if cfg.get("proxy"):
            await connect_diagnostic(client, cmd, cfg["proxy"])
        else:
            await client.connect()

    try:
        if cmd == "status":
            try:
                await connect()
                return await cmd_status(client)
            except Exception as exc:
                LOGGER.warning("status connection or RPC failed error=%s", type(exc).__name__)
                return {**status_base(cfg, read_json(PENDING, {})), **err(type(exc).__name__)}
        if cmd == "logout":
            await connect()
            return await cmd_logout(client)
        if cmd == "proxy":
            return err("usage: proxy mtproxy|socks5|off|test")

        if cmd == "_refresh-feed":
            if get_cached("feed-refresh", FEED_REFRESH_SECONDS) is not None:
                return {"ok": True}
            await connect()
            return await refresh_channel_posts(client)

        if cmd == "_refresh-dialogs":
            await connect()
            save_session(client)
            if not await client.is_user_authorized():
                return err("not signed in")
            archive_in_all = cfg.get("archive_in_all", True)
            dialogs_count, folders_count = await refresh_recent_dialog_cache(client, archive_in_all, limit=50)
            LOGGER.info("dialog refresh recent saved dialogs=%d folders=%d", dialogs_count, folders_count)
            if get_cached("full-dialog-attempt", FULL_DIALOG_REFRESH_SECONDS) is not None:
                return {"ok": True, "dialogs": dialogs_count, "folders": folders_count, "partial": True}
            if active_chat():
                return {"ok": True, "dialogs": dialogs_count, "folders": folders_count, "partial": True}
            put_cached("full-dialog-attempt", True)
            try:
                dialogs_count, folders_count = await asyncio.wait_for(
                    refresh_recent_dialog_cache(client, archive_in_all, yield_to_chat=True), timeout=35)
            except InterruptedError:
                LOGGER.info("dialog refresh yielded to the open chat")
                return {"ok": True, "dialogs": dialogs_count, "folders": folders_count, "partial": True}
            except DIALOG_TRANSPORT_ERRORS as exc:
                LOGGER.warning("dialog refresh full scan interrupted error=%s", type(exc).__name__)
                return {"ok": True, "dialogs": dialogs_count, "folders": folders_count, "partial": True}
            return {"ok": True, "dialogs": dialogs_count, "folders": folders_count}

        if cmd == "_refresh-messages":
            peer_id = int(args[0]) if args else 0
            limit = int(args[1]) if len(args) > 1 else 40
            await connect()
            save_session(client)
            if not await client.is_user_authorized():
                return err("not signed in")
            return await cmd_messages(client, peer_id, limit, recent=args[2:3] == ["recent"])

        if cmd == "_prefetch-messages":
            current_peer = int(args[0]) if args else 0
            await connect()
            save_session(client)
            if not await client.is_user_authorized():
                return err("not signed in")
            state = read_json(RECENT_MESSAGE_CHATS, {})
            visits = state.get("visits", {}) if isinstance(state, dict) else {}
            cache = read_cache()
            candidates = sorted(
                ((int(peer), record) for peer, record in visits.items()
                 if peer.isdigit() and int(peer) != current_peer),
                key=lambda pair: (pair[1].get("count", 0), pair[1].get("time", 0)),
                reverse=True,
            )
            refreshed = 0
            for peer_id, _record in candidates:
                key = f"messages:{peer_id}:120"
                entry = cache.get(key, {})
                fresh = (isinstance(entry, dict) and entry.get("version") == CACHE_VERSION
                         and time.time() - entry.get("time", 0) <= 60)
                if fresh:
                    continue
                await cmd_messages(client, peer_id, 120)
                refreshed += 1
                if refreshed >= 2:
                    break
            return {"ok": True, "prefetched": refreshed}

        if cmd == "login":
            step = args[0] if args and args[0] in ("phone", "code", "password", "resend", "reset") else "unknown"
            await connect_diagnostic(client, f"login:{step}", cfg.get("proxy"))
        else:
            await connect()
        save_session(client)
        if cmd == "login":
            value = " ".join(args[1:]) if len(args) > 1 else ""
            if not value and step in ("phone", "code", "password"):
                return err("missing value")
            return await cmd_login(client, step, value)
        if cmd in ("folders", "chats") and (cfg.get("proxy") or {}).get("type") == "mtproxy":
            # A cold cache must not depend on every page arriving through the proxy.
            if not await client.is_user_authorized():
                return err("not signed in")
            count, folder_count = await refresh_recent_dialog_cache(
                client, cfg.get("archive_in_all", True), limit=50)
            LOGGER.info("dialog cache seeded dialogs=%d folders=%d", count, folder_count)
            schedule_dialog_refresh()
            if cmd == "folders":
                return get_cached_any("folders")
            folder = int(args[0]) if args else 0
            limit = int(args[1]) if len(args) > 1 else 50
            cached = get_cached_any(f"chats:{folder}:2000")
            if cached is None:
                return err("no such folder")
            return {**cached, "chats": cached.get("chats", [])[:limit]}
        if cmd == "folders":
            return await cmd_folders(client)
        if cmd == "chats":
            folder = int(args[0]) if args else 0
            limit = int(args[1]) if len(args) > 1 else 50
            return await cmd_chats(client, folder, limit)
        if cmd == "overview":
            limit = int(args[0]) if args else 3
            return await cmd_overview(client, limit)
        if cmd == "messages":
            peer = int(args[0]) if args else 0
            limit = int(args[1]) if len(args) > 1 else 40
            return await cmd_messages(client, peer, limit)
        if cmd == "vote":
            if len(args) < 3:
                return err("usage: vote <peer> <message_id> <option_hex[,option_hex...]>")
            return await cmd_vote(client, int(args[0]), int(args[1]), args[2])
        if cmd == "react":
            if len(args) < 3:
                return err("usage: react <peer> <message_id> <emoji>")
            return await cmd_react(client, int(args[0]), int(args[1]), " ".join(args[2:]))
        if cmd == "custom-reactions":
            return await cmd_custom_reactions(client)
        if cmd == "feed":
            limit = int(args[0]) if args else 8
            return await cmd_feed(client, limit)
        if cmd == "send":
            if len(args) < 2:
                return err("usage: send <peer> <text>")
            return await cmd_send(client, int(args[0]), " ".join(args[1:]))
        if cmd == "reply":
            if len(args) < 3:
                return err("usage: reply <peer> <message> <text>")
            return await cmd_send(client, int(args[0]), " ".join(args[2:]), int(args[1]))
        if cmd == "sendfile":
            if len(args) < 2:
                return err("usage: sendfile <peer> <path>")
            return await cmd_send_file(client, int(args[0]), " ".join(args[1:]))
        if cmd == "replyfile":
            if len(args) < 3:
                return err("usage: replyfile <peer> <message> <path>")
            return await cmd_send_file(client, int(args[0]), " ".join(args[2:]), int(args[1]))
        if cmd == "download":
            if len(args) < 2:
                return err("usage: download <peer> <message_id>")
            include_album = len(args) < 3 or args[2] != "single"
            return await cmd_download(client, int(args[0]), int(args[1]), include_album)
        if cmd == "read":
            return await cmd_read(client, int(args[0]))
        return err(f"unknown command: {cmd}")
    finally:
        # log_out() disconnects the client and sets client.session to None.
        # Saving it in this finally block then fails (and can mask a successful
        # logout), so only persist a live session.
        if getattr(client, "session", None) is not None:
            try:
                save_session(client)
            except Exception:
                pass
        try:
            await client.disconnect()
        except Exception:
            pass


def main():
    configure_logging()
    args = sys.argv[1:]
    if not args:
        LOGGER.error("command missing")
        print(json.dumps({"ok": False, "error": "no command"}))
        return
    cmd, rest = args[0], args[1:]
    if cmd == "_qr-browser" and len(rest) == 1 and re.fullmatch(r"[a-f0-9]{32}", rest[0]):
        serve_qr_browser(rest[0])
        return
    if cmd == "_qr-worker" and len(rest) == 1 and re.fullmatch(r"[a-f0-9]{32}", rest[0]):
        ensure_dir()
        asyncio.run(qr_worker(rest[0]))
        return
    if cmd == "qr" and rest == ["browser"]:
        with wait_lock():
            reply = cmd_qr("browser")
        if reply["ok"]:
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                browser = read_json(QR_BROWSER, {})
                if browser.get("endpoint"):
                    reply = {"ok": True, "endpoint": browser["endpoint"], "expires": browser["expires"]}
                    break
                if not browser:
                    reply = err("browser_start_failed")
                    break
                time.sleep(0.1)
            else:
                reply = err("browser_start_timeout")
        LOGGER.info("QR browser ready=%s error=%s", reply["ok"], reply.get("error", "-"))
        print(json.dumps(reply))
        return
    if cmd == "qr" and rest == ["show"]:
        import qrcode

        with wait_lock():
            state = cmd_qr("start")
        deadline = time.monotonic() + 30
        while state.get("phase") == "starting" and time.monotonic() < deadline:
            time.sleep(0.25)
            state = cmd_qr("status")
        if state.get("phase") != "waiting" or state["expires"] <= time.time():
            print(f"QR недоступен: {state.get('error', state.get('phase', 'timeout'))}", file=sys.stderr)
            raise SystemExit(1)
        code = qrcode.QRCode()
        code.add_data(state["url"])
        code.print_ascii(invert=True)
        return
    if cmd == "feed" and rest[1:2] == ["text"] and session_string():
        try:
            request_feed_refresh()
            print(json.dumps(feed_from_cache(int(rest[0])), ensure_ascii=False))
        except (ValueError, OSError, RuntimeError) as exc:
            LOGGER.warning("feed cache unavailable error=%s", type(exc).__name__)
            print(json.dumps(err("cache_unavailable")))
        return
    if cmd == "sync":
        if session_string():
            schedule_dialog_refresh()
            schedule_dialog_refresh(feed=True)
            result = {"ok": True}
        else:
            result = err("not signed in")
        print(json.dumps(result, ensure_ascii=False))
        return
    if cmd == "cache" and rest[:1] == ["ttl"]:
        try:
            result = cmd_cache(rest)
        except (OSError, ValueError, TypeError) as exc:
            LOGGER.warning("cache timer save failed error=%s", type(exc).__name__)
            result = err("ttl_write_failed")
        LOGGER.info("cache timer save ok=%s error=%s", result["ok"], result.get("error", "-"))
        print(json.dumps(result, ensure_ascii=False))
        return
    if cmd == "messages" and len(rest) == 3 and rest[2] == "active":
        try:
            result = active_chat_reply(int(rest[0]), int(rest[1]))
        except (ValueError, OSError, RuntimeError) as exc:
            LOGGER.warning("active chat request failed error=%s", type(exc).__name__)
            result = err("cache_unavailable")
        print(json.dumps(result, ensure_ascii=False))
        return
    if cmd == "messages" and rest[:1] == ["0"]:
        ACTIVE_CHAT.unlink(missing_ok=True)
        print(json.dumps({"ok": True, "peer_id": 0, "chat": None, "messages": []}))
        return
    handle = wait_lock(
        timeout=1 if cmd in ("status", "messages", "chats", "folders") else 170,
        background=cmd in ("_refresh-dialogs", "_refresh-feed", "_prefetch-messages", "feed", "custom-reactions"),
    )
    if handle is None:
        if cmd == "status":
            LOGGER.info("status deferred while helper is busy")
            result = {**status_base(config(), read_json(PENDING, {})), **err("sync_busy")}
        elif cmd in ("chats", "folders"):
            try:
                result = cached_dialog_reply(cmd, rest) if session_string() else None
            except (ValueError, OSError, RuntimeError) as exc:
                LOGGER.warning("cached dialogs unavailable error=%s", type(exc).__name__)
                result = None
            if result is None:
                result = err("sync_busy")
        else:
            peer_id = int(rest[0]) if rest and re.fullmatch(r"-?[0-9]+", rest[0]) else 0
            limit = int(rest[1]) if len(rest) > 1 and rest[1].isdigit() else 40
            if peer_id == 0:
                result = {"ok": True, "peer_id": 0, "chat": None, "messages": []}
            else:
                try:
                    result = (get_cached_any(f"messages:{peer_id}:{limit}") or get_latest_message_cache(peer_id)
                              if session_string() else None)
                    if result is None:
                        if session_string():
                            schedule_message_refresh(peer_id, limit)
                        result = err("sync_busy", peer_id=peer_id)
                    else:
                        if get_cached(f"messages:{peer_id}:{limit}", min(15, cache_ttl("text"))) is None:
                            schedule_message_refresh(peer_id, limit)
                        result = prepare_cached_messages(result, peer_id, limit)
                except (ValueError, OSError, RuntimeError) as exc:
                    LOGGER.warning("cached history unavailable error=%s", type(exc).__name__)
                    result = err("cache_unavailable", peer_id=peer_id)
        print(json.dumps(result, ensure_ascii=False))
        return
    started = time.monotonic()
    LOGGER.info("command started: %s", cmd)
    logged_exception = False
    try:
        result = asyncio.run(asyncio.wait_for(run_async(cmd, rest), timeout=22 if cmd == "status" else 180))
    except asyncio.TimeoutError:
        result = err("timeout")
        LOGGER.error("command timed out: %s", cmd)
    except SystemExit:
        raise
    except ApiKeysMissing:
        result = err("api_keys_missing", api_missing=True)
        LOGGER.warning("command needs API keys: %s", cmd)
        logged_exception = True
    except Exception as exc:  # noqa: BLE001 - one JSON answer whatever happens
        if cmd == "login" or (cmd == "proxy" and rest[:1] == ["test"]):
            result = err(type(exc).__name__)
            LOGGER.error("command crashed: %s error=%s", cmd, type(exc).__name__)
        else:
            result = err(f"{type(exc).__name__}: {exc}")
            log_exception("command crashed: %s" % cmd)
        logged_exception = True
    finally:
        try:
            handle.close()
        except Exception:
            pass
        if cmd in ("_refresh-dialogs", "_refresh-feed"):
            try:
                (FEED_LOCK if cmd == "_refresh-feed" else SYNC_LOCK).unlink()
            except OSError:
                pass
        if cmd == "_refresh-messages" and len(rest) >= 2:
            try:
                (DIR / f"message-sync-{int(rest[0])}-{int(rest[1])}.lock").unlink()
            except (OSError, ValueError):
                pass
        if cmd == "_prefetch-messages":
            try:
                PREFETCH_LOCK.unlink()
            except OSError:
                pass
    if cmd == "messages":
        try:
            result.setdefault("peer_id", int(rest[0]) if rest else 0)
        except (AttributeError, TypeError, ValueError):
            pass
    if not logged_exception:
        elapsed = round(time.monotonic() - started, 2)
        if result.get("ok") is False:
            # The error text can come from an exception and carry user data;
            # the log keeps only its type (the part before the first colon).
            reason = str(result.get("error", "see login RPC result" if cmd == "login" else "unknown error"))
            LOGGER.warning("command failed: %s after %.2fs: %s", cmd, elapsed, reason.split(":", 1)[0][:80])
        else:
            LOGGER.info("command finished: %s after %.2fs", cmd, elapsed)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
