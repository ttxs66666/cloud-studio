"""Admin account CRUD, invite links, and self-service password change HTTP routes."""
from __future__ import annotations

import asyncio
import secrets
from urllib.parse import urlsplit

from aiohttp import web
from account_store import (
    ACCOUNT_ID_RE,
    AccountError,
    generate_password,
    make_password_hash,
    password_valid,
    validate_password,
)


class AccountRoutes:
    def __init__(self, gateway, reject):
        self.g = gateway
        self.reject = reject

    def _authenticate(self, request):
        self.g.peer(request)
        try:
            credential = self.g.dual.bearer(request)
            _, row = self.g.resolve_credential(request, credential)
            if row is None:
                raise self.reject()
        except self.reject:
            raise self.reject(401, "invalid_credentials") from None
        return row

    def _require_admin(self, request):
        row = self._authenticate(request)
        if not self.g.account_store.is_admin(row["account"]):
            raise self.reject(403, "forbidden")
        return row

    def _valid_instances(self) -> set[str]:
        return set(self.g.instances.keys())

    @staticmethod
    def _error_response(err: AccountError):
        return web.json_response({"ok": False, "error": err.code, "message": err.message}, status=err.status)

    async def list_accounts(self, request):
        row = self._require_admin(request)
        self.g.rate.check("accounts-read", row["account"], 120)
        instances = [
            {
                "id": key,
                "kind": item.get("kind", "orca"),
                "origin": item["origin"],
                "displayName": item.get("displayName", key),
            }
            for key, item in self.g.instances.items()
        ]
        return web.json_response(
            {
                "ok": True,
                "accounts": self.g.account_store.list_accounts(),
                "invites": self.g.account_store.list_invites(),
                "instances": instances,
                "audit": self.g.account_store.list_audit(limit=30),
            }
        )

    async def create_account(self, request):
        row = self._require_admin(request)
        self.g.rate.check("accounts-write", row["account"], 60)
        data = await self.g.body(request)
        allowed = {"username", "displayName", "password", "instanceId", "role"}
        if not set(data) <= allowed or not {"username", "displayName", "password", "instanceId"} <= set(data):
            raise self.reject(400, "invalid_request")
        try:
            clean_pass = validate_password(data["password"])
        except ValueError as exc:
            return self._error_response(AccountError(400, "invalid_account_input", str(exc)))
        pw_hash = await asyncio.to_thread(make_password_hash, clean_pass)
        async with self.g.lock:
            try:
                created = self.g.account_store.create_account(
                    username=data["username"],
                    display_name=data["displayName"],
                    password_hash=pw_hash,
                    instance_id=data["instanceId"],
                    role=data.get("role", "member"),
                    actor=row["account"],
                    valid_instances=self._valid_instances(),
                )
            except AccountError as err:
                return self._error_response(err)
        return web.json_response({"ok": True, "account": created}, status=201)

    async def update_account(self, request):
        row = self._require_admin(request)
        self.g.rate.check("accounts-write", row["account"], 60)
        target_id = request.match_info["account_id"]
        if not ACCOUNT_ID_RE.fullmatch(target_id):
            raise self.reject(400, "invalid_request")
        data = await self.g.body(request)
        allowed = {"displayName", "role", "instanceId", "enabled"}
        if not data or not set(data) <= allowed:
            raise self.reject(400, "invalid_request")
        if "enabled" in data and type(data["enabled"]) is not bool:
            raise self.reject(400, "invalid_request")
        async with self.g.lock:
            try:
                updated = self.g.account_store.update_account(
                    target_id,
                    display_name=data.get("displayName"),
                    role=data.get("role"),
                    instance_id=data.get("instanceId"),
                    enabled=data.get("enabled"),
                    actor=row["account"],
                    valid_instances=self._valid_instances(),
                )
            except AccountError as err:
                return self._error_response(err)
        return web.json_response({"ok": True, "account": updated})

    async def reset_password(self, request):
        row = self._require_admin(request)
        self.g.rate.check("accounts-write", row["account"], 30)
        target_id = request.match_info["account_id"]
        if not ACCOUNT_ID_RE.fullmatch(target_id):
            raise self.reject(400, "invalid_request")
        data = await self.g.body(request)
        if not set(data) <= {"password", "generate"}:
            raise self.reject(400, "invalid_request")
        new_pw = None if data.get("generate") is True else data.get("password")
        if new_pw is None and data.get("generate") is not True:
            raise self.reject(400, "invalid_request")
        generated_pw = None
        if data.get("generate") is True:
            generated_pw = generate_password(16)
            clean_pass = generated_pw
        else:
            try:
                clean_pass = validate_password(new_pw)
            except ValueError as exc:
                return self._error_response(AccountError(400, "invalid_password", str(exc)))
        pw_hash = await asyncio.to_thread(make_password_hash, clean_pass)
        async with self.g.lock:
            try:
                account, generated = self.g.account_store.reset_password(
                    target_id,
                    None,
                    actor=row["account"],
                    password_hash=pw_hash,
                    generated_password=generated_pw,
                )
            except AccountError as err:
                return self._error_response(err)
        payload = {"ok": True, "account": account}
        if generated is not None:
            payload["generatedPassword"] = generated
        return web.json_response(payload)

    async def revoke_sessions(self, request):
        row = self._require_admin(request)
        self.g.rate.check("accounts-write", row["account"], 60)
        target_id = request.match_info["account_id"]
        if not ACCOUNT_ID_RE.fullmatch(target_id):
            raise self.reject(400, "invalid_request")
        async with self.g.lock:
            try:
                revoked = self.g.account_store.revoke_sessions(target_id, actor=row["account"])
            except AccountError as err:
                return self._error_response(err)
        return web.json_response({"ok": True, "revokedSessions": revoked})

    async def delete_account(self, request):
        row = self._require_admin(request)
        self.g.rate.check("accounts-write", row["account"], 30)
        target_id = request.match_info["account_id"]
        if not ACCOUNT_ID_RE.fullmatch(target_id):
            raise self.reject(400, "invalid_request")
        async with self.g.lock:
            try:
                self.g.account_store.delete_account(target_id, actor=row["account"])
            except AccountError as err:
                return self._error_response(err)
        return web.json_response({"ok": True})

    async def create_invite(self, request):
        row = self._require_admin(request)
        self.g.rate.check("accounts-write", row["account"], 40)
        data = await self.g.body(request)
        allowed = {"instanceId", "role", "ttlHours", "note"}
        if not set(data) <= allowed or "instanceId" not in data:
            raise self.reject(400, "invalid_request")
        ttl_hours = data.get("ttlHours", 24)
        if type(ttl_hours) is not int or not 1 <= ttl_hours <= 720:
            raise self.reject(400, "invalid_request")
        async with self.g.lock:
            try:
                invite, raw_code = self.g.account_store.create_invite(
                    instance_id=data["instanceId"],
                    role=data.get("role", "member"),
                    ttl_seconds=ttl_hours * 3600,
                    note=data.get("note", ""),
                    actor=row["account"],
                    valid_instances=self._valid_instances(),
                )
            except AccountError as err:
                return self._error_response(err)
        return web.json_response({"ok": True, "invite": invite, "inviteCode": raw_code}, status=201)

    async def revoke_invite(self, request):
        row = self._require_admin(request)
        self.g.rate.check("accounts-write", row["account"], 60)
        invite_id = request.match_info["invite_id"]
        if not ACCOUNT_ID_RE.fullmatch(invite_id):
            raise self.reject(400, "invalid_request")
        async with self.g.lock:
            try:
                self.g.account_store.revoke_invite(invite_id, actor=row["account"])
            except AccountError as err:
                return self._error_response(err)
        return web.json_response({"ok": True})

    async def change_own_password(self, request):
        row = self._authenticate(request)
        self.g.rate.check("password-change", row["account"], 10)
        data = await self.g.body(request)
        if set(data) != {"currentPassword", "newPassword"}:
            raise self.reject(400, "invalid_request")
        async with self.g.password_slots:
            account = self.g.account_store.get_by_id(row["account"])
            if account is None or not account["enabled"]:
                return self._error_response(AccountError(403, "invalid_credentials", "当前账号不可用。"))
            current_ok = isinstance(data["currentPassword"], str) and await asyncio.to_thread(
                password_valid, data["currentPassword"], account["passwordHash"]
            )
            if not current_ok:
                return self._error_response(AccountError(403, "invalid_current_password", "当前密码不正确。"))
            try:
                clean_new = validate_password(data["newPassword"])
            except ValueError as exc:
                return self._error_response(AccountError(400, "invalid_password", str(exc)))
            new_hash = await asyncio.to_thread(make_password_hash, clean_new)
            async with self.g.lock:
                try:
                    revoked = self.g.account_store.change_own_password(
                        row["account"],
                        data["currentPassword"],
                        clean_new,
                        keep_session_hash=row["hash"],
                        current_verified=True,
                        new_password_hash=new_hash,
                    )
                except AccountError as err:
                    return self._error_response(err)
        return web.json_response({"ok": True, "revokedOtherSessions": revoked})

    async def register_with_invite(self, request):
        _, ip = self.g.peer(request)
        if request.host != urlsplit(self.g.config["authOrigin"]).netloc:
            raise self.reject(403, "untrusted_auth_host")
        self.g.rate.check("register-ip", ip, 10)
        data = await self.g.body(request)
        if set(data) != {"inviteCode", "username", "displayName", "password", "installationId"}:
            raise self.reject(400, "invalid_request")
        from gateway import SESSION_TTL, canonical_uuid, digest

        installation = canonical_uuid(data["installationId"])
        async with self.g.password_slots:
            try:
                clean_pass = validate_password(data["password"])
            except ValueError as exc:
                return self._error_response(AccountError(400, "invalid_account_input", str(exc)))
            pw_hash = await asyncio.to_thread(make_password_hash, clean_pass)
            async with self.g.lock:
                try:
                    account = self.g.account_store.redeem_invite(
                        invite_code=data["inviteCode"],
                        username=data["username"],
                        display_name=data["displayName"],
                        password_hash=pw_hash,
                        valid_instances=self._valid_instances(),
                    )
                except AccountError as err:
                    return self._error_response(err)
                raw_session = secrets.token_urlsafe(48)
                self.g.db.execute(
                    "INSERT INTO sessions(hash,account,instance,installation,expires) VALUES(?,?,?,?,?)",
                    (digest(raw_session), account["accountId"], account["instanceId"], installation, self.g.clock() + SESSION_TTL),
                )
                self.g.account_store.record_login(account["accountId"])
                row = self.g.session(raw_session, installation)
                envelope = self.g.envelope(row, raw_session)
        return web.json_response(envelope, status=201)

    def add_routes(self, app):
        app.router.add_get("/_access/accounts", self.list_accounts, allow_head=False)
        app.router.add_post("/_access/accounts", self.create_account)
        app.router.add_patch("/_access/accounts/{account_id}", self.update_account)
        app.router.add_post("/_access/accounts/{account_id}/reset-password", self.reset_password)
        app.router.add_post("/_access/accounts/{account_id}/revoke-sessions", self.revoke_sessions)
        app.router.add_delete("/_access/accounts/{account_id}", self.delete_account)
        app.router.add_post("/_access/accounts/invites", self.create_invite)
        app.router.add_delete("/_access/accounts/invites/{invite_id}", self.revoke_invite)
        app.router.add_post("/_access/account-password", self.change_own_password)
        app.router.add_post("/_tenant/register", self.register_with_invite)
