"""Inspect and branch a local ArcLoom session database."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from .storage import SessionStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--tenant-id", default="local")
    parser.add_argument("--session-db", type=Path, default=Path("results/sessions.sqlite"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    history = commands.add_parser("history")
    history.add_argument("session")
    history.add_argument("--after", type=int, default=0)
    history.add_argument("--limit", type=int, default=100)
    history.add_argument("--contains", default="")
    pending = commands.add_parser("pending")
    pending.add_argument("session")
    fork = commands.add_parser("fork")
    fork.add_argument("session")
    fork.add_argument("destination")
    fork.add_argument("--through", type=int, required=True)
    args = parser.parse_args()

    try:
        store = SessionStore(args.session_db, tenant_id=args.tenant_id, user_id=args.user_id)
        sessions = store.list_sessions()
        if args.command == "list":
            records = sessions
        else:
            if not any(item["name"] == args.session for item in sessions):
                parser.error("Unknown session")
            session = store.open(args.session)
            if args.command == "fork":
                session.fork(args.destination, through=args.through)
                records = [{"name": args.destination, "parent": args.session, "fork_at": args.through}]
            elif args.command == "pending":
                records = [asdict(item) for item in session.pending()]
            else:
                turns = session.history(after=args.after, limit=args.limit, contains=args.contains)
                records = [asdict(item) for item in turns]
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(records, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
