"""SQLite-backed dynamic account, role, invite, and audit storage for Cloud Studio."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import time
import unicodedata

PASSWORD_N = 16384
HASH_RE = re.compile(r"^[a-f0-9]{64}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,80}$")
ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
ROLES = frozenset(("admin", "member"))
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128
_BIDI_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def make_password_hash(password: str, *, salt: bytes | None = None) -> str:
    if not isinstance(password, str) or not 1 <= len(password) <= 1024:
        raise ValueError("密码长度无效。")
    salt = salt or secrets.token_bytes(16)
    result = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=PASSWORD_N,
        r=8,
        p=1,
        dklen=32,
        maxmem=64 * 1024 * 1024,
    )
    return f"scrypt${PASSWORD_N}$8$1${salt.hex()}${result.hex()}"


def password_valid(password: str, encoded: str) -> bool:
    try:
        algorithm, n, r, p, salt, expected = encoded.split("$")
        if (algorithm, n, r, p) != ("scrypt", str(PASSWORD_N), "8", "1") or len(salt) != 32 or not HASH_RE.fullmatch(expected):
            return False
        actual = make_password_hash(password, salt=bytes.fromhex(salt)).rsplit("$", 1)[1]
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError, AttributeError):
        return False


def validate_username(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("请输入有效的登录账号。")
    cleaned = value.strip()
    if not USERNAME_RE.fullmatch(cleaned):
        raise ValueError("账号仅支持 1~80 位字母、数字、点、下划线、@ 或短横线。")
    return cleaned


def validate_display_name(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("请输入有效的显示名称。")
    normalized = unicodedata.normalize("NFC", value).strip()
    if not 1 <= len(normalized) <= 64:
        raise ValueError("显示名称需为 1~64 个字符。")
    if any(unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp") or ch in _BIDI_CONTROLS for ch in normalized):
        raise ValueError("显示名称包含无效控制字符。")
    return normalized


def validate_password(value: str, *, min_len: int = MIN_PASSWORD_LEN) -> str:
    if not isinstance(value, str) or not min_len <= len(value) <= MAX_PASSWORD_LEN or not value.isprintable():
        raise ValueError(f"密码需为 {min_len}~{MAX_PASSWORD_LEN} 位可显示字符。")
    return value


def generate_password(length: int = 16) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#%^&*-_"
    return "".join(secrets.choice(alphabet) for _ in range(max(12, length)))


class AccountError(ValueError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class AccountStore:
    """Manages dynamic accounts, roles, one-time invite tokens, and audit records in SQLite."""

    def __init__(self, db: sqlite3.Connection, *, clock=time.time):
        self.db = db
        self.clock = clock
        self._init_schema()

    def _init_schema(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                account_id TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                instance_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin', 'member')),
                enabled INTEGER NOT NULL DEFAULT 1,
                protected INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'dynamic',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                created_by TEXT NOT NULL DEFAULT '',
                last_login_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS account_invites (
                invite_id TEXT PRIMARY KEY,
                code_hash TEXT NOT NULL UNIQUE,
                instance_id TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin', 'member')),
                note TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                redeemed_at INTEGER,
                redeemed_by TEXT,
                revoked INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS account_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at INTEGER NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT ''
            );
            """
        )
        self.db.commit()

    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    def _audit(self, actor: str, action: str, target: str, detail: str = "") -> None:
        self.db.execute(
            "INSERT INTO account_audit_log(at, actor, action, target, detail) VALUES(?,?,?,?,?)",
            (self._now_ms(), actor[:80], action[:64], target[:80], detail[:200]),
        )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> dict:
        return {
            "accountId": row["account_id"],
            "username": row["username"],
            "displayName": row["display_name"],
            "passwordHash": row["password_hash"],
            "instanceId": row["instance_id"],
            "role": row["role"],
            "enabled": bool(row["enabled"]),
            "protected": bool(row["protected"]),
            "source": row["source"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "createdBy": row["created_by"],
            "lastLoginAt": row["last_login_at"],
        }

    def seed_from_config(self, config_accounts: list[dict], *, admin_ids: frozenset[str] = frozenset()) -> None:
        now = self._now_ms()
        with self.db:
            for item in config_accounts:
                account_id = item["accountId"]
                exists = self.db.execute("SELECT 1 FROM accounts WHERE account_id=?", (account_id,)).fetchone()
                if exists is not None:
                    continue
                role = item.get("role")
                if role not in ROLES:
                    role = "admin" if account_id in admin_ids else "member"
                protected = 1 if item.get("protected", role == "admin") else 0
                enabled = 1 if item.get("enabled", True) else 0
                self.db.execute(
                    """
                    INSERT OR IGNORE INTO accounts(
                        account_id, username, display_name, password_hash, instance_id,
                        role, enabled, protected, source, created_at, updated_at, created_by
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        account_id,
                        item["username"],
                        item["displayName"],
                        item["passwordHash"],
                        item["instanceId"],
                        role,
                        enabled,
                        protected,
                        "seed",
                        now,
                        now,
                        "system",
                    ),
                )

    def sync_provisioned_account(self, instance_id: str, display_name: str, password_hash: str) -> None:
        """Ensure an isolated studio created by the instance manager has a matching SQLite account."""
        now = self._now_ms()
        existing = self.db.execute("SELECT 1 FROM accounts WHERE account_id=?", (instance_id,)).fetchone()
        if existing is not None:
            return
        with self.db:
            self.db.execute(
                """
                INSERT OR IGNORE INTO accounts(
                    account_id, username, display_name, password_hash, instance_id,
                    role, enabled, protected, source, created_at, updated_at, created_by
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    instance_id,
                    instance_id,
                    display_name,
                    password_hash,
                    instance_id,
                    "member",
                    1,
                    0,
                    "provisioned",
                    now,
                    now,
                    "instance-manager",
                ),
            )

    def disable_instance_accounts(self, instance_id: str, *, actor: str = "instance-manager") -> int:
        now = self._now_ms()
        rows = self.db.execute(
            "SELECT account_id FROM accounts WHERE instance_id=? AND protected=0 AND role!='admin'",
            (instance_id,),
        ).fetchall()
        count = 0
        with self.db:
            for (account_id,) in rows:
                self.db.execute("UPDATE accounts SET enabled=0, updated_at=? WHERE account_id=?", (now, account_id))
                self._revoke_sessions_in_tx(account_id)
                self._audit(actor, "account_auto_disabled", account_id, f"instance={instance_id}")
                count += 1
        return count

    def get_by_id(self, account_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM accounts WHERE account_id=?", (account_id,)).fetchone()
        return self._row_to_record(row) if row is not None else None

    def get_by_username(self, username: str) -> dict | None:
        row = self.db.execute("SELECT * FROM accounts WHERE username=?", (username,)).fetchone()
        return self._row_to_record(row) if row is not None else None

    def is_admin(self, account_id: str) -> bool:
        row = self.db.execute("SELECT role, enabled FROM accounts WHERE account_id=?", (account_id,)).fetchone()
        return row is not None and bool(row["enabled"]) and row["role"] == "admin"

    def record_login(self, account_id: str) -> None:
        with self.db:
            self.db.execute("UPDATE accounts SET last_login_at=? WHERE account_id=?", (self._now_ms(), account_id))

    def _active_admin_count(self, *, excluding: str | None = None) -> int:
        if excluding is None:
            row = self.db.execute("SELECT COUNT(*) FROM accounts WHERE role='admin' AND enabled=1").fetchone()
        else:
            row = self.db.execute(
                "SELECT COUNT(*) FROM accounts WHERE role='admin' AND enabled=1 AND account_id!=?",
                (excluding,),
            ).fetchone()
        return int(row[0])

    def _revoke_sessions_in_tx(self, account_id: str, *, keep_session_hash: str | None = None) -> int:
        if keep_session_hash:
            cur = self.db.execute(
                "UPDATE sessions SET revoked=1 WHERE account=? AND revoked=0 AND hash!=?",
                (account_id, keep_session_hash),
            )
            self.db.execute(
                "DELETE FROM accesses WHERE session IN (SELECT hash FROM sessions WHERE account=? AND hash!=?)",
                (account_id, keep_session_hash),
            )
            self.db.execute(
                "UPDATE launches SET pending=1 WHERE session IN (SELECT hash FROM sessions WHERE account=? AND hash!=?)",
                (account_id, keep_session_hash),
            )
        else:
            cur = self.db.execute("UPDATE sessions SET revoked=1 WHERE account=? AND revoked=0", (account_id,))
            self.db.execute(
                "DELETE FROM accesses WHERE session IN (SELECT hash FROM sessions WHERE account=?)",
                (account_id,),
            )
            self.db.execute(
                "UPDATE launches SET pending=1 WHERE session IN (SELECT hash FROM sessions WHERE account=?)",
                (account_id,),
            )
        return cur.rowcount

    def list_accounts(self) -> list[dict]:
        now_sec = self.clock()
        rows = self.db.execute(
            """
            SELECT a.*,
                   COALESCE(p.display_name, a.display_name) AS effective_name,
                   (SELECT COUNT(*) FROM sessions s WHERE s.account=a.account_id AND s.revoked=0 AND s.expires>?) AS active_sessions
            FROM accounts a
            LEFT JOIN account_profiles p ON p.account=a.account_id
            ORDER BY CASE WHEN a.role='admin' THEN 0 ELSE 1 END, a.created_at ASC, a.username ASC
            """,
            (now_sec,),
        ).fetchall()
        return [
            {
                "accountId": row["account_id"],
                "username": row["username"],
                "displayName": row["effective_name"],
                "instanceId": row["instance_id"],
                "role": row["role"],
                "enabled": bool(row["enabled"]),
                "protected": bool(row["protected"]),
                "source": row["source"],
                "activeSessions": int(row["active_sessions"]),
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
                "createdBy": row["created_by"],
                "lastLoginAt": row["last_login_at"],
            }
            for row in rows
        ]

    def create_account(
        self,
        *,
        username: str,
        display_name: str,
        password: str | None = None,
        password_hash: str | None = None,
        instance_id: str,
        role: str = "member",
        actor: str,
        valid_instances: set[str] | frozenset[str],
        source: str = "dynamic",
        protected: bool = False,
    ) -> dict:
        try:
            clean_user = validate_username(username)
            clean_name = validate_display_name(display_name)
            pw_hash = password_hash if password_hash is not None else make_password_hash(validate_password(password or ""))
        except ValueError as exc:
            raise AccountError(400, "invalid_account_input", str(exc)) from None
        if role not in ROLES:
            raise AccountError(400, "invalid_role", "账号角色仅支持 admin 或 member。")
        if instance_id not in valid_instances:
            raise AccountError(400, "invalid_instance", "目标工作室实例不存在。")
        if self.get_by_username(clean_user) is not None:
            raise AccountError(409, "username_exists", "该登录账号已存在，请换一个用户名。")

        account_id = "acc-" + secrets.token_hex(12)
        now = self._now_ms()
        with self.db:
            self.db.execute(
                """
                INSERT INTO accounts(
                    account_id, username, display_name, password_hash, instance_id,
                    role, enabled, protected, source, created_at, updated_at, created_by
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    account_id,
                    clean_user,
                    clean_name,
                    pw_hash,
                    instance_id,
                    role,
                    1,
                    1 if protected else 0,
                    source,
                    now,
                    now,
                    actor,
                ),
            )
            self._audit(actor, "account_created", account_id, f"username={clean_user} role={role} instance={instance_id}")
        return self._public_by_id(account_id)

    def _public_by_id(self, account_id: str) -> dict:
        for item in self.list_accounts():
            if item["accountId"] == account_id:
                return item
        raise AccountError(404, "account_not_found", "找不到指定账号。")

    def update_account(
        self,
        account_id: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        instance_id: str | None = None,
        enabled: bool | None = None,
        actor: str,
        valid_instances: set[str] | frozenset[str],
    ) -> dict:
        current = self.get_by_id(account_id)
        if current is None:
            raise AccountError(404, "account_not_found", "找不到指定账号。")

        new_name = current["displayName"]
        if display_name is not None:
            try:
                new_name = validate_display_name(display_name)
            except ValueError as exc:
                raise AccountError(400, "invalid_display_name", str(exc)) from None

        new_role = current["role"]
        if role is not None:
            if role not in ROLES:
                raise AccountError(400, "invalid_role", "账号角色仅支持 admin 或 member。")
            new_role = role

        new_instance = current["instanceId"]
        if instance_id is not None:
            if instance_id not in valid_instances:
                raise AccountError(400, "invalid_instance", "目标工作室实例不存在。")
            new_instance = instance_id

        new_enabled = current["enabled"] if enabled is None else bool(enabled)

        if current["role"] == "admin" and (new_role != "admin" or not new_enabled):
            if self._active_admin_count(excluding=account_id) == 0:
                raise AccountError(409, "last_admin_protected", "至少需要保留一个启用中的管理员账号。")

        revoke = (not new_enabled) or (new_instance != current["instanceId"])
        now = self._now_ms()
        with self.db:
            self.db.execute(
                """
                UPDATE accounts
                SET display_name=?, role=?, instance_id=?, enabled=?, updated_at=?
                WHERE account_id=?
                """,
                (new_name, new_role, new_instance, 1 if new_enabled else 0, now, account_id),
            )
            if display_name is not None:
                self.db.execute(
                    "UPDATE account_profiles SET display_name=?, updated_at=? WHERE account=?",
                    (new_name, now, account_id),
                )
            if revoke:
                self._revoke_sessions_in_tx(account_id)
            self._audit(
                actor,
                "account_updated",
                account_id,
                f"role={new_role} instance={new_instance} enabled={int(new_enabled)}",
            )
        return self._public_by_id(account_id)

    def reset_password(
        self,
        account_id: str,
        new_password: str | None,
        *,
        actor: str,
        password_hash: str | None = None,
        generated_password: str | None = None,
    ) -> tuple[dict, str | None]:
        current = self.get_by_id(account_id)
        if current is None:
            raise AccountError(404, "account_not_found", "找不到指定账号。")
        generated = generated_password
        if password_hash is not None:
            pw_hash = password_hash
        else:
            if new_password is None:
                generated = generate_password(16)
                clean_pass = generated
            else:
                try:
                    clean_pass = validate_password(new_password)
                except ValueError as exc:
                    raise AccountError(400, "invalid_password", str(exc)) from None
            pw_hash = make_password_hash(clean_pass)
        now = self._now_ms()
        with self.db:
            self.db.execute(
                "UPDATE accounts SET password_hash=?, updated_at=? WHERE account_id=?",
                (pw_hash, now, account_id),
            )
            self._revoke_sessions_in_tx(account_id)
            self._audit(actor, "password_reset", account_id, "sessions_revoked=1")
        return self._public_by_id(account_id), generated

    def change_own_password(
        self,
        account_id: str,
        current_password: str,
        new_password: str,
        *,
        keep_session_hash: str | None = None,
        current_verified: bool = False,
        new_password_hash: str | None = None,
    ) -> int:
        account = self.get_by_id(account_id)
        if account is None or not account["enabled"]:
            raise AccountError(403, "invalid_credentials", "当前账号不可用。")
        if not current_verified and (not isinstance(current_password, str) or not password_valid(current_password, account["passwordHash"])):
            raise AccountError(403, "invalid_current_password", "当前密码不正确。")
        try:
            clean_new = validate_password(new_password)
        except ValueError as exc:
            raise AccountError(400, "invalid_password", str(exc)) from None
        if current_password == clean_new:
            raise AccountError(400, "password_unchanged", "新密码不能与当前密码相同。")
        pw_hash = new_password_hash if new_password_hash is not None else make_password_hash(clean_new)
        now = self._now_ms()
        with self.db:
            self.db.execute(
                "UPDATE accounts SET password_hash=?, updated_at=? WHERE account_id=?",
                (pw_hash, now, account_id),
            )
            revoked = self._revoke_sessions_in_tx(account_id, keep_session_hash=keep_session_hash)
            self._audit(account_id, "password_changed", account_id, f"other_sessions_revoked={revoked}")
        return revoked

    def revoke_sessions(self, account_id: str, *, actor: str) -> int:
        if self.get_by_id(account_id) is None:
            raise AccountError(404, "account_not_found", "找不到指定账号。")
        with self.db:
            revoked = self._revoke_sessions_in_tx(account_id)
            self._audit(actor, "sessions_revoked", account_id, f"count={revoked}")
        return revoked

    def delete_account(self, account_id: str, *, actor: str) -> None:
        current = self.get_by_id(account_id)
        if current is None:
            raise AccountError(404, "account_not_found", "找不到指定账号。")
        if current["protected"]:
            raise AccountError(409, "protected_account", "受保护的内置主账号不可删除。")
        if current["accountId"] == actor:
            raise AccountError(409, "cannot_delete_self", "不能删除当前正在登录的管理员账号。")
        if current["role"] == "admin" and self._active_admin_count(excluding=account_id) == 0:
            raise AccountError(409, "last_admin_protected", "至少需要保留一个启用中的管理员账号。")
        with self.db:
            self._revoke_sessions_in_tx(account_id)
            self.db.execute("DELETE FROM account_profiles WHERE account=?", (account_id,))
            self.db.execute("DELETE FROM accounts WHERE account_id=?", (account_id,))
            self._audit(actor, "account_deleted", account_id, f"username={current['username']}")

    def create_invite(
        self,
        *,
        instance_id: str,
        role: str = "member",
        ttl_seconds: int = 86400,
        note: str = "",
        actor: str,
        valid_instances: set[str] | frozenset[str],
    ) -> tuple[dict, str]:
        if role not in ROLES:
            raise AccountError(400, "invalid_role", "邀请角色仅支持 admin 或 member。")
        if instance_id not in valid_instances:
            raise AccountError(400, "invalid_instance", "目标工作室实例不存在。")
        if type(ttl_seconds) is not int or not 300 <= ttl_seconds <= 30 * 86400:
            raise AccountError(400, "invalid_ttl", "邀请有效期需在 5 分钟至 30 天之间。")
        clean_note = ""
        if note:
            try:
                clean_note = validate_display_name(note)
            except ValueError as exc:
                raise AccountError(400, "invalid_note", str(exc)) from None

        invite_id = "inv-" + secrets.token_hex(8)
        raw_code = "cs_" + secrets.token_urlsafe(24)
        now = self._now_ms()
        expires = now + ttl_seconds * 1000
        with self.db:
            self.db.execute(
                """
                INSERT INTO account_invites(
                    invite_id, code_hash, instance_id, role, note, created_by, created_at, expires_at
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (invite_id, sha256_hex(raw_code), instance_id, role, clean_note, actor, now, expires),
            )
            self._audit(actor, "invite_created", invite_id, f"instance={instance_id} role={role}")
        return {
            "inviteId": invite_id,
            "instanceId": instance_id,
            "role": role,
            "note": clean_note,
            "createdBy": actor,
            "createdAt": now,
            "expiresAt": expires,
            "status": "active",
        }, raw_code

    def list_invites(self, *, limit: int = 40) -> list[dict]:
        now = self._now_ms()
        rows = self.db.execute(
            "SELECT * FROM account_invites ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        result = []
        for row in rows:
            if row["revoked"]:
                status = "revoked"
            elif row["redeemed_at"] is not None:
                status = "redeemed"
            elif row["expires_at"] <= now:
                status = "expired"
            else:
                status = "active"
            result.append(
                {
                    "inviteId": row["invite_id"],
                    "instanceId": row["instance_id"],
                    "role": row["role"],
                    "note": row["note"],
                    "createdBy": row["created_by"],
                    "createdAt": row["created_at"],
                    "expiresAt": row["expires_at"],
                    "redeemedAt": row["redeemed_at"],
                    "redeemedBy": row["redeemed_by"],
                    "status": status,
                }
            )
        return result

    def revoke_invite(self, invite_id: str, *, actor: str) -> None:
        row = self.db.execute("SELECT invite_id, redeemed_at FROM account_invites WHERE invite_id=?", (invite_id,)).fetchone()
        if row is None:
            raise AccountError(404, "invite_not_found", "找不到该邀请码。")
        if row["redeemed_at"] is not None:
            raise AccountError(409, "invite_already_used", "该邀请码已被使用，无法撤销。")
        with self.db:
            self.db.execute("UPDATE account_invites SET revoked=1 WHERE invite_id=?", (invite_id,))
            self._audit(actor, "invite_revoked", invite_id, "")

    def redeem_invite(
        self,
        *,
        invite_code: str,
        username: str,
        display_name: str,
        password: str | None = None,
        password_hash: str | None = None,
        valid_instances: set[str] | frozenset[str],
    ) -> dict:
        if not isinstance(invite_code, str) or not 12 <= len(invite_code.strip()) <= 256:
            raise AccountError(403, "invalid_invite", "邀请码无效或已过期。")
        try:
            clean_user = validate_username(username)
            clean_name = validate_display_name(display_name)
            pw_hash = password_hash if password_hash is not None else make_password_hash(validate_password(password or ""))
        except ValueError as exc:
            raise AccountError(400, "invalid_account_input", str(exc)) from None

        code_hash = sha256_hex(invite_code.strip())
        now = self._now_ms()
        account_id = "acc-" + secrets.token_hex(12)

        with self.db:
            row = self.db.execute("SELECT * FROM account_invites WHERE code_hash=?", (code_hash,)).fetchone()
            if (
                row is None
                or row["revoked"]
                or row["redeemed_at"] is not None
                or row["expires_at"] <= now
                or row["instance_id"] not in valid_instances
            ):
                raise AccountError(403, "invalid_invite", "邀请码无效、已使用或已过期。")
            if self.db.execute("SELECT 1 FROM accounts WHERE username=?", (clean_user,)).fetchone() is not None:
                raise AccountError(409, "username_exists", "该登录账号已存在，请换一个用户名。")
            updated = self.db.execute(
                "UPDATE account_invites SET redeemed_at=?, redeemed_by=? WHERE invite_id=? AND redeemed_at IS NULL AND revoked=0",
                (now, account_id, row["invite_id"]),
            )
            if updated.rowcount != 1:
                raise AccountError(403, "invalid_invite", "邀请码已被使用。")
            self.db.execute(
                """
                INSERT INTO accounts(
                    account_id, username, display_name, password_hash, instance_id,
                    role, enabled, protected, source, created_at, updated_at, created_by
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    account_id,
                    clean_user,
                    clean_name,
                    pw_hash,
                    row["instance_id"],
                    row["role"],
                    1,
                    0,
                    "invite",
                    now,
                    now,
                    row["created_by"],
                ),
            )
            self._audit(
                account_id,
                "invite_redeemed",
                account_id,
                f"invite={row['invite_id']} instance={row['instance_id']} role={row['role']}",
            )
        return self.get_by_id(account_id)

    def list_audit(self, *, limit: int = 50) -> list[dict]:
        rows = self.db.execute(
            "SELECT id, at, actor, action, target, detail FROM account_audit_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "at": row["at"],
                "actor": row["actor"],
                "action": row["action"],
                "target": row["target"],
                "detail": row["detail"],
            }
            for row in rows
        ]
