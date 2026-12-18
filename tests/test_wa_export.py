import json
import os
import queue
import re

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from wa_export import backfill as bf
from wa_export import wa
from wa_export.export import Exporter
from wa_export.media import Downloader, Gone, decrypt_retry, media_path, retry_key
from wa_export.parse import parse
from wa_export.session import Session, render_qr
from wa_export.store import Store

ANN = "15550001@s.whatsapp.net"
ANN_LID = "999@lid"
GROUP = "123-456@g.us"


def web(chat, id, ts, text=None, me=False, sender=None, **kw):
    m = wa.WebMessageInfo(messageTimestamp=ts, **kw)
    m.key.remoteJID, m.key.ID, m.key.fromMe = chat, id, me
    if sender:
        m.participant = sender
    if text is not None:
        m.message.conversation = text
    return m


def sync(chat, *messages, kind=wa.HistorySync.FULL, **conv):
    s = wa.HistorySync(syncType=kind)
    c = s.conversations.add(ID=chat, **conv)
    for m in messages:
        c.messages.add(message=m)
    return s


def live(chat, id, ts, message, sender=None):
    j = wa.make_jid
    return wa.neo.Message(
        Info=wa.neo.MessageInfo(
            MessageSource=wa.neo.MessageSource(
                Chat=j(chat), Sender=j(sender or chat), IsFromMe=False, IsGroup=chat.endswith("g.us"),
                SenderAlt=j("@"), RecipientAlt=j("@"), BroadcastListOwner=j("@"),
            ),
            ID=id, ServerID=0, Type="text", Pushname="Ann", Timestamp=ts * 1000, Category="",
            Multicast=False, MediaType="", Edit="",
        ),
        Message=message, IsEphemeral=False, IsViewOnce=False, IsViewOnceV2=False, IsViewOnceV2Extension=False,
        IsDocumentWithCaption=False, IsLottieSticker=False, IsEdit=False, UnavailableRequestID="", RetryCount=0,
    )


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "a.db", tmp_path / "raw")
    yield s
    s.close()


def row(store, id):
    return store.query("SELECT * FROM messages WHERE id=?", id)[0]


def test_parse_unwraps_nested_media_and_quote():
    m = wa.Message()
    img = m.ephemeralMessage.message.viewOnceMessageV2.message.imageMessage
    img.caption, img.mimetype = "hi", "image/jpeg"
    img.contextInfo.stanzaID = "Q"
    img.contextInfo.quotedMessage.conversation = "orig"
    p = parse(m)
    assert (p.type, p.text, p.media_field, p.quoted_id, p.quoted_text) == ("image", "hi", "imageMessage", "Q", "orig")
    v = wa.Message()
    v.ptvMessage.mimetype = "video/mp4"
    assert parse(v).media_field == "videoMessage"


def test_lid_chat_merges_into_phone_chat(store):
    store.ingest_history(sync(ANN_LID, web(ANN_LID, "1", 100, "a")))
    s = sync(ANN, web(ANN, "1", 100, "a"), web(ANN, "2", 200, "b"), name="Ann")
    s.phoneNumberToLidMappings.add(pnJID=ANN, lidJID=ANN_LID)
    store.ingest_history(s)
    assert store.totals()["messages"] == 2 and store.totals()["chats"] == 1
    assert store.identities(ANN) == [ANN_LID, ANN]


def test_tombstone_and_stale_copy_do_not_lose_content(store):
    store.ingest_history(sync(ANN, web(ANN, "1", 100, "secret"), web(ANN, "2", 101, "typo")))
    edit = wa.Message()
    edit.protocolMessage.type = wa.ProtocolMessage.MESSAGE_EDIT
    edit.protocolMessage.key.ID = "2"
    edit.protocolMessage.editedMessage.conversation = "fixed"
    store.ingest_live(live(ANN, "e", 150, edit))
    store.ingest_history(sync(
        ANN, web(ANN, "1", 100, messageStubType=wa.WebMessageInfo.REVOKE), web(ANN, "2", 101, "typo")))
    assert (row(store, "1")["text"], row(store, "1")["deleted"]) == ("secret", 1)
    assert (row(store, "2")["text"], row(store, "2")["edited"]) == ("fixed", 1)


def test_live_message_time_and_reaction(store):
    store.ingest_live(live(GROUP, "1", 1700000000, wa.Message(conversation="yo"), sender=ANN))
    r = wa.Message()
    r.reactionMessage.key.ID, r.reactionMessage.text = "1", "👍"
    store.ingest_live(live(GROUP, "r", 1700000001, r, sender=ANN))
    assert row(store, "1")["ts"] == 1700000000
    assert row(store, "1")["sender"] == ANN
    assert [x["emoji"] for x in store.query("SELECT * FROM reactions")] == ["👍"]
    r.reactionMessage.text = ""
    store.ingest_live(live(GROUP, "r2", 1700000002, r, sender=ANN))
    assert not store.query("SELECT * FROM reactions")


class FakeSession:
    """A phone holding `total` messages, that only answers to one of the chat's JIDs."""

    def __init__(self, store, total, answers_to):
        self.store, self.answers_to = store, answers_to
        self.phone = [web(ANN, f"m{i}", 1000 + i, f"t{i}") for i in range(total)]
        self.on_demand = queue.Queue()
        self.client = self
        self.requests = 0

    def check(self):
        pass

    def request_history_sync(self, chat, message_id, from_me, timestamp, count):
        self.requests += 1
        if wa.jid_str(chat) != self.answers_to:
            return
        at = int(message_id[1:])
        s = sync(self.answers_to, *self.phone[max(0, at - count):at], kind=wa.HistorySync.ON_DEMAND)
        s.conversations[0].endOfHistoryTransferType = 1 if at <= count else 2
        self.on_demand.put(self.store.ingest_history(s))


