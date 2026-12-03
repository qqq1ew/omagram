# OmaGram Widget

A small Telegram client for [Omalauncher](https://github.com/SimonSchubert/omalauncher):
a home-screen tile with your channel feed, and a full-screen view with folders,
chats, reading, replies, reactions, polls, files and proxy support.

> **Unofficial client.** OmaGram is not made, endorsed or supported by Telegram.
> It uses the public Telegram API through [Telethon](https://github.com/LonamiWebs/Telethon)
> and **your own API keys**. You are responsible for your keys and your account,
> and for following [Telegram's API terms](https://core.telegram.org/api/terms).
> Do not use it for spam, mass messaging or anything else those terms forbid.

<p align="center"><img src="screenshots/tile.png" width="260"> <img src="screenshots/chat.png" width="260"></p>

## Features

- Channel feed tile with picture previews, and a full chat view
- Folders, search, archive, unread counters, read marks
- Send text and files, replies, reactions (including custom emoji), polls
- Sign in by phone code, 2FA password, or QR code
- MTProxy and SOCKS5 proxy, with a connection test
- Encrypted session, chat cache and proxy secret (see [SECURITY.md](SECURITY.md))
- Russian and English interface

## Requirements

- Omalauncher with Linux installed (Arch Linux ARM under proot)
- `python`, `iputils`, `iproute2` (`pacman -S python iputils iproute2`)
- Your own Telegram API keys: https://my.telegram.org/apps

## Install

```sh
git clone https://github.com/qqq1ew/omagram
cd omagram
sh install.sh
```

`install.sh` creates a private virtualenv in `~/.local/share/tgmini`, installs the
pinned dependencies from `requirements.txt`, puts the helper at
`~/.local/bin/tg-mini` and the widget at
`~/.config/omalauncher/widgets/tg-mini.owl`. Run it again to update; it never
touches your session, keys, config or cache.

## First run

1. Add the OmaGram Widget tile to the home screen.
2. Open it. It asks for your API keys: create an app at https://my.telegram.org/apps
   and enter `api_id` and `api_hash`.
3. Sign in with your phone number and the code, or with a QR code.

There are no built-in keys: without yours, sign-in is blocked.

## Where things are

| What | Where |
|---|---|
| Session, cache, config, log | `~/.config/tgmini/` |
| Encryption keys | `~/.local/state/tgmini/` (mode 0600) |
| Program and virtualenv | `~/.local/share/tgmini/` |
| Downloaded files | `/sdcard/Download` (other Android apps can read it) |

## Good to know

- Every command is a short-lived process; there is no background service, so
  nothing runs while the launcher is closed.
- Behind a blocked network, set a proxy in Settings, or use a VPN.
- The log is off by default and never holds message text or secrets.
- Logging out ends the session on Telegram's side too.

## Uninstall

```sh
rm -rf ~/.local/share/tgmini ~/.config/tgmini ~/.local/state/tgmini \
       ~/.local/bin/tg-mini ~/.config/omalauncher/widgets/tg-mini.owl
```

Then close the session in Telegram: Settings → Devices.

## Licence

MIT, see [LICENSE](LICENSE). Dependencies: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
