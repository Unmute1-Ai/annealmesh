"""Admin CLI for minting and revoking hosted API keys (no self-serve signup).

Usage:
    python -m hosted.keys_cli mint --plan pro [--db hosted.db]
    python -m hosted.keys_cli revoke --key am_... [--db hosted.db]
    python -m hosted.keys_cli show   --key am_... [--db hosted.db]

``mint`` prints the plaintext key exactly once — only its SHA-256 hash is
stored. ``--db`` defaults to ``HOSTED_DB_PATH`` or ``hosted.db``.
"""
from __future__ import annotations

import argparse
import os
import sys

from .keys import KEY_PREFIX, generate_api_key, hash_api_key
from .plans import PLANS
from .store import SQLiteUsageStore, UsageStore


def _store(db_path: str) -> UsageStore:
    return SQLiteUsageStore(db_path)


def _plan(value: str) -> str:
    if value not in PLANS:
        raise argparse.ArgumentTypeError(
            f"unknown plan {value!r}; choose from: {', '.join(sorted(PLANS))}"
        )
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m hosted.keys_cli",
        description="Mint and revoke hosted AnnealMesh API keys",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def with_db(name: str, help: str) -> argparse.ArgumentParser:
        # --db is accepted on the command and on each subcommand; a None
        # default means "not given here", resolved after parsing.
        cmd = sub.add_parser(name, help=help)
        cmd.add_argument(
            "--db", dest="db_local", default=None, help=argparse.SUPPRESS
        )
        return cmd

    parser.add_argument(
        "--db",
        dest="db_global",
        default=None,
        help="SQLite usage-store path (default: HOSTED_DB_PATH or hosted.db)",
    )
    mint = with_db("mint", "Mint a new API key; prints it once")
    mint.add_argument("--plan", type=_plan, required=True)
    revoke = with_db("revoke", "Revoke an API key (terminal)")
    revoke.add_argument("--key", type=str, required=True)
    show = with_db("show", "Show a key's record (hash only)")
    show.add_argument("--key", type=str, required=True)

    args = parser.parse_args(argv)
    db_path = args.db_local or args.db_global or os.getenv(
        "HOSTED_DB_PATH", "hosted.db"
    )
    store = _store(db_path)
    try:
        if args.command == "mint":
            key = generate_api_key()
            key_hash = hash_api_key(key)
            store.create_key(key_hash, args.plan)
            record = store.get_key(key_hash)
            assert record is not None  # just inserted
            print("Store this key now; it is not recoverable:")
            print(key)
            print(f"key_hash={key_hash} plan={record.plan}")
            return 0

        key = args.key
        if not key.startswith(KEY_PREFIX):
            print(f"error: key must start with {KEY_PREFIX}", file=sys.stderr)
            return 2
        key_hash = hash_api_key(key)
        if args.command == "revoke":
            if store.revoke_key(key_hash):
                print("key revoked")
                return 0
            print("error: unknown key", file=sys.stderr)
            return 1
        record = store.get_key(key_hash)
        if record is None:
            print("error: unknown key", file=sys.stderr)
            return 1
        print(
            f"key_hash={record.key_hash} plan={record.plan} "
            f"revoked={record.revoked_at is not None} "
            f"runs={record.monthly_run_count} concurrent={record.concurrent_runs}"
        )
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
