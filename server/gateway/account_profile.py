"""Own-account nickname, sanitized PNG avatar, studio inventory, and creation gates."""
from __future__ import annotations

import base64
import binascii
import json
import os
from pathlib import Path
import struct
import unicodedata
import zlib

from aiohttp import web

MAX_PROFILE_BODY = 100 * 1024
MAX_AVATAR_BYTES = 64 * 1024
PNG_PREFIX = "data:image/png;base64,"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_BIDI_CONTROLS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def _nickname(value):
    if not isinstance(value, str):
        raise ValueError("invalid nickname")
    value = unicodedata.normalize("NFC", value)
    if any(unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") or char in _BIDI_CONTROLS for char in value):
        raise ValueError("invalid nickname")
    value = value.strip()
    if not 1 <= len(value) <= 64:
        raise ValueError("invalid nickname")
    return value


def _sanitize_png(value):
    """Fully validate a small noninterlaced 8-bit RGB(A) PNG; drop metadata."""
    if not isinstance(value, str) or not value.startswith(PNG_PREFIX):
        raise ValueError("invalid avatar")
    encoded = value[len(PNG_PREFIX):]
    if len(encoded) > 4 * ((MAX_AVATAR_BYTES + 2) // 3):
        raise ValueError("invalid avatar")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("invalid avatar") from None
    if len(raw) > MAX_AVATAR_BYTES or not raw.startswith(PNG_SIGNATURE):
        raise ValueError("invalid avatar")
    offset, header, expected, stride = 8, None, None, None
    compressed = []
    idat_ended = ended = palette = False
    while offset < len(raw):
        if len(raw) - offset < 12:
            raise ValueError("invalid avatar")
        size = struct.unpack_from(">I", raw, offset)[0]
        end = offset + size + 12
        if end > len(raw):
            raise ValueError("invalid avatar")
        kind = raw[offset + 4:offset + 8]
        data = raw[offset + 8:offset + 8 + size]
        crc = struct.unpack_from(">I", raw, offset + 8 + size)[0]
        if (len(kind) != 4 or any(not (65 <= char <= 90 or 97 <= char <= 122) for char in kind)
                or kind[2] & 32 or zlib.crc32(kind + data) & 0xFFFFFFFF != crc):
            raise ValueError("invalid avatar")
        if header is None and kind != b"IHDR":
            raise ValueError("invalid avatar")
        if kind == b"IHDR":
            if header is not None or size != 13:
                raise ValueError("invalid avatar")
            width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", data)
            if (not 1 <= width <= 256 or not 1 <= height <= 256 or depth != 8
                    or color not in (2, 6) or (compression, filtering, interlace) != (0, 0, 0)):
                raise ValueError("invalid avatar")
            header = data
            stride = 1 + width * (3 if color == 2 else 4)
            expected = stride * height
        elif kind == b"IDAT":
            if idat_ended:
                raise ValueError("invalid avatar")
            compressed.append(data)
        elif kind == b"IEND":
            if size or not compressed or end != len(raw):
                raise ValueError("invalid avatar")
            ended = True
        elif kind in (b"acTL", b"fcTL", b"fdAT"):
            raise ValueError("invalid avatar")
        elif kind == b"PLTE":
            if palette or compressed or not size or size % 3 or size > 768:
                raise ValueError("invalid avatar")
            palette = True
        elif not kind[0] & 32:
            raise ValueError("invalid avatar")
        if compressed and kind != b"IDAT":
            idat_ended = True
        offset = end
    if not ended or header is None:
        raise ValueError("invalid avatar")
    payload = b"".join(compressed)
    try:
        inflater = zlib.decompressobj()
        pixels = inflater.decompress(payload, expected + 1)
        if (len(pixels) != expected or not inflater.eof or inflater.unused_data
                or inflater.unconsumed_tail or any(pixels[row] > 4 for row in range(0, expected, stride))):
            raise ValueError("invalid avatar")
    except zlib.error:
        raise ValueError("invalid avatar") from None
    return PNG_SIGNATURE + _chunk(b"IHDR", header) + _chunk(b"IDAT", payload) + _chunk(b"IEND", b"")


def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


class AccountProfiles:
    def __init__(self, gateway, Reject):
        self.gateway, self.reject = gateway, Reject
        self.inventory_path = Path(
            gateway.config.get("inventorySnapshot", os.environ.get("CLOUD_STUDIO_INVENTORY_SNAPSHOT", "/run/cloud-studio/inventory.json"))
        )
        self.inventory_readers = frozenset()
        readers_file = Path(
            gateway.config.get("inventoryReadersFile", os.environ.get("CLOUD_STUDIO_READERS_FILE", "/etc/cloud-studio/readers.json"))
        )
        try:
            readers = json.loads(readers_file.read_text(encoding="utf-8"))
            if isinstance(readers, list) and all(isinstance(reader, str) for reader in readers):
                self.inventory_readers = frozenset(readers)
        except (OSError, ValueError):
            pass
        self.gateway.db.execute(
            """CREATE TABLE IF NOT EXISTS account_profiles(
            account TEXT PRIMARY KEY, display_name TEXT, avatar_png BLOB, updated_at INTEGER)"""
        )
        self.gateway.db.commit()

    def display_name(self, account_id):
        row = self.gateway.db.execute("SELECT display_name FROM account_profiles WHERE account=?", (account_id,)).fetchone()
        if row is not None and row[0] is not None:
            return row[0]
        account = self.gateway.account_store.get_by_id(account_id)
        return account["displayName"] if account else account_id

    def can_view_inventory(self, account):
        return self.gateway.account_store.is_admin(account) or account in self.inventory_readers

    def can_manage_accounts(self, account):
        return self.gateway.account_store.is_admin(account)

    def can_create_isolated(self, account):
        if self.gateway.account_store.is_admin(account):
            return True
        from instance_creation import allowed_by_file
        return self.can_view_inventory(account) and allowed_by_file(account)

    def _authenticate(self, request, *, allow_inventory_query=False, allow_creation_query=False):
        self.gateway.peer(request)
        try:
            credential = self.gateway.dual.bearer(request)
            _, row = self.gateway.resolve_credential(request, credential)
            if row is None:
                raise self.reject()
        except self.reject:
            raise self.reject(401, "invalid_credentials") from None
        if request.query and not (
            (allow_inventory_query and list(request.query.items()) == [("view", "instance-inventory")])
            or (allow_creation_query and list(request.query.items()) == [("view", "instance-creation")])
        ):
            raise self.reject(400, "invalid_request")
        return row["account"]

    def _result(self, account):
        row = self.gateway.db.execute("SELECT display_name, avatar_png, updated_at FROM account_profiles WHERE account=?", (account,)).fetchone()
        name = row[0] if row is not None and row[0] is not None else self.display_name(account)
        avatar = PNG_PREFIX + base64.b64encode(row[1]).decode("ascii") if row is not None and row[1] is not None else None
        record = self.gateway.account_store.get_by_id(account)
        result = {
            "ok": True,
            "displayName": name,
            "avatarDataUrl": avatar,
            "role": record["role"] if record else "member",
            "updatedAt": row[2] if row is not None else None,
        }
        if self.can_view_inventory(account):
            result["canViewInstanceInventory"] = True
        if self.can_manage_accounts(account):
            result["canManageAccounts"] = True
        return result

    async def get(self, request):
        account = self._authenticate(request, allow_inventory_query=True)
        if request.can_read_body:
            raise self.reject(400, "invalid_request")
        if request.query:
            if not self.can_view_inventory(account):
                raise self.reject(403, "forbidden")
            try:
                with self.inventory_path.open("rb") as stream:
                    raw = stream.read(262145)
                if len(raw) > 262144:
                    raise ValueError("oversized inventory")
                snapshot = json.loads(raw)
                if not -5000 <= self.gateway.clock() * 1000 - snapshot["updatedAt"] <= 120000:
                    raise ValueError("stale inventory")
                fields = {
                    "instances": ("id", "name", "kind", "isolation"),
                    "agents": ("id", "name", "provider", "instanceIds"),
                    "devices": ("id", "name", "connections"),
                }
                result = {"updatedAt": snapshot["updatedAt"]}
                for group, keys in fields.items():
                    result[group] = [{key: row[key] for key in keys} for row in snapshot[group]]
                for device in result["devices"]:
                    device["connections"] = [{"instanceId": c["instanceId"], "online": c["online"]} for c in device["connections"]]
            except (OSError, ValueError, TypeError, KeyError):
                raise self.reject(503, "inventory_unavailable") from None
            if self.can_create_isolated(account):
                result["canCreateIsolatedInstance"] = True
            if self.can_manage_accounts(account):
                result["canManageAccounts"] = True
            for projected, source in zip(result["instances"], snapshot["instances"]):
                if source.get("relayStatus") in ("not-configured", "available", "unavailable"):
                    projected["relayStatus"] = source["relayStatus"]
                if source.get("managed") is True:
                    projected["managed"] = True
                if source.get("serviceState") in ("running", "stopped", "unknown"):
                    projected["serviceState"] = source["serviceState"]
            return web.json_response(result)
        return web.json_response(self._result(account))

    async def patch(self, request):
        account = self._authenticate(request)
        if request.content_length is not None and request.content_length > MAX_PROFILE_BODY:
            raise self.reject(413, "body_too_large")
        raw = bytearray()
        async for chunk in request.content.iter_chunked(8192):
            if len(raw) + len(chunk) > MAX_PROFILE_BODY:
                raise self.reject(413, "body_too_large")
            raw.extend(chunk)
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object_pairs)
            if not isinstance(data, dict) or not data or not set(data) <= {"displayName", "avatarDataUrl"}:
                raise ValueError("invalid request")
            name = _nickname(data["displayName"]) if "displayName" in data else None
            avatar = _sanitize_png(data["avatarDataUrl"]) if data.get("avatarDataUrl") is not None else None
        except (ValueError, UnicodeError, TypeError, RecursionError):
            raise self.reject(400, "invalid_request") from None
        account = self._authenticate(request)
        existing = self.gateway.db.execute("SELECT display_name,avatar_png FROM account_profiles WHERE account=?", (account,)).fetchone()
        if "displayName" not in data:
            name = existing[0] if existing is not None else None
        if "avatarDataUrl" not in data:
            avatar = existing[1] if existing is not None else None
        now_ms = int(self.gateway.clock() * 1000)
        with self.gateway.db:
            self.gateway.db.execute(
                """INSERT INTO account_profiles(account,display_name,avatar_png,updated_at)
                VALUES(?,?,?,?) ON CONFLICT(account) DO UPDATE SET display_name=excluded.display_name,
                avatar_png=excluded.avatar_png,updated_at=excluded.updated_at""",
                (account, name, avatar, now_ms),
            )
            if "displayName" in data and name is not None:
                self.gateway.db.execute("UPDATE accounts SET display_name=?, updated_at=? WHERE account_id=?", (name, now_ms, account))
        return web.json_response(self._result(account))

    def add_routes(self, app):
        app.router.add_get("/_access/account-profile", self.get, allow_head=False)
        app.router.add_patch("/_access/account-profile", self.patch)
        app.router.add_post("/_access/account-profile", self.create_instance)

    async def create_instance(self, request):
        from instance_creation import handle
        return await handle(self, request)
