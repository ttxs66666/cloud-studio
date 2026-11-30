#!/usr/bin/env python3
"""Headless administration CLI for Cloud Studio accounts & invites."""
from __future__ import annotations

import argparse
import getpass
import json
import sqlite3
import sys
from pathlib import Path

from account_store import AccountError, AccountStore, generate_password, make_password_hash


def _open_store(config_path: str | None, db_path_override: str | None):
    if config_path:
        config = json.loads(Path(config_path).read_text(encoding="utf-8"))
        db_path = Path(config["database"])
    else:
        config = {"instances": {}, "accounts": [], "adminAccounts": []}
        db_path = Path(db_path_override)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(db_path))
    db.row_factory = sqlite3.Row
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY,account TEXT NOT NULL,instance TEXT NOT NULL,installation TEXT NOT NULL,expires REAL NOT NULL,revoked INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS accesses(hash TEXT PRIMARY KEY,session TEXT NOT NULL REFERENCES sessions(hash),expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS launches(session TEXT NOT NULL REFERENCES sessions(hash),installation TEXT NOT NULL,launch_session TEXT NOT NULL,pending INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(session,installation,launch_session));
        CREATE TABLE IF NOT EXISTS account_profiles(account TEXT PRIMARY KEY, display_name TEXT, avatar_png BLOB, updated_at INTEGER);
        """
    )
    store = AccountStore(db)
    store.seed_from_config(config.get("accounts", []), admin_ids=frozenset(config.get("adminAccounts", [])))
    return config, db, store


def main(argv=None):
    parser = argparse.ArgumentParser(prog="cloud-studio-admin", description="Cloud Studio account management CLI")
    parser.add_argument("--config", default=None, help="Path to gateway.json")
    parser.add_argument("--db", default=None, help="Direct path to gateway SQLite database (optional alternative to --config)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list-accounts", help="List all studio accounts")

    p_add = sub.add_parser("add-account", help="Create a new account")
    p_add.add_argument("--username", required=True)
    p_add.add_argument("--display-name", required=True)
    p_add.add_argument("--instance", required=True)
    p_add.add_argument("--role", choices=("admin", "member"), default="member")
    p_add.add_argument("--password", default=None, help="Leave omitted to prompt or use --generate")
    p_add.add_argument("--generate", action="store_true")
    p_add.add_argument("--protected", action="store_true")

    p_reset = sub.add_parser("reset-password", help="Reset password & revoke all active sessions")
    p_reset.add_argument("account_id")
    p_reset.add_argument("--password", default=None)
    p_reset.add_argument("--generate", action="store_true")

    p_enable = sub.add_parser("set-enabled", help="Enable or disable an account")
    p_enable.add_argument("account_id")
    p_enable.add_argument("enabled", choices=("true", "false"))

    p_role = sub.add_parser("set-role", help="Change account role")
    p_role.add_argument("account_id")
    p_role.add_argument("role", choices=("admin", "member"))

    p_revoke = sub.add_parser("revoke-sessions", help="Force sign out all sessions of an account")
    p_revoke.add_argument("account_id")

    p_del = sub.add_parser("delete-account", help="Delete an account")
    p_del.add_argument("account_id")

    p_inv = sub.add_parser("create-invite", help="Create a one-time registration invite code")
    p_inv.add_argument("--instance", required=True)
    p_inv.add_argument("--role", choices=("admin", "member"), default="member")
    p_inv.add_argument("--ttl-hours", type=int, default=24)
    p_inv.add_argument("--note", default="")

    p_hash = sub.add_parser("hash-password", help="Generate a scrypt password hash for bootstrap config")
    p_hash.add_argument("--password", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "hash-password":
        pw = args.password if args.password is not None else getpass.getpass("Password: ")
        print(make_password_hash(pw))
        return 0

    if not args.config and not args.db:
        parser.error("one of --config or --db is required")
    config, db, store = _open_store(args.config, args.db)
    valid_instances = set(config.get("instances", {}).keys())
    if not valid_instances and args.db and getattr(args, "instance", None):
        valid_instances = {args.instance}
    try:
        if args.cmd == "list-accounts":
            print(json.dumps(store.list_accounts(), ensure_ascii=False, indent=2))
        elif args.cmd == "add-account":
            pw = generate_password(16) if args.generate else (args.password or getpass.getpass("Password: "))
            acc = store.create_account(
                username=args.username,
                display_name=args.display_name,
                password=pw,
                instance_id=args.instance,
                role=args.role,
                actor="cli-admin",
                valid_instances=valid_instances,
                protected=args.protected,
            )
            out = {"account": acc}
            if args.generate:
                out["generatedPassword"] = pw
            print(json.dumps(out, ensure_ascii=False, indent=2))
        elif args.cmd == "reset-password":
            pw = None if args.generate else (args.password or getpass.getpass("New password: "))
            acc, generated = store.reset_password(args.account_id, pw, actor="cli-admin")
            out = {"account": acc}
            if generated is not None:
                out["generatedPassword"] = generated
            print(json.dumps(out, ensure_ascii=False, indent=2))
        elif args.cmd == "set-enabled":
            acc = store.update_account(
                args.account_id,
                enabled=(args.enabled == "true"),
                actor="cli-admin",
                valid_instances=valid_instances,
            )
            print(json.dumps(acc, ensure_ascii=False, indent=2))
        elif args.cmd == "set-role":
            acc = store.update_account(
                args.account_id,
                role=args.role,
                actor="cli-admin",
                valid_instances=valid_instances,
            )
            print(json.dumps(acc, ensure_ascii=False, indent=2))
        elif args.cmd == "revoke-sessions":
            count = store.revoke_sessions(args.account_id, actor="cli-admin")
            print(json.dumps({"ok": True, "revokedSessions": count}))
        elif args.cmd == "delete-account":
            store.delete_account(args.account_id, actor="cli-admin")
            print(json.dumps({"ok": True}))
        elif args.cmd == "create-invite":
            inv, code = store.create_invite(
                instance_id=args.instance,
                role=args.role,
                ttl_seconds=args.ttl_hours * 3600,
                note=args.note,
                actor="cli-admin",
                valid_instances=valid_instances,
            )
            print(json.dumps({"invite": inv, "inviteCode": code}, ensure_ascii=False, indent=2))
    except AccountError as err:
        print(f"Error ({err.code}): {err.message}", file=sys.stderr)
        return 1
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
