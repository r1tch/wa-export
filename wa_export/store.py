"""Local SQLite archive. Everything that arrives from WhatsApp ends up here."""

from __future__ import annotations

import gzip
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from google.protobuf.json_format import MessageToDict

from . import wa
from .parse import parse, unwrap

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    jid TEXT PRIMARY KEY,
    name TEXT,
    end_type INTEGER,          -- Conversation.EndOfHistoryTransferType
    backfill TEXT,             -- outcome of the last backfill
    meta TEXT                  -- rest of the Conversation protobuf, as JSON
);
CREATE TABLE IF NOT EXISTS messages (
    chat TEXT NOT NULL,
    id TEXT NOT NULL,
    from_me INTEGER NOT NULL,
    sender TEXT,
    ts INTEGER NOT NULL,
    type TEXT NOT NULL,
    text TEXT,
    quoted_id TEXT,
    quoted_text TEXT,
    starred INTEGER NOT NULL DEFAULT 0,
    edited INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    media_mime TEXT,
    media_name TEXT,
    media_size INTEGER,
    media_path TEXT,
    media_error TEXT,
    raw BLOB NOT NULL,         -- WebMessageInfo
    PRIMARY KEY (chat, id)
);
CREATE INDEX IF NOT EXISTS messages_ts ON messages (chat, ts);
CREATE TABLE IF NOT EXISTS reactions (
    chat TEXT NOT NULL, msg_id TEXT NOT NULL, sender TEXT NOT NULL, emoji TEXT NOT NULL, ts INTEGER,
    PRIMARY KEY (chat, msg_id, sender)
);
CREATE TABLE IF NOT EXISTS contacts (
    jid TEXT PRIMARY KEY, full_name TEXT, push_name TEXT, business_name TEXT
);
CREATE TABLE IF NOT EXISTS lid_map (lid TEXT PRIMARY KEY, pn TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS calls (key TEXT PRIMARY KEY, ts INTEGER, data TEXT NOT NULL);
"""

STATUS_CHAT = "status@broadcast"
ME = "me"


class Store:
    def __init__(self, path: Path | str, raw_dir: Path | None = None):
        self.lock = threading.RLock()
        self.raw_dir = raw_dir
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self._lids = {r["lid"]: r["pn"] for r in self.db.execute("SELECT * FROM lid_map")}

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def query(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def execute(self, sql: str, *args: Any) -> None:
        with self.lock, self.db:
            self.db.execute(sql, args)

    # --- identities -------------------------------------------------------------
    # WhatsApp is moving from phone-number JIDs to opaque "LID" JIDs, and the same
    # chat can show up under both. The phone number is canonical when known.

    def canonical(self, jid: str) -> str:
        jid = wa.norm_jid(jid)
        return self._lids.get(jid, jid)

    def identities(self, jid: str) -> list[str]:
        """All JIDs for a chat, LID first: that is what phones usually answer to."""
        return [lid for lid, pn in self._lids.items() if pn == jid] + [jid]

    def _map_lid(self, lid: str, pn: str) -> None:
        lid, pn = wa.norm_jid(lid), wa.norm_jid(pn)
        if not lid.endswith("@lid") or not pn.endswith("@" + wa.PN) or self._lids.get(lid) == pn:
            return
        self._lids[lid] = pn
        self.db.execute("INSERT OR REPLACE INTO lid_map VALUES (?, ?)", (lid, pn))
        # Senders are not rewritten here (no index, too slow); readers use canonical().
        for table, col in (("messages", "chat"), ("reactions", "chat"), ("chats", "jid")):
            self.db.execute(f"UPDATE OR IGNORE {table} SET {col}=? WHERE {col}=?", (pn, lid))
            self.db.execute(f"DELETE FROM {table} WHERE {col}=?", (lid,))

    # --- ingest -----------------------------------------------------------------

    def save_raw(self, sync: wa.HistorySync) -> None:
        """Keep the blob itself: WhatsApp deletes it from its servers once delivered,
        so if our parsing has a bug this is the only way to recover (see `reindex`)."""
        if self.raw_dir is None:
            return
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        kind = wa.HistorySync.HistorySyncType.Name(sync.syncType).lower()
        target = self.raw_dir / f"{time.time_ns()}-{kind}-{sync.chunkOrder}.pb.gz"
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(gzip.compress(sync.SerializeToString(), 5))
        tmp.rename(target)

    def ingest_history(self, sync: wa.HistorySync) -> dict[str, int | None]:
        """Store a history blob. Returns {chat: end_type} for the chats in it."""
        seen: dict[str, int | None] = {}
        with self.lock, self.db:
            for m in sync.phoneNumberToLidMappings:
                self._map_lid(m.lidJID, m.pnJID)
            for conv in sync.conversations:
                self._map_lid(conv.lidJID or conv.ID, conv.pnJID or conv.ID)
            for p in sync.pushnames:
                self._contact(p.ID, push_name=p.pushname)
            for c in sync.inlineContacts:
                self._map_lid(c.lidJID, c.pnJID)
                self._contact(c.pnJID or c.lidJID, full_name=c.fullName)
            for conv in sync.conversations:
                chat = self.canonical(conv.ID)
                for item in conv.messages:
                    self._web_message(chat, item.message)
                end = conv.endOfHistoryTransferType if conv.HasField("endOfHistoryTransferType") else None
                del conv.messages[:]
                self.db.execute(
                    """INSERT INTO chats (jid, name, end_type, meta) VALUES (?, ?, ?, ?)
                    ON CONFLICT (jid) DO UPDATE SET
                        name=coalesce(excluded.name, name),
                        end_type=coalesce(excluded.end_type, end_type),
                        meta=CASE WHEN ? THEN meta ELSE excluded.meta END""",
                    (
                        chat, conv.name or conv.displayName or None, end, json.dumps(MessageToDict(conv)),
                        # On-demand replies carry a nearly empty Conversation; keep the full one.
                        sync.syncType == wa.HistorySync.ON_DEMAND,
                    ),
                )
                seen[chat] = end
            for msg in sync.statusV3Messages:
                self._web_message(STATUS_CHAT, msg)
            for call in sync.callLogRecords:
                data = json.dumps(MessageToDict(call), sort_keys=True)
                key = getattr(call, "callID", "") or data
                self.db.execute("INSERT OR REPLACE INTO calls VALUES (?, ?, ?)", (key, call.startTime, data))
        return seen

    def ingest_live(self, ev: wa.neo.Message) -> None:
        """Store a message that arrived while connected (or was queued while offline)."""
        src = ev.Info.MessageSource
        chat, sender = wa.jid_str(src.Chat), wa.jid_str(src.Sender)
        msg = wa.WebMessageInfo(
            message=ev.Message,
            messageTimestamp=ev.Info.Timestamp // 1000,  # live events use ms, history uses s
            pushName=ev.Info.Pushname,
            participant=sender,
        )
        msg.key.remoteJID, msg.key.ID, msg.key.fromMe = chat, ev.Info.ID, src.IsFromMe
        if src.IsGroup:
            msg.key.participant = sender
        with self.lock, self.db:
            for a, b in ((sender, wa.jid_str(src.SenderAlt)), (chat, wa.jid_str(src.RecipientAlt))):
                if a and b:
                    self._map_lid(a, b)
                    self._map_lid(b, a)
            if not src.IsFromMe and ev.Info.Pushname:
                self._contact(sender, push_name=ev.Info.Pushname)
            self._web_message(self.canonical(chat), msg)

    def _react(self, chat: str, msg_id: str, sender: str, emoji: str, ts: int) -> None:
        if emoji:
            self.db.execute("INSERT OR REPLACE INTO reactions VALUES (?, ?, ?, ?, ?)", (chat, msg_id, sender, emoji, ts))
        else:  # an empty reaction means it was removed
            self.db.execute("DELETE FROM reactions WHERE chat=? AND msg_id=? AND sender=?", (chat, msg_id, sender))

    def _web_message(self, chat: str, m: wa.WebMessageInfo) -> None:
        if not m.key.ID:
            return
        from_me = m.key.fromMe
        sender = ME if from_me else self.canonical(m.participant or m.key.participant or chat)
        parsed = parse(m.message)

        if parsed.type == "reaction":
            r = unwrap(m.message).reactionMessage
            self._react(chat, r.key.ID, sender, r.text, r.senderTimestampMS // 1000)
            return
        if parsed.type == "protocol":
            p = unwrap(m.message).protocolMessage
            if p.type == wa.ProtocolMessage.REVOKE:
                self.db.execute("UPDATE messages SET deleted=1 WHERE chat=? AND id=?", (chat, p.key.ID))
            elif p.type == wa.ProtocolMessage.MESSAGE_EDIT:
                self.db.execute(
                    "UPDATE messages SET edited=1, text=? WHERE chat=? AND id=?",
                    (parse(p.editedMessage).text, chat, p.key.ID),
                )
            return  # the rest is device-to-device plumbing

        stub = m.messageStubType
        deleted = stub in (wa.WebMessageInfo.REVOKE, wa.WebMessageInfo.ADMIN_REVOKE)
        if deleted:
            parsed.type = "deleted"
        elif parsed.type == "empty":
            if stub:
                try:
                    name = wa.WebMessageInfo.StubType.Name(stub)
                except ValueError:
                    name = f"STUB_{stub}"
                parsed.type = "system"
                parsed.text = " ".join([name, *m.messageStubParameters])
            elif not m.HasField("message"):
                parsed.type = "unavailable"

        media = parsed.media
        values = dict(
            chat=chat, id=m.key.ID, from_me=int(from_me), sender=sender, ts=m.messageTimestamp,
            type=parsed.type, text=parsed.text, quoted_id=parsed.quoted_id, quoted_text=parsed.quoted_text,
            starred=int(m.starred), deleted=int(deleted),
            media_mime=(media.mimetype or "application/octet-stream") if media is not None else None,
            media_name=getattr(media, "fileName", "") or None,
            media_size=media.fileLength if media is not None else None,
            raw=m.SerializeToString(),
        )
        # A message can arrive more than once. Never let a tombstone, or a copy from
        # before an edit, replace better content we already have.
        self.db.execute(
            f"""INSERT INTO messages ({", ".join(values)}) VALUES ({", ".join(":" + k for k in values)})
            ON CONFLICT (chat, id) DO UPDATE SET
                deleted=max(deleted, excluded.deleted), starred=excluded.starred,
                type=iif(:keep, type, excluded.type),
                text=iif(:keep OR edited, text, excluded.text),
                quoted_id=iif(:keep, quoted_id, excluded.quoted_id),
                quoted_text=iif(:keep, quoted_text, excluded.quoted_text),
                media_mime=iif(:keep, media_mime, excluded.media_mime),
                media_name=iif(:keep, media_name, excluded.media_name),
                media_size=iif(:keep, media_size, excluded.media_size),
                raw=iif(:keep, raw, excluded.raw)""",
            values | {"keep": int(parsed.type in ("deleted", "unavailable", "empty"))},
        )
        for r in m.reactions:
            who = ME if r.key.fromMe else self.canonical(r.key.participant or r.key.remoteJID or chat)
            self._react(chat, m.key.ID, who, r.text, r.senderTimestampMS // 1000)
        if m.pushName and not from_me:
            self._contact(sender, push_name=m.pushName)

    def _contact(self, jid: str, full_name: str = "", push_name: str = "", business_name: str = "") -> None:
        if not jid or not (full_name or push_name or business_name):
            return
        self.db.execute(
            """INSERT INTO contacts VALUES (?, ?, ?, ?) ON CONFLICT (jid) DO UPDATE SET
                full_name=coalesce(excluded.full_name, full_name),
                push_name=coalesce(excluded.push_name, push_name),
                business_name=coalesce(excluded.business_name, business_name)""",
            (self.canonical(jid), full_name or None, push_name or None, business_name or None),
        )

    def add_contacts(self, contacts: Any) -> None:
        with self.lock, self.db:
            for c in contacts:
                self._contact(
                    wa.jid_str(c.JID), c.Info.FullName or c.Info.FirstName, c.Info.PushName, c.Info.BusinessName
                )

    def add_group_names(self, groups: Any) -> None:
        with self.lock, self.db:
            for g in groups:
                self.db.execute(
                    "INSERT INTO chats (jid, name) VALUES (?, ?) ON CONFLICT (jid) DO UPDATE SET name=excluded.name",
                    (wa.jid_str(g.JID), g.GroupName.Name),
                )

    # --- reads ------------------------------------------------------------------

    def oldest(self, chat: str, limit: int = 1) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM messages WHERE chat=? ORDER BY ts, rowid LIMIT ?", chat, limit)

    def names(self) -> dict[str, str]:
        out = {r["jid"]: r["name"] for r in self.query("SELECT jid, name FROM chats WHERE name IS NOT NULL")}
        for r in self.query("SELECT * FROM contacts"):
            name = r["full_name"] or out.get(r["jid"]) or r["business_name"] or r["push_name"]
            if name:
                out[r["jid"]] = name
                out.setdefault(self.canonical(r["jid"]), name)
        out[ME] = "Me"
        out[STATUS_CHAT] = "Status updates"
        return out

    def totals(self) -> dict[str, int]:
        row = self.query(
            """SELECT count(*) AS messages, count(DISTINCT chat) AS chats, min(nullif(ts, 0)) AS oldest,
            count(media_mime) AS media, count(media_path) AS downloaded FROM messages"""
        )[0]
        return dict(row)


def display_name(names: dict[str, str], jid: str | None) -> str:
    if not jid:
        return "Unknown"
    if jid in names:
        return names[jid]
    user, _, server = jid.partition("@")
    return f"+{user}" if server == wa.PN else jid
