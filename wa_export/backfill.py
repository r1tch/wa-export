"""Page further back than the initial sync by asking the phone, chat by chat."""

from __future__ import annotations

import queue
import time

from .session import Session, WaError, log
from .store import STATUS_CHAT, Store, display_name

# Conversation.EndOfHistoryTransferType
NO_MORE_ON_PHONE = 1
NO_ACCESS = 3

# Outcomes that a later run does not need to repeat
FINAL = ("complete", "no_access")


def _request(session: Session, store: Store, chat: str, anchor, identity: str, count: int, wait: float):
    """One request. Returns the end type (or None) if answered, raises TimeoutError if not."""
    from . import wa

    while not session.on_demand.empty():  # late answers to earlier requests
        session.on_demand.get_nowait()
    session.client.request_history_sync(
        wa.make_jid(identity), anchor["id"], bool(anchor["from_me"]), anchor["ts"], count
    )
    deadline = time.monotonic() + wait
    while (left := deadline - time.monotonic()) > 0:
        session.check()
        try:
            seen = session.on_demand.get(timeout=min(left, 1))
        except queue.Empty:
            continue
        if not seen:
            return None  # an answer without any conversation: nothing there
        seen = {store.canonical(jid): end for jid, end in seen.items()}
        if chat in seen:
            return seen[chat]
    raise TimeoutError


def backfill_chat(
    session: Session, store: Store, chat: str, *, count: int = 50, wait: float = 45, pause: float = 1.0, since: int = 0
) -> str:
    """Fetch older messages until the phone has no more. Returns the outcome."""
    identities = store.identities(chat)
    while True:
        anchors = store.oldest(chat, 2)
        if not anchors:
            return "no_anchor"
        before = anchors[0]["ts"]
        if since and before <= since:
            return "since_reached"
        total = store.query("SELECT count(*) AS n FROM messages WHERE chat=?", chat)[0]["n"]

        # Phones answer some chats only by LID and others only by phone number, and
        # ignore some anchors, so try the combinations before giving up.
        answered = False
        end = None
        for anchor in anchors:
            for identity in list(identities):
                try:
                    end = _request(session, store, chat, anchor, identity, count, wait)
                except TimeoutError:
                    continue
                identities.remove(identity)
                identities.insert(0, identity)  # start with what worked
                answered = True
                break
            if answered:
                break
        if not answered:
            return "timeout"

        if end == NO_ACCESS:
            return "no_access"
        now = store.query("SELECT count(*) AS n FROM messages WHERE chat=?", chat)[0]["n"]
        if end == NO_MORE_ON_PHONE or (now == total and store.oldest(chat)[0]["ts"] >= before):
            return "complete"
        time.sleep(pause)


def select_chats(store: Store, pattern: str | None, redo: bool):
    names = store.names()
    rows = store.query(
        """SELECT m.chat AS jid, count(*) AS n, max(m.ts) AS last, c.end_type, c.backfill
        FROM messages m LEFT JOIN chats c ON c.jid = m.chat GROUP BY m.chat ORDER BY last DESC"""
    )
    for r in rows:
        name = display_name(names, r["jid"])
        if r["jid"] == STATUS_CHAT or r["jid"].endswith(("@newsletter", "@broadcast")):
            continue
        if pattern and pattern.lower() not in name.lower() and pattern not in r["jid"]:
            continue
        if not redo and (r["backfill"] in FINAL or r["end_type"] == NO_MORE_ON_PHONE):
            continue
        yield r, name


def backfill(
    session: Session, store: Store, *, pattern: str | None = None, count: int = 50, wait: float = 45,
    since: int = 0, redo: bool = False,
) -> None:
    todo = list(select_chats(store, pattern, redo))
    log(f"Asking the phone for older messages in {len(todo)} chats (keep WhatsApp open on it)...")
    silent = 0
    for i, (row, name) in enumerate(todo, 1):
        outcome = backfill_chat(session, store, row["jid"], count=count, wait=wait, since=since)
        store.execute(
            "INSERT INTO chats (jid, backfill) VALUES (?, ?) ON CONFLICT (jid) DO UPDATE SET backfill=excluded.backfill",
            row["jid"], outcome,
        )
        total = store.query("SELECT count(*) AS n, min(ts) AS t FROM messages WHERE chat=?", row["jid"])[0]
        oldest = time.strftime("%Y-%m-%d", time.localtime(total["t"]))
        log(f"  [{i}/{len(todo)}] {name}: +{total['n'] - row['n']} messages, back to {oldest} ({outcome})")
        silent = silent + 1 if outcome == "timeout" else 0
        if silent >= 3:
            raise WaError(
                "The phone did not answer for 3 chats in a row. Unlock it, open WhatsApp, and run "
                "`wa-export backfill` again; it continues where it stopped."
            )
