"""Connection to WhatsApp as a linked device: QR pairing and incoming events."""

from __future__ import annotations

import ctypes
import logging
import queue
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import segno

from . import wa
from .store import Store


class WaError(Exception):
    """Something the user needs to know about; printed without a traceback."""


def log(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def render_qr(data: bytes | str) -> str:
    """QR code as text: two modules per character using half blocks.

    Colors are set explicitly (black on white), so it scans on dark and light terminals.
    """
    rows = [list(r) for r in segno.make_qr(data, error="l").matrix_iter(border=4)]
    if len(rows) % 2:
        rows.append([0] * len(rows[0]))
    blocks = {(0, 0): " ", (1, 0): "▀", (0, 1): "▄", (1, 1): "█"}
    return "\n".join(
        "\x1b[38;5;16;48;5;231m" + "".join(blocks[bool(a), bool(b)] for a, b in zip(top, bottom)) + "\x1b[0m"
        for top, bottom in zip(rows[::2], rows[1::2])
    )


class Session:
    def __init__(self, db_path: Path, store: Store, verbose: bool = False):
        self.store = store
        self.failure: str | None = None
        self.connected = threading.Event()
        self.paired_now = False
        self.last_event = time.monotonic()
        self.full_progress = 0
        self.history_chunks = 0
        # (chats in the reply -> end type), consumed by backfill
        self.on_demand: queue.Queue[dict[str, int | None]] = queue.Queue()
        self.media_retry: dict[str, queue.Queue[Any]] = {}
        self._qr_lines = 0

        logging.getLogger("neonize.utils.log").setLevel(logging.DEBUG if verbose else logging.ERROR)
        logging.getLogger("whatsmeow").setLevel(logging.DEBUG if verbose else logging.ERROR)

        # Ask for as much as possible. This is only read by the phone while pairing:
        # changing it later needs a new link (`logout`, then `sync`).
        props = wa.DeviceProps(
            os="wa-export",  # the name shown under Linked devices
            platformType=wa.DeviceProps.DESKTOP,  # desktop apps get more history than browsers
            requireFullSync=True,
            historySyncConfig=wa.DeviceProps.HistorySyncConfig(
                fullSyncDaysLimit=3650, fullSyncSizeMbLimit=102400, storageQuotaMb=102400
            ),
        )
        self.client = wa.NewClient(str(db_path), props=props, uuid="wa-export")
        self._register()
        self._thread = threading.Thread(target=self._run, name="wa-connect", daemon=True)

    # --- lifecycle --------------------------------------------------------------

    def __enter__(self) -> Session:
        self._thread.start()
        try:
            self._wait_connected()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.client.stop()
        self._thread.join(timeout=15)

    def _run(self) -> None:
        try:
            self.client.connect()
        except Exception as e:
            self._fail(f"Connection failed: {e}")

    def _wait_connected(self) -> None:
        # Pairing ends by itself: the QR codes run out and we get a "timeout" status.
        deadline = time.monotonic() + 300
        while not self.connected.wait(0.2):
            self.check()
            if time.monotonic() > deadline:
                raise WaError("Could not connect to WhatsApp within 5 minutes.")
        self.check()

    def _fail(self, reason: str) -> None:
        self.failure = self.failure or reason

    def check(self) -> None:
        if self.failure:
            raise WaError(self.failure)

    # --- events (called from Go threads) ----------------------------------------

    def _register(self) -> None:
        ev = self.client.event

        def on(event_type: type, handler: Callable[[Any], None]) -> None:
            def guarded(_client: Any, event: Any) -> None:
                try:
                    handler(event)
                except Exception as e:  # ctypes would swallow this
                    logging.getLogger(__name__).exception("event handler failed")
                    self._fail(f"Could not process a {event_type.__name__} event: {e!r}")

            ev(event_type)(guarded)

        ev.qr(self._on_qr)
        # neonize has no public hook for the pairing outcome: it just prints a pointer.
        self.client._NewClient__onLoginStatus = self._on_login_status

        on(wa.events.ConnectedEv, self._on_connected)
        on(wa.events.HistorySyncEv, self._on_history)
        on(wa.events.MessageEv, self._on_message)
        on(wa.events.MediaRetryEv, self._on_media_retry)
        on(wa.events.LoggedOutEv, lambda e: self._fail(
            "This device was unlinked from the phone. Run `wa-export sync` to link again."))
        on(wa.events.ClientOutdatedEv, lambda e: self._fail(
            "WhatsApp rejected this client version as outdated. Upgrade neonize."))
        on(wa.events.TemporaryBanEv, lambda e: self._fail(f"WhatsApp temporarily banned this account: {e}"))
        on(wa.events.StreamReplacedEv, lambda e: self._fail("Another wa-export process took over the connection."))
        on(wa.events.ConnectFailureEv, lambda e: self._fail(f"WhatsApp refused the connection: {e.Message or e.Reason}"))

    def _on_qr(self, _client: Any, data: bytes) -> None:
        self.paired_now = True
        text = render_qr(data)
        if self._qr_lines and sys.stderr.isatty():
            sys.stderr.write(f"\x1b[{self._qr_lines}A\x1b[J")  # replace the expired code
        log(text + "\nOn your phone: WhatsApp > Settings > Linked devices > Link a device, then scan.")
        self._qr_lines = text.count("\n") + 2

    def _on_login_status(self, _uuid: int, status: int) -> None:
        name = ctypes.string_at(status).decode(errors="replace")
        if name == "success":
            log("Linked. Keep WhatsApp open on the phone while it sends the history.")
        elif name == "timeout":
            self._fail("The QR code was not scanned in time. Run the command again.")
        elif name.startswith("passkey"):
            self._fail("WhatsApp wants a passkey to link this account, which this tool does not support.")
        else:
            self._fail(f"Linking failed: {name}")

    def _on_connected(self, _event: Any) -> None:
        self.last_event = time.monotonic()
        self.connected.set()

    def _on_history(self, event: Any) -> None:
        sync = event.Data
        self.store.save_raw(sync)  # first, before anything can go wrong
        self.last_event = time.monotonic()
        self.history_chunks += 1
        kind = wa.HistorySync.HistorySyncType.Name(sync.syncType)
        messages = sum(len(c.messages) for c in sync.conversations)
        progress = sync.progress
        seen = self.store.ingest_history(sync)
        self.last_event = time.monotonic()
        if kind == "ON_DEMAND":
            self.on_demand.put(seen)
            return
        if kind == "FULL":
            self.full_progress = max(self.full_progress, progress)
        log(f"  history: {kind.lower():<18} {len(seen):>5} chats {messages:>7} messages  ({progress}%)")

    def _on_message(self, event: Any) -> None:
        self.last_event = time.monotonic()
        self.store.ingest_live(event)

    def _on_media_retry(self, event: Any) -> None:
        waiter = self.media_retry.get(event.MessageID)
        if waiter is not None:
            waiter.put(event)

    # --- operations -------------------------------------------------------------

    def wait_for_history(self, idle: float | None = None) -> None:
        """Block until the phone has stopped sending history.

        There is no reliable "done" signal, so this waits for silence.
        """
        fresh = self.paired_now
        idle = idle if idle is not None else (120 if fresh else 15)
        self.last_event = time.monotonic()
        log("Receiving history..." if fresh else "Catching up with new messages...")
        while True:
            self.check()
            quiet = time.monotonic() - self.last_event
            # Give a phone that has not sent anything yet more time to prepare.
            limit = idle * 2.5 if fresh and not self.history_chunks else idle
            if self.full_progress >= 100:
                limit = min(limit, 20)
            if quiet >= limit:
                break
            time.sleep(0.5)
        if fresh and not self.history_chunks:
            log("  The phone sent no history. Open WhatsApp on it and run `wa-export sync` again.")

    def fetch_names(self) -> None:
        for what, fetch, save in (
            ("contacts", self.client.contact.get_all_contacts, self.store.add_contacts),
            ("group names", self.client.get_joined_groups, self.store.add_group_names),
        ):
            try:
                save(fetch())
            except Exception as e:  # only cosmetic, the export works without
                log(f"  Could not fetch {what}: {e}")
