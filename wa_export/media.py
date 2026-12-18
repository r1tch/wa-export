"""Download attachments, asking the phone to re-upload the ones that expired."""

from __future__ import annotations

import mimetypes
import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from . import wa
from .parse import parse
from .session import Session, log
from .store import Store

EXTENSIONS = {"audio/ogg": ".ogg", "image/jpeg": ".jpg", "image/webp": ".webp", "audio/mp4": ".m4a"}
EXPIRED = re.compile(r"\b(403|404|410)\b")
GONE = "gone: no longer available on the phone"


class Gone(Exception):
    pass


def safe_name(text: str, limit: int = 80) -> str:
    """File name from untrusted text: no separators, control characters or leading dots."""
    text = re.sub(r"[^\w\-. ()+@&,']", "_", text, flags=re.UNICODE)
    return text[:limit].strip(". ") or "_"


def media_path(row) -> str:
    """Path relative to the media directory."""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(row["ts"]))
    base = f"{stamp}_{safe_name(row['id'])}"
    if row["media_name"]:
        stem, dot, ext = row["media_name"].rpartition(".")
        if not dot or len(ext) > 8:
            stem, ext = row["media_name"], ""
        base += f"_{safe_name(stem)}"
        if ext:
            return f"{safe_name(row['chat'])}/{base}.{safe_name(ext)}"
    mime = (row["media_mime"] or "").split(";")[0].strip()
    return f"{safe_name(row['chat'])}/{base}{EXTENSIONS.get(mime) or mimetypes.guess_extension(mime) or '.bin'}"


def retry_key(media_key: bytes) -> bytes:
    return HKDF(SHA256(), 32, salt=None, info=b"WhatsApp Media Retry Notification").derive(media_key)


def decrypt_retry(event, media_key: bytes) -> str:
    """New direct path from a media retry notification."""
    if event.HasField("Error") and not event.Ciphertext:
        raise Gone if event.Error.Code == 2 else RuntimeError(f"phone error {event.Error.Code}")
    plain = AESGCM(retry_key(media_key)).decrypt(event.IV, event.Ciphertext, event.MessageID.encode())
    notif = wa.MediaRetryNotification.FromString(plain)
    if notif.result == wa.MediaRetryNotification.NOT_FOUND:
        raise Gone
    if notif.result != wa.MediaRetryNotification.SUCCESS or not notif.directPath:
        raise RuntimeError("phone could not re-upload the file")
    return notif.directPath


class Downloader:
    def __init__(self, session: Session, store: Store, root: Path, ask_phone: bool = True, retry_wait: float = 30):
        self.session, self.store, self.root = session, store, root
        self.ask_phone, self.retry_wait = ask_phone, retry_wait
        self._silent = 0
        self._lock = threading.Lock()

    def _reupload(self, web: wa.WebMessageInfo, media_key: bytes) -> str:
        """Ask the phone to upload the file again and return its new path."""
        chat = wa.make_jid(web.key.remoteJID)
        sender = web.participant or web.key.participant
        info = wa.neo.MessageInfo(
            MessageSource=wa.neo.MessageSource(
                Chat=chat,
                Sender=wa.make_jid(sender) if sender else chat,
                IsFromMe=web.key.fromMe,
                IsGroup=chat.Server == "g.us",
                SenderAlt=wa.make_jid("@"), RecipientAlt=wa.make_jid("@"), BroadcastListOwner=wa.make_jid("@"),
            ),
            ID=web.key.ID, ServerID=0, Type="", Pushname="", Timestamp=web.messageTimestamp,
            Category="", Multicast=False, MediaType="", Edit="",
        )
        answer: queue.Queue = queue.Queue()
        self.session.media_retry[web.key.ID] = answer
        try:
            self.session.client.send_media_retry_receipt(info, media_key)
            event = answer.get(timeout=self.retry_wait)
        except queue.Empty:
            with self._lock:
                self._silent += 1
                if self._silent == 10:
                    self.ask_phone = False
                    log("  The phone is not answering re-upload requests; skipping them for this run.")
            raise RuntimeError("expired, and the phone did not answer") from None
        finally:
            self.session.media_retry.pop(web.key.ID, None)
        with self._lock:
            self._silent = 0
        return decrypt_retry(event, media_key)

    def fetch(self, row) -> str:
        """Download one attachment; returns its path relative to the media directory."""
        web = wa.WebMessageInfo.FromString(row["raw"])
        parsed = parse(web.message)
        if parsed.media is None:
            raise RuntimeError("no media in message")
        message = wa.Message(**{parsed.media_field: parsed.media})
        media = getattr(message, parsed.media_field)
        rel = media_path(row)
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".part")
        try:
            if not media.directPath:
                raise RuntimeError("404: message has no download path")
            self.session.client.download_any(message, str(tmp))
        except Exception as e:
            if not EXPIRED.search(str(e)):
                raise
            if not media.mediaKey:
                raise Gone from e
            if not self.ask_phone:
                raise RuntimeError("expired") from e
            media.directPath = self._reupload(web, media.mediaKey)
            media.ClearField("URL")
            self.session.client.download_any(message, str(tmp))
        tmp.replace(target)
        return rel

    def run(self, workers: int = 4, max_mb: float | None = None) -> None:
        rows = self.store.query(
            """SELECT chat, id, ts, media_mime, media_name, media_size, raw FROM messages
            WHERE media_mime IS NOT NULL AND media_path IS NULL AND coalesce(media_error, '') != ?
            AND (? IS NULL OR coalesce(media_size, 0) <= ?) ORDER BY ts DESC""",
            GONE, max_mb, (max_mb or 0) * 1024 * 1024,
        )
        size = sum(r["media_size"] or 0 for r in rows) / 1024**2
        log(f"Downloading {len(rows)} attachments ({size:,.0f} MB)...")
        ok = failed = 0
        pool = ThreadPoolExecutor(workers)
        try:
            futures = {pool.submit(self.fetch, r): (r["chat"], r["id"]) for r in rows}
            rows.clear()
            for future in as_completed(futures):
                self.session.check()
                key = futures.pop(future)
                try:
                    path, error = future.result(), None
                    ok += 1
                except Exception as e:
                    path, error = None, GONE if isinstance(e, Gone) else str(e) or repr(e)
                    failed += 1
                self.store.execute("UPDATE messages SET media_path=?, media_error=? WHERE chat=? AND id=?", path, error, *key)
                if (ok + failed) % 100 == 0:
                    log(f"  {ok + failed} done, {failed} unavailable")
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        log(f"  {ok} downloaded, {failed} unavailable")
