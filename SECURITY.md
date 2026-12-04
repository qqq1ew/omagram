# Security

## What is protected, and what is not

- The session (`session.txt`), the chat cache (`cache.json`) and the proxy
  secret (`config.json`) are encrypted with Fernet. **The key lies next to the
  data** (`~/.local/state/omagram/`, mode 0600). This stops casual viewing and
  accidental copies; it does not protect against someone who has access to your
  Linux account or this device.
- Whoever has `session.txt` and its key can act as you in Telegram. Never share
  them, and do not attach them to bug reports.
- Message previews (pictures) are cached unencrypted in
  `~/.config/omagram/media`. Clear them in Settings → Cache.
- Files you download are saved to `/sdcard/Download`, where other Android apps
  can read them.
- The log is off by default. When on, it holds no message text, names,
  numbers, keys or secrets, only error types and `file:line`.

## Your own API keys

OmaGram has no built-in API keys. Create yours at https://my.telegram.org/apps
and enter them in the widget. Keep `api_hash` private.

## Reporting a vulnerability

Open a private security advisory on the repository, or write to the maintainer.
Please do not include a session file, `api_hash` or message contents.