@pytest.mark.parametrize("answers_to", [ANN, ANN_LID])
def test_backfill_pages_to_the_start(store, answers_to):
    phone = FakeSession(store, 230, answers_to)
    s = sync(ANN, phone.phone[-1])
    s.phoneNumberToLidMappings.add(pnJID=ANN, lidJID=ANN_LID)
    store.ingest_history(s)
    assert bf.backfill_chat(phone, store, ANN, wait=0.05, pause=0) == "complete"
    assert store.totals()["messages"] == 230
    assert phone.requests <= 6  # 5 pages, at most one wrong guess about the identity


def test_backfill_silent_phone(store):
    store.ingest_history(sync(ANN, web(ANN, "m5", 1005, "x")))
    assert bf.backfill_chat(FakeSession(store, 9, None), store, ANN, wait=0.02, pause=0) == "timeout"


def document(name="../../../evil.pdf"):
    m = web(ANN, "../doc", 1700000000)
    d = m.message.documentMessage
    d.mimetype, d.fileName, d.mediaKey, d.directPath, d.fileLength = "application/pdf", name, b"k" * 32, "/old", 3
    return m


def retry_event(result, path="/new"):
    key, iv = b"k" * 32, os.urandom(12)
    plain = wa.MediaRetryNotification(stanzaID="../doc", directPath=path, result=result).SerializeToString()
    return wa.neo.MediaRetry(
        Ciphertext=AESGCM(retry_key(key)).encrypt(iv, plain, b"../doc"), IV=iv, Timestamp=0,
        MessageID="../doc", ChatID=wa.make_jid(ANN), FromMe=False,
    )


def test_retry_decryption():
    assert decrypt_retry(retry_event(wa.MediaRetryNotification.SUCCESS), b"k" * 32) == "/new"
    with pytest.raises(Gone):
        decrypt_retry(retry_event(wa.MediaRetryNotification.NOT_FOUND), b"k" * 32)


def test_expired_media_is_reuploaded_and_stays_in_directory(store, tmp_path):
    store.ingest_history(sync(ANN, document()))

    class Phone:
        media_retry = {}

        def __init__(self):
            self.client = self

        def check(self):
            pass

        def send_media_retry_receipt(self, info, key):
            assert info.SerializeToString()  # all required fields are set
            self.media_retry[info.ID].put(retry_event(wa.MediaRetryNotification.SUCCESS))

        def download_any(self, message, path):
            if message.documentMessage.directPath != "/new":
                raise Exception("download failed with status code 410")
            with open(path, "wb") as f:
                f.write(b"pdf")

    root = tmp_path / "media"
    Downloader(Phone(), store, root).run(workers=1)
    r = row(store, "../doc")
    assert r["media_error"] is None
    assert ".." not in r["media_path"].split("/")
    assert (root / r["media_path"]).resolve().is_relative_to(root.resolve())
    assert (root / r["media_path"]).read_bytes() == b"pdf"
    assert media_path(r).endswith(".pdf")


def test_export(store, tmp_path):
    poll = web(GROUP, "p", 300, sender=ANN)
    poll.message.pollCreationMessageV3.name = "Lunch?"
    poll.message.pollCreationMessageV3.options.add(optionName="Yes")
    import hashlib
    poll.pollUpdates.add().vote.selectedOptions.append(hashlib.sha256(b"Yes").digest())
    store.ingest_history(sync(
        GROUP, web(GROUP, "1", 100, "<script>alert(1)</script> https://e.com/?a=1&b=\"2", sender=ANN, pushName="Ann"),
        web(GROUP, "2", 200, "line1\nline2", me=True), poll, document(), name="Trip <b>/../x"))
    out = tmp_path / "export"
    assert Exporter(store, out, tmp_path / "media", include_raw=True).run() == 1
    page = next(p for p in (out / "html").glob("*.html") if p.name != "index.html").read_text()
    assert "<script" not in page and "<b>" not in page and "1 × Yes" in page
    data = json.loads(next(p for p in (out / "json").glob("*.json") if p.name[0] != "_").read_text())
    by_id = {m["id"]: m for m in data["messages"]}
    assert by_id["1"]["sender"] == "Ann" and by_id["2"]["sender"] == "Me"
    assert by_id["p"]["poll_votes"] == {"Yes": 1} and "raw" in by_id["1"]
    assert "Me: line1\nline2" in next((out / "txt").glob("*.txt")).read_text()


def test_raw_blob_can_be_reindexed(store, tmp_path):
    import gzip
    store.save_raw(sync(ANN, web(ANN, "1", 100, "a")))
    blob = next((tmp_path / "raw").glob("*.pb.gz"))
    store.ingest_history(wa.HistorySync.FromString(gzip.decompress(blob.read_bytes())))
    assert row(store, "1")["text"] == "a"


def test_session_callbacks_exist(store, tmp_path):
    """The private neonize hook we override must still be there after an upgrade."""
    assert hasattr(wa.NewClient, "_NewClient__onLoginStatus")
    s = Session(tmp_path / "s.db", store)
    assert 13 in s.client.event.list_func


def test_qr_text_matches_matrix():
    import segno
    text = render_qr("2@hello")
    cells = [re.sub(r"\x1b\[[\d;]*m", "", line) for line in text.split("\n")]
    top = {" ": 0, "▀": 1, "▄": 0, "█": 1}
    low = {" ": 0, "▀": 0, "▄": 1, "█": 1}
    got = [[t[c] for c in line] for line in cells for t in (top, low)]
    want = [list(map(int, r)) for r in segno.make_qr("2@hello", error="l").matrix_iter(border=4)]
    assert got[: len(want)] == want
