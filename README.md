# wa-export

Exports your own WhatsApp history. It links to your account as a companion device (like
WhatsApp Desktop) with a QR code in the terminal, and never sends messages to anyone.

```sh
uv sync
uv run wa-export run      # scan the QR code; does everything below
```

Keep WhatsApp open on the phone, especially during the first sync and the backfill.
The QR code needs a terminal of about 70 x 37 characters.

| Command    | What it does |
|------------|--------------|
| `sync`     | Links (first time) and stores the history the phone sends |
| `backfill` | Asks the phone for older messages, chat by chat (`--chat`, `--since`, `--redo`) |
| `media`    | Downloads attachments, asking the phone to re-upload expired ones (`--max-mb`) |
| `export`   | Writes JSON, text and HTML (`--format`, `--raw`); offline |
| `status`   | Shows what is in the archive; offline |
| `reindex`  | Rebuilds messages from the saved history blobs; offline |
| `logout`   | Unlinks the device |

Everything can be interrupted and repeated; finished work is skipped. Output is in `wa-data/`
(change with `--data`):

- `export/html/index.html`, `export/json/`, `export/txt/`
- `media/`: attachments, linked from the HTML
- `archive.db`: SQLite with all messages, including the original protobufs
- `raw/`: history exactly as received
- `session.db`: **login keys. Anyone with this file can read and send as you.** Run `logout` when done.

## How it works, and the limits

There is no official API for this: Meta's Cloud API is for business accounts. This uses the
WhatsApp Web protocol through [neonize](https://github.com/krypton-byte/neonize), Python bindings
for [whatsmeow](https://github.com/tulir/whatsmeow).

1. **Initial sync.** After linking, the phone sends its recent history once. Desktop clients get
   about a year. How much is decided while linking; to get it again, `logout` and link again.
2. **Backfill.** Older messages are requested from the phone, 50 at a time per chat. This is
   best effort: the phone decides what to answer, and large archives take a long time.
3. **Media.** WhatsApp's servers drop files after a while. The phone can re-upload them, if it
   still has them.

Not included: view-once media, messages already deleted from the phone, and chats for which the
phone sent no message at all (`status` counts those). `status` also shows the backfill outcome per
chat: `complete`, `timeout` (try again), `no_access` (the phone has more but will not share it).

Unofficial clients are against WhatsApp's terms, and accounts have been banned for using them,
mostly for sending bulk messages. This tool only reads, but the risk is not zero.

## Development

`uv run pytest`
