"""Write the archive out as JSON, plain text and browsable HTML. Works offline."""

from __future__ import annotations

import hashlib
import html
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from google.protobuf.json_format import MessageToDict

from . import wa
from .media import safe_name
from .parse import unwrap
from .store import ME, Store, display_name

FORMATS = ("json", "txt", "html")

CSS = """
:root{color-scheme:light dark;--bg:#efeae2;--in:#fff;--out:#d9fdd3;--fg:#111b21;--dim:#667781;--accent:#027eb5}
@media(prefers-color-scheme:dark){:root{--bg:#0b141a;--in:#202c33;--out:#005c4b;--fg:#e9edef;--dim:#8696a0;--accent:#53bdeb}}
body{font:15px/1.4 system-ui,sans-serif;background:var(--bg);color:var(--fg);max-width:820px;margin:0 auto;padding:1rem}
a{color:var(--accent)}h1{font-size:1.3rem}.dim,time{color:var(--dim);font-size:.8rem}
.day{text-align:center;margin:1.2rem 0 .6rem;color:var(--dim);font-size:.85rem}
.m{background:var(--in);border-radius:8px;padding:.4rem .6rem;margin:.25rem 0;width:fit-content;max-width:80%;
overflow-wrap:anywhere;content-visibility:auto;contain-intrinsic-size:auto 3rem}
.m.me{background:var(--out);margin-left:auto}.m.system{margin:.4rem auto;font-size:.8rem;color:var(--dim)}
.who{font-weight:600;font-size:.85rem}.t{white-space:pre-wrap}
blockquote{margin:.2rem 0;padding:.2rem .5rem;border-left:3px solid var(--accent);color:var(--dim);white-space:pre-wrap}
img,video{max-width:100%;max-height:420px;border-radius:6px;display:block}
li{margin:.35rem 0}
"""
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' file:; media-src 'self' file:; style-src 'unsafe-inline'">
<title>{title}</title><style>{css}</style></head><body>
"""


def _when(ts: int) -> datetime:
    return datetime.fromtimestamp(ts).astimezone()


def _poll(web: wa.WebMessageInfo) -> dict[str, int] | None:
    """Vote counts. Votes refer to options by the SHA-256 of their text."""
    msg = unwrap(web.message)
    for fd, body in msg.ListFields():
        if fd.name.startswith("pollCreationMessage") and hasattr(body, "options"):
            options = {hashlib.sha256(o.optionName.encode()).digest(): o.optionName for o in body.options}
            votes = Counter(h for u in web.pollUpdates for h in u.vote.selectedOptions)
            return {name: votes[digest] for digest, name in options.items()}
    return None


class Exporter:
    def __init__(self, store: Store, out: Path, media_dir: Path, include_raw: bool = False):
        self.store, self.out, self.media_dir, self.include_raw = store, out, media_dir, include_raw
        self.names = store.names()

    def who(self, jid: str | None) -> str:
        return display_name(self.names, jid if jid in (None, ME) else self.store.canonical(jid))

    def messages(self, chat: str) -> list[dict[str, Any]]:
        reactions = defaultdict(list)
        for r in self.store.query("SELECT * FROM reactions WHERE chat=? ORDER BY ts", chat):
            reactions[r["msg_id"]].append({"emoji": r["emoji"], "from": self.who(r["sender"])})
        out = []
        for r in self.store.query("SELECT * FROM messages WHERE chat=? ORDER BY ts, rowid", chat):
            m: dict[str, Any] = {
                "id": r["id"],
                "time": _when(r["ts"]).isoformat(),
                "from_me": bool(r["from_me"]),
                "sender": self.who(r["sender"]),
                "sender_jid": None if r["from_me"] else self.store.canonical(r["sender"]),
                "type": r["type"],
                "text": r["text"] or "",
            }
            if r["quoted_id"]:
                m["reply_to"] = {"id": r["quoted_id"], "text": r["quoted_text"]}
            for flag in ("starred", "edited", "deleted"):
                if r[flag]:
                    m[flag] = True
            if r["media_mime"]:
                m["media"] = {
                    "mime": r["media_mime"], "name": r["media_name"], "size": r["media_size"],
                    "path": f"media/{r['media_path']}" if r["media_path"] else None, "error": r["media_error"],
                }
            if reactions[r["id"]]:
                m["reactions"] = reactions[r["id"]]
            if self.include_raw or r["type"].startswith("pollCreation"):
                web = wa.WebMessageInfo.FromString(r["raw"])
                if (votes := _poll(web)) is not None:
                    m["poll_votes"] = votes
                if self.include_raw:
                    m["raw"] = MessageToDict(web)
            out.append(m)
        return out

    def run(self, formats: tuple[str, ...] = FORMATS) -> int:
        meta = {r["jid"]: r for r in self.store.query("SELECT * FROM chats")}
        index = []
        for fmt in formats:
            (self.out / fmt).mkdir(parents=True, exist_ok=True)
        rows = self.store.query("SELECT chat, count(*) AS n, min(ts) AS a, max(ts) AS b FROM messages GROUP BY chat ORDER BY b DESC")
        for r in rows:
            jid, title = r["chat"], self.who(r["chat"])
            stem = f"{safe_name(title, 60)}_{safe_name(jid.split('@')[0])}"
            info = {
                "jid": jid, "name": title, "messages": r["n"], "file": stem,
                "first": _when(r["a"]).isoformat(), "last": _when(r["b"]).isoformat(),
                "history": meta[jid]["backfill"] if jid in meta else None,
            }
            index.append(info)
            messages = self.messages(jid)
            if "json" in formats:
                details = json.loads(meta[jid]["meta"] or "{}") if jid in meta else {}
                self._json(f"{stem}.json", info | {"details": details, "messages": messages})
            if "txt" in formats:
                (self.out / "txt" / f"{stem}.txt").write_text("".join(self._txt(m) for m in messages), "utf-8")
            if "html" in formats:
                self._html_chat(stem, title, messages)
        if "json" in formats:
            self._json("_chats.json", index)
            self._json("_contacts.json", [dict(c) for c in self.store.query("SELECT * FROM contacts ORDER BY jid")])
            self._json("_calls.json", [json.loads(c["data"]) for c in self.store.query("SELECT data FROM calls ORDER BY ts")])
        if "html" in formats:
            items = "".join(
                f'<li><a href="{quote(i["file"])}.html">{html.escape(i["name"])}</a> '
                f'<span class="dim">{i["messages"]:,} messages, {i["first"][:10]} to {i["last"][:10]}</span></li>'
                for i in index
            )
            (self.out / "html" / "index.html").write_text(
                PAGE.format(title="WhatsApp export", css=CSS) + f"<h1>WhatsApp export</h1><ul>{items}</ul></body></html>", "utf-8"
            )
        return len(index)

    def _json(self, name: str, data: Any) -> None:
        (self.out / "json" / name).write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")

    @staticmethod
    def _label(m: dict[str, Any]) -> str:
        """Stand-in for messages without any text."""
        if m["type"] == "deleted":
            return "[deleted message]"
        if m["type"] == "unavailable":
            return "[message not available on this device]"
        return "" if m["text"] else f"[{m['type']}]"

    def _txt(self, m: dict[str, Any]) -> str:
        parts = []
        if "reply_to" in m:
            parts.append(f"> {(m['reply_to']['text'] or '').splitlines()[0] if m['reply_to']['text'] else ''}")
        if media := m.get("media"):
            parts.append(f"<{m['type']}: {media['path'] or media['error'] or 'not downloaded'}>")
        else:
            parts.append(self._label(m))
        parts.append(m["text"])
        if "reactions" in m:
            parts.append("(" + ", ".join(f"{r['emoji']} {r['from']}" for r in m["reactions"]) + ")")
        flags = "".join(f" [{f}]" for f in ("edited", "deleted") if m.get(f) and m["type"] != "deleted")
        stamp = datetime.fromisoformat(m["time"]).strftime("%Y-%m-%d %H:%M:%S")
        return f"[{stamp}] {m['sender']}{flags}: " + "\n".join(p for p in parts if p) + "\n"

    def _html_chat(self, stem: str, title: str, messages: list[dict[str, Any]]) -> None:
        out = [PAGE.format(title=html.escape(title), css=CSS), f'<a href="index.html">All chats</a><h1>{html.escape(title)}</h1>']
        day = ""
        for m in messages:
            if m["time"][:10] != day:
                day = m["time"][:10]
                out.append(f'<div class="day">{day}</div>')
            out.append(self._html_message(m))
        out.append("</body></html>")
        (self.out / "html" / f"{stem}.html").write_text("\n".join(out), "utf-8")

    def _html_message(self, m: dict[str, Any]) -> str:
        esc = html.escape
        css = "system" if m["type"] == "system" else "me" if m["from_me"] else ""
        out = [f'<div class="m {css}">']
        if m["type"] != "system":
            out.append(f'<div class="who">{esc(m["sender"])}</div>')
        if "reply_to" in m:
            out.append(f"<blockquote>{esc((m['reply_to']['text'] or '')[:300])}</blockquote>")
        if media := m.get("media"):
            if media["path"]:
                # export/html/x.html -> <data>/media/...
                src = quote("../../" + media["path"])
                kind = media["mime"].split("/")[0]
                if m["type"] == "document" or kind not in ("image", "video", "audio"):
                    out.append(f'<a href="{src}">📄 {esc(media["name"] or media["path"].rsplit("/", 1)[-1])}</a>')
                elif kind == "image":
                    out.append(f'<a href="{src}"><img loading="lazy" src="{src}" alt=""></a>')
                else:
                    out.append(f'<{kind} controls preload="none" src="{src}"></{kind}>')
            else:
                out.append(f'<div class="dim">[{esc(m["type"])}: {esc(media["error"] or "not downloaded")}]</div>')
        elif label := self._label(m):
            out.append(f'<div class="dim">{esc(label)}</div>')
        if m["text"]:
            text = re.sub(r"https?://[^\s<>\"]+", lambda u: f'<a href="{u[0]}" rel="noreferrer">{u[0]}</a>', esc(m["text"]))
            out.append(f'<div class="t">{text}</div>')
        for option, n in m.get("poll_votes", {}).items():
            out.append(f'<div class="dim">{n} × {esc(option)}</div>')
        if "reactions" in m:
            out.append('<div class="dim">' + ", ".join(f"{esc(r['emoji'])} {esc(r['from'])}" for r in m["reactions"]) + "</div>")
        flags = "".join(f" · {f}" for f in ("starred", "edited", "deleted") if m.get(f))
        out.append(f"<time>{m['time'][11:16]}{flags}</time></div>")
        return "".join(out)
