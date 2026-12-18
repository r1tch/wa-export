"""Command line interface."""

from __future__ import annotations

import argparse
import gzip
import os
import sys
from datetime import datetime
from pathlib import Path


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wa-export", description="Export your own WhatsApp history by linking as a companion device."
    )
    p.add_argument("--data", type=Path, default=Path("wa-data"), help="data directory (default: ./wa-data)")
    p.add_argument("-v", "--verbose", action="store_true", help="show protocol logs (contains private data)")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")

    back = argparse.ArgumentParser(add_help=False)
    back.add_argument("--chat", help="only chats whose name or number contains this")
    back.add_argument("--since", help="do not go further back than this date (YYYY-MM-DD)", type=_date, default=0)
    back.add_argument("--batch", type=int, default=50, help="messages per request (default: 50)")
    back.add_argument("--wait", type=float, default=45, help="seconds to wait for each answer (default: 45)")
    back.add_argument("--redo", action="store_true", help="also retry chats that are already complete")
    med = argparse.ArgumentParser(add_help=False)
    med.add_argument("--max-mb", type=float, help="skip attachments larger than this")
    med.add_argument("--workers", type=int, default=4, help="parallel downloads (default: 4)")
    med.add_argument("--no-reupload", action="store_true", help="do not ask the phone to re-upload expired media")
    exp = argparse.ArgumentParser(add_help=False)
    exp.add_argument("--format", action="append", choices=("json", "txt", "html"), help="repeatable (default: all)")
    exp.add_argument("--raw", action="store_true", help="include the complete protobuf of each message in the JSON")

    run = sub.add_parser("run", parents=[back, med, exp], help="everything: sync, backfill, media, export")
    run.add_argument("--no-backfill", action="store_true")
    run.add_argument("--no-media", action="store_true")
    sub.add_parser("sync", help="link (first time) and receive the history the phone sends")
    sub.add_parser("backfill", parents=[back], help="ask the phone for older messages, chat by chat")
    sub.add_parser("media", parents=[med], help="download attachments")
    sub.add_parser("export", parents=[exp], help="write JSON, text and HTML (offline)")
    sub.add_parser("status", help="show what is in the archive (offline)")
    sub.add_parser("reindex", help="re-read the saved history blobs into the archive (offline)")
    sub.add_parser("logout", help="unlink this device from the account")
    return p


def _date(text: str) -> int:
    try:
        return int(datetime.strptime(text, "%Y-%m-%d").timestamp())
    except ValueError:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DD") from None


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command is None:
        parser().print_help()
        return 2

    # Imported late so that --help is instant
    from .session import WaError, log
    from .store import Store

    data: Path = args.data
    os.umask(0o077)  # session keys and private messages: owner only
    data.mkdir(parents=True, exist_ok=True)
    store = Store(data / "archive.db", data / "raw")
    try:
        return _dispatch(args, data, store)
    except KeyboardInterrupt:
        log("\nInterrupted. Everything received so far is saved; run the command again to continue.")
        return 130
    except WaError as e:
        log(f"Error: {e}")
        return 1
    finally:
        store.close()


def _dispatch(args: argparse.Namespace, data: Path, store) -> int:
    from .session import Session, WaError, log

    command = args.command
    if command == "status":
        return _status(store)
    if command == "reindex":
        from . import wa

        blobs = sorted((data / "raw").glob("*.pb.gz"))
        for blob in blobs:
            store.ingest_history(wa.HistorySync.FromString(gzip.decompress(blob.read_bytes())))
        log(f"Re-read {len(blobs)} history blobs.")
        return _status(store)
    if command == "export":
        return _export(args, data, store)

    session_db = data / "session.db"
    if command != "run" and command != "sync" and not session_db.exists():
        raise WaError("Not linked yet. Run `wa-export sync` first.")

    with Session(session_db, store, args.verbose) as session:
        if command == "logout":
            session.client.logout()
            log("Unlinked. The archive and exports are still in " + str(data))
            return 0
        # Also for backfill and media: messages queued while we were offline arrive now.
        session.wait_for_history()
        session.fetch_names()
        if command == "backfill" or (command == "run" and not args.no_backfill):
            from .backfill import backfill

            try:
                backfill(
                    session, store, pattern=args.chat, count=args.batch, wait=args.wait, since=args.since, redo=args.redo
                )
            except WaError as e:
                if command != "run" or session.failure:
                    raise
                log(f"  {e}\n  Continuing with what we have.")
        if command == "media" or (command == "run" and not args.no_media):
            from .media import Downloader

            Downloader(session, store, data / "media", ask_phone=not args.no_reupload).run(args.workers, args.max_mb)
    if command == "run":
        return _export(args, data, store)
    return _status(store)


def _export(args: argparse.Namespace, data: Path, store) -> int:
    from .export import FORMATS, Exporter
    from .session import log

    formats = tuple(args.format or FORMATS)
    chats = Exporter(store, data / "export", data / "media", args.raw).run(formats)
    log(f"Exported {chats} chats to {data / 'export'}")
    return _status(store)


def _status(store) -> int:
    t = store.totals()
    oldest = datetime.fromtimestamp(t["oldest"]).strftime("%Y-%m-%d") if t["oldest"] else "-"
    print(f"{t['messages']:,} messages in {t['chats']:,} chats, back to {oldest}")
    print(f"{t['downloaded']:,} of {t['media']:,} attachments downloaded")
    states = store.query(
        """SELECT coalesce(c.backfill, 'not backfilled') AS s, count(DISTINCT m.chat) AS n
        FROM messages m LEFT JOIN chats c ON c.jid=m.chat GROUP BY s ORDER BY n DESC"""
    )
    print("Backfill: " + (", ".join(f"{r['n']} {r['s']}" for r in states) or "-"))
    empty = store.query("SELECT count(*) AS n FROM chats WHERE jid NOT IN (SELECT chat FROM messages)")[0]["n"]
    if empty:
        print(f"{empty} known chats have no messages here, so there is nothing to backfill from")
    return 0


if __name__ == "__main__":
    sys.exit(main())
