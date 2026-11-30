"""Fixed-route Cloud Studio authentication & multi-studio gateway."""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict, deque
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import posixpath
import re
import secrets
import sqlite3
import stat
import time
from urllib.parse import urlsplit
import uuid

from aiohttp import ClientSession, ClientTimeout, TCPConnector, UnixConnector, web
from account_routes import AccountRoutes
from account_store import AccountStore, make_password_hash, password_valid
from instance_registry import InstanceRegistry, REGISTRY_INTERVAL

MAX_BODY = 8192
MAX_RESPONSE = 2 * 1024 * 1024
SESSION_TTL = 30 * 86400
ACCESS_TTL = 86400
HASH_RE = re.compile(r"^[a-f0-9]{64}$")
PUBLIC_UI_SHELLS = {"personal": "/_orca/personal", "trial": "/_orca/trial", "primary": "/_orca/primary", "isolated": "/_orca/isolated"}
INSTANCE_SLUG = re.compile(r"[a-z][a-z0-9-]{0,47}")
ISOLATED_T3_SLUG = re.compile(r"i-[a-f0-9]{24}")
ISOLATED_T3_SOCKETS = {"t3Upstream": "orca.sock", "pairUpstream": "access.sock", "relayUpstream": "relay.sock"}
UPSTREAM_FIELDS = (*ISOLATED_T3_SOCKETS, "accessUpstream")
INTERNAL_CREDENTIAL_FIELDS = ("internalInvite", "internalRegistrationKey", "pairKey")
INVENTORY_RELAY_HEADERS = {
    "backend": "X-Orca-Inventory-Orca-Installation-Sha256",
    "backend:t3": "X-Orca-Inventory-T3-Installation-Sha256",
}


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class Reject(Exception):
    def __init__(self, status=403, code="access_denied"):
        self.status, self.code = status, code


def canonical_uuid(value):
    try:
        if not isinstance(value, str) or len(value) > 36:
            raise ValueError()
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise Reject(400, "invalid_installation") from None


def validate_upstream(value):
    if isinstance(value, str) and value.startswith("unix:/"):
        if not posixpath.isabs(value[5:]) or "?" in value or "#" in value:
            raise ValueError("Invalid fixed upstream")
        return
    parsed = urlsplit(value)
    try:
        valid = parsed.scheme == "http" and ipaddress.ip_address(parsed.hostname).is_loopback
    except (ValueError, TypeError):
        valid = False
    if not valid or parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.username or parsed.password or not parsed.port:
        raise ValueError("Upstream must be fixed HTTP loopback or absolute unix socket")


def validate_isolated_shell(config, instance_id, instance, shared_origin):
    shell = instance.get("publicUiShell")
    if "publicUiShell" not in instance:
        if shared_origin and instance_id not in PUBLIC_UI_SHELLS:
            raise ValueError("New shared-origin instance requires an explicit public UI shell")
        return
    shell_host = config["instances"].get(shell) or config["instances"].get("trial") or config["instances"].get("primary")
    if (
        shell not in PUBLIC_UI_SHELLS
        or not config.get("sharedOriginRouting")
        or not shell_host
        or shell_host["origin"] != instance["origin"]
        or instance_id in PUBLIC_UI_SHELLS
        or not INSTANCE_SLUG.fullmatch(instance_id)
        or instance.get("legacyDeviceScope")
    ):
        raise ValueError("Invalid public UI shell for isolated instance")

    runtime_dir = config.get("isolatedSocketRoot", "/run/cloud-studio")
    socket_dir = f"{runtime_dir.rstrip('/')}/studio-{instance_id}/ingress"
    legacy_dir = f"/run/orca-tenant-{instance_id}/ingress"
    allowed_dirs = (socket_dir, legacy_dir)
    if not any(
        instance["accessUpstream"] == f"unix:{d}/access.sock" and instance["relayUpstream"] == f"unix:{d}/relay.sock"
        for d in allowed_dirs
    ):
        raise ValueError("Isolated instance requires its own fixed access and relay sockets")

    credentials = {instance["internalInvite"], instance["internalRegistrationKey"]}
    if len(credentials) != 2:
        raise ValueError("Isolated instance requires independent credentials")
    other_instances = [other for key, other in config["instances"].items() if key != instance_id]
    other_instances.append(config.get("t3") or {})
    expected_sockets = {
        posixpath.normpath("/" + instance["accessUpstream"][5:].lstrip("/")),
        posixpath.normpath("/" + instance["relayUpstream"][5:].lstrip("/")),
    }
    for other in other_instances:
        for field in UPSTREAM_FIELDS:
            upstream = other.get(field, "")
            if upstream.startswith("unix:/") and posixpath.normpath("/" + upstream[5:].lstrip("/")) in expected_sockets:
                raise ValueError("Isolated instance sockets may not be reused")
        for field in INTERNAL_CREDENTIAL_FIELDS:
            if other.get(field) in credentials:
                raise ValueError("Isolated instance credentials may not be reused")


def validate_isolated_t3(config, instance_id, instance, shared_origin):
    if (
        not ISOLATED_T3_SLUG.fullmatch(instance_id)
        or shared_origin
        or instance.get("legacyDeviceScope")
        or "publicUiShell" in instance
        or "accessUpstream" in instance
        or instance.get("legacy")
        or "internalInvite" in instance
    ):
        raise ValueError("Isolated T3 needs its own HTTPS origin and no Orca access route")
    origin, auth = urlsplit(instance["origin"]), urlsplit(config["authOrigin"])
    if (
        origin.hostname != auth.hostname
        or origin.netloc != f"{auth.hostname}:{origin.port}"
        or origin.port not in config.get("isolatedT3Ports", ())
    ):
        raise ValueError("Isolated T3 needs its own approved HTTPS port")
    runtime_dir = config.get("isolatedSocketRoot", "/run/cloud-studio")
    allowed_dirs = (f"{runtime_dir.rstrip('/')}/studio-{instance_id}/ingress", f"/run/orca-tenant-{instance_id}/ingress")
    if not any(
        all(instance.get(key) == f"unix:{d}/{name}" for key, name in ISOLATED_T3_SOCKETS.items())
        for d in allowed_dirs
    ):
        raise ValueError("Isolated T3 requires its own fixed runtime, pair and relay sockets")
    credentials = set()
    for field in ("pairKey", "internalRegistrationKey"):
        value = instance.get(field)
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", value):
            raise ValueError("Missing isolated T3 credential")
        credentials.add(value)
    if len(credentials) != 2:
        raise ValueError("Isolated T3 requires distinct credentials")
    expected = {posixpath.normpath("/" + instance[key][5:].lstrip("/")) for key in ISOLATED_T3_SOCKETS}
    others = [other for key, other in config["instances"].items() if key != instance_id]
    others.append(config.get("t3") or {})
    for other in others:
        for field in UPSTREAM_FIELDS:
            upstream = other.get(field, "")
            if upstream.startswith("unix:/") and posixpath.normpath("/" + upstream[5:].lstrip("/")) in expected:
                raise ValueError("Isolated T3 sockets may not be reused")
        if any(other.get(field) in credentials for field in INTERNAL_CREDENTIAL_FIELDS):
            raise ValueError("Isolated T3 credentials may not be reused")


def validate_config(config):
    listen_host = config.get("listenHost", "127.0.0.1")
    listen_port = config.get("listenPort", 18468)
    try:
        if not ipaddress.ip_address(listen_host).is_loopback:
            raise ValueError()
    except ValueError:
        raise ValueError("Gateway must listen on a loopback IP address") from None
    if type(listen_port) is not int or not 1024 <= listen_port <= 65535:
        raise ValueError("Gateway listenPort must be 1024..65535")
    max_instances = config.get("maxInstances", 32)
    if not 1 <= len(config["instances"]) <= max_instances:
        raise ValueError("Invalid instance count")
    ports = config.get("isolatedT3Ports", [])
    if (
        not isinstance(ports, list)
        or len(ports) > 32
        or any(type(port) is not int or not 1024 <= port <= 65535 for port in ports)
        or len(ports) != len(set(ports))
    ):
        raise ValueError("Invalid approved T3 HTTPS ports")
    origins = set()
    origin_keys = {}
    origin_counts = defaultdict(int)
    for key, instance in config["instances"].items():
        parsed = urlsplit(instance["origin"])
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("Invalid or duplicate trusted origin")
        origin_key = (parsed.hostname, parsed.port if parsed.port is not None else 443)
        if origin_counts[origin_key] and not config.get("sharedOriginRouting"):
            raise ValueError("Invalid or duplicate trusted origin")
        origin_counts[origin_key] += 1
        origin_keys[key] = origin_key
        origins.add(instance["origin"])
        if instance.get("kind", "orca") == "orca":
            validate_upstream(instance["accessUpstream"])
            validate_upstream(instance["relayUpstream"])
            for secret in ("internalInvite", "internalRegistrationKey"):
                if not isinstance(instance.get(secret), str) or not 16 <= len(instance[secret]) <= 2048:
                    raise ValueError("Missing internal credential")
        elif instance["kind"] != "t3":
            raise ValueError("Invalid instance kind")
        if type(instance.get("legacyDeviceScope", False)) is not bool:
            raise ValueError("Invalid legacy scope")
        legacy = instance.get("legacy", {})
        for field in ("inviteSha256", "knownInstallationHashes"):
            if not isinstance(legacy.get(field, []), list) or any(not HASH_RE.fullmatch(x) for x in legacy.get(field, [])):
                raise ValueError("Invalid frozen legacy list")
        if legacy and not instance.get("legacyDeviceScope"):
            raise ValueError("Legacy compatibility requires explicit legacy scope")
        if legacy.get("registrationKeySha256") and not HASH_RE.fullmatch(legacy["registrationKeySha256"]):
            raise ValueError("Invalid legacy registration hash")
    for instance_id, instance in config["instances"].items():
        shared_origin = origin_counts[origin_keys[instance_id]] > 1
        if instance.get("kind") == "t3":
            validate_isolated_t3(config, instance_id, instance, shared_origin)
        else:
            validate_isolated_shell(config, instance_id, instance, shared_origin)
    if config["authOrigin"] not in origins:
        raise ValueError("Authentication origin must be one trusted instance origin")
    if config.get("t3"):
        t3 = config["t3"]
        if t3.get("instanceId") not in config["instances"]:
            raise ValueError("T3 requires a valid primary instanceId")
        for name in ("pairUpstream", "relayUpstream"):
            validate_upstream(t3[name])
        if any(not isinstance(t3.get(k), str) or not 32 <= len(t3[k]) <= 256 for k in ("pairKey", "internalRegistrationKey")):
            raise ValueError("Missing T3 internal credential")
    names, ids = set(), set()
    for account in config.get("accounts", []):
        encoded = account["passwordHash"]
        if (
            not re.fullmatch(r"[A-Za-z0-9_.@-]{1,80}", account["username"])
            or account["username"] in names
            or account["accountId"] in ids
            or account["instanceId"] not in config["instances"]
        ):
            raise ValueError("Invalid account mapping")
        if not re.fullmatch(r"scrypt\$16384\$8\$1\$[a-f0-9]{32}\$[a-f0-9]{64}", encoded):
            raise ValueError("Invalid password hash")
        names.add(account["username"])
        ids.add(account["accountId"])


def load_config(path):
    target = Path(path)
    with target.open("r", encoding="utf-8") as stream:
        if os.name != "nt":
            file_stat = os.fstat(stream.fileno())
            check_config_permissions(target.resolve(), file_stat, os.getegid())
        config = json.load(stream)
    validate_config(config)
    return config


def check_config_permissions(path, file_stat, effective_gid):
    mode = stat.S_IMODE(file_stat.st_mode)
    if file_stat.st_uid != 0 or mode not in (0o600, 0o640) or (mode == 0o640 and file_stat.st_gid != effective_gid):
        raise ValueError("Configuration must be root-owned mode 0600 or mode 0640 with the effective service group")
    for parent in Path(path).parents:
        parent_stat = parent.stat()
        if parent_stat.st_uid != 0 or parent_stat.st_mode & 0o022:
            raise ValueError("Configuration ancestors must be root-owned and not group/other writable")


def iso_timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class RateLimit:
    def __init__(self, clock):
        self.clock, self.buckets = clock, {}

    def check(self, kind, key, maximum):
        now = self.clock()
        if len(self.buckets) >= 8192:
            self.buckets = {k: v for k, v in self.buckets.items() if v and v[-1] > now - 60}
            if len(self.buckets) >= 8192:
                raise Reject(429, "rate_limit")
        bucket = self.buckets.setdefault((kind, key), deque())
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= maximum:
            raise Reject(429, "rate_limit")
        bucket.append(now)


class Gateway:
    def __init__(self, config, *, clock=time.time, transport=None, instance_registry=None, manager_caller=None):
        validate_config(config)
        self.config, self.clock, self.transport = config, clock, transport
        self.manager_caller = manager_caller
        self.static_instances = dict(config["instances"])
        self.instances = dict(config["instances"])
        self.hosts = {urlsplit(x["origin"]).netloc: key for key, x in self.instances.items()}
        self.instance_registry = instance_registry
        self.registry_task = None
        self.rate = RateLimit(clock)
        self.lock = asyncio.Lock()
        self.password_slots = asyncio.Semaphore(2)
        self.dummy_hash = make_password_hash("nonexistent-account-placeholder")
        self.clients = {}
        self.task = None

        db_path = Path(config["database"])
        db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            parent_stat = db_path.parent.stat()
            if parent_stat.st_uid != os.geteuid() or stat.S_IMODE(parent_stat.st_mode) != 0o700:
                raise ValueError("Database parent must be private")
            if db_path.exists():
                db_stat = db_path.stat()
                if db_stat.st_uid != os.geteuid() or stat.S_IMODE(db_stat.st_mode) != 0o600 or db_path.is_symlink():
                    raise ValueError("Database must be private and service-owned")
            old_umask = os.umask(0o077)
        try:
            self.db = sqlite3.connect(str(db_path))
        finally:
            if os.name != "nt":
                os.umask(old_umask)
        if os.name != "nt":
            os.chmod(db_path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            PRAGMA foreign_keys=ON;
            PRAGMA journal_mode=DELETE;
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY,account TEXT NOT NULL,instance TEXT NOT NULL,installation TEXT NOT NULL,expires REAL NOT NULL,revoked INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS accesses(hash TEXT PRIMARY KEY,session TEXT NOT NULL REFERENCES sessions(hash),expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS bindings(session TEXT NOT NULL REFERENCES sessions(hash),scope TEXT NOT NULL,installation TEXT NOT NULL,PRIMARY KEY(session,scope));
            CREATE TABLE IF NOT EXISTS owners(instance TEXT NOT NULL,scope TEXT NOT NULL,installation TEXT NOT NULL,account TEXT NOT NULL,PRIMARY KEY(instance,scope,installation));
            CREATE TABLE IF NOT EXISTS inventory_relay_bindings(
                account TEXT NOT NULL, instance TEXT NOT NULL, workbench_installation TEXT NOT NULL,
                scope TEXT NOT NULL CHECK(scope IN ('backend', 'backend:t3')), channel_installation TEXT NOT NULL,
                PRIMARY KEY(account, instance, workbench_installation, scope));
            CREATE TABLE IF NOT EXISTS mobile_bindings(session TEXT NOT NULL REFERENCES sessions(hash),installation TEXT NOT NULL,PRIMARY KEY(session,installation));
            CREATE TABLE IF NOT EXISTS launches(session TEXT NOT NULL REFERENCES sessions(hash),installation TEXT NOT NULL,launch_session TEXT NOT NULL,pending INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(session,installation,launch_session));
            """
        )

        self.account_store = AccountStore(self.db, clock=clock)
        admin_ids = frozenset(config.get("adminAccounts", []))
        self.account_store.seed_from_config(config.get("accounts", []), admin_ids=admin_ids)

        from dual_routes import DualRoutes
        self.dual = DualRoutes(self, Reject, digest, PUBLIC_UI_SHELLS)
        from server_status import ServerStatusSampler
        from server_status_routes import ServerStatusRoutes
        from proxy_protection_status import ProxyProtectionMonitor
        self.status_sampler = ServerStatusSampler.from_env()
        self.proxy_monitor = ProxyProtectionMonitor.from_env()
        self.status_routes = ServerStatusRoutes(self, self.status_sampler, Reject, self.proxy_monitor)
        from account_profile import AccountProfiles
        self.account_profiles = AccountProfiles(self, Reject)
        self.account_routes = AccountRoutes(self, Reject)

    def peer(self, request, *, mobile=False):
        try:
            if not ipaddress.ip_address(request.remote).is_loopback:
                raise ValueError()
        except (ValueError, TypeError):
            raise Reject()
        if len(request.headers.getall("Host", [])) != 1 or request.host not in self.hosts:
            raise Reject(403, "untrusted_host")
        instance_id = self.hosts[request.host]
        origins = request.headers.getall("Origin", [])
        if len(origins) > 1 or origins and origins[0] != self.instances[instance_id]["origin"] and not (mobile and origins[0] in ("", "null")):
            raise Reject(403, "untrusted_origin")
        ips = request.headers.getall("X-Orca-Client-IP", [])
        if len(ips) > 1:
            raise Reject(400, "invalid_client_ip")
        try:
            client_ip = str(ipaddress.ip_address(ips[0])) if ips else request.remote
        except ValueError:
            raise Reject(400, "invalid_client_ip") from None
        return instance_id, client_ip

    def resolve_credential(self, request, value, *, installation=None, pc=False, device_token=None):
        candidates = [(key, item) for key, item in self.instances.items() if urlsplit(item["origin"]).netloc == request.host]
        matches = []
        for key, item in candidates:
            row = self.access(value, key)
            if row is not None:
                matches.append((key, row))
            elif installation is not None:
                legacy = self.legacy_register(item, value, installation, device_token) if pc else self.legacy_invite(item, value, installation)
                if legacy:
                    matches.append((key, None))
        if len(matches) != 1:
            raise Reject()
        return matches[0]

    def t3_config(self, instance_id):
        instance = self.instances[instance_id]
        if instance.get("kind") == "t3":
            return instance
        personal = self.config.get("t3") or {}
        return personal if personal.get("instanceId") == instance_id else None

    async def body(self, request):
        try:
            raw = await request.read()
            if len(raw) > MAX_BODY:
                raise Reject(413, "body_too_large")
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except web.HTTPRequestEntityTooLarge:
            raise Reject(413, "body_too_large") from None
        except (ValueError, UnicodeError):
            raise Reject(400, "invalid_request") from None

    def session(self, value, installation):
        if not isinstance(value, str) or not 32 <= len(value) <= 256:
            raise Reject()
        row = self.db.execute("SELECT * FROM sessions WHERE hash=?", (digest(value),)).fetchone()
        account = self.account_store.get_by_id(row["account"]) if row else None
        if (
            row is None
            or row["revoked"]
            or row["expires"] <= self.clock()
            or row["installation"] != installation
            or not account
            or not account["enabled"]
            or account["instanceId"] != row["instance"]
            or row["instance"] not in self.instances
        ):
            raise Reject()
        return row

    def access(self, value, instance_id):
        if not isinstance(value, str) or not 32 <= len(value) <= 256:
            return None
        row = self.db.execute(
            "SELECT s.*,a.expires access_expires FROM accesses a JOIN sessions s ON s.hash=a.session WHERE a.hash=?",
            (digest(value),),
        ).fetchone()
        account = self.account_store.get_by_id(row["account"]) if row else None
        if (
            not row
            or row["instance"] != instance_id
            or row["revoked"]
            or min(row["expires"], row["access_expires"]) <= self.clock()
            or not account
            or not account["enabled"]
            or account["instanceId"] != instance_id
            or instance_id not in self.instances
        ):
            return None
        return row

    def bind(self, session, scope, installation):
        if scope in ("mobile", "t3:mobile"):
            owner = self.db.execute(
                "SELECT account FROM owners WHERE instance=? AND scope=? AND installation=?",
                (session["instance"], scope, installation),
            ).fetchone()
            if owner and owner["account"] != session["account"]:
                raise Reject(403, "installation_mismatch")
            bound = self.db.execute(
                "SELECT 1 FROM mobile_bindings WHERE session=? AND installation=?",
                (session["hash"], installation),
            ).fetchone()
            count = self.db.execute("SELECT COUNT(*) FROM mobile_bindings WHERE session=?", (session["hash"],)).fetchone()[0]
            if not bound and count >= 64:
                raise Reject(429, "mobile_limit")
            self.db.execute("INSERT OR IGNORE INTO mobile_bindings VALUES(?,?)", (session["hash"], installation))
            self.db.execute("INSERT OR IGNORE INTO owners VALUES(?,?,?,?)", (session["instance"], scope, installation, session["account"]))
            self.db.commit()
            return
        bound = self.db.execute("SELECT installation FROM bindings WHERE session=? AND scope=?", (session["hash"], scope)).fetchone()
        owner = self.db.execute(
            "SELECT account FROM owners WHERE instance=? AND scope=? AND installation=?",
            (session["instance"], scope, installation),
        ).fetchone()
        if bound and bound["installation"] != installation or owner and owner["account"] != session["account"]:
            raise Reject(403, "installation_mismatch")
        self.db.execute("INSERT OR IGNORE INTO bindings VALUES(?,?,?)", (session["hash"], scope, installation))
        self.db.execute("INSERT OR IGNORE INTO owners VALUES(?,?,?,?)", (session["instance"], scope, installation, session["account"]))
        self.db.commit()

    def envelope(self, row, raw_session):
        account = self.account_store.get_by_id(row["account"])
        instance = self.instances[row["instance"]]
        raw_access = secrets.token_urlsafe(48)
        expires = min(self.clock() + ACCESS_TTL, row["expires"])
        self.db.execute("DELETE FROM accesses WHERE expires<=?", (self.clock(),))
        self.db.execute("INSERT INTO accesses VALUES(?,?,?)", (digest(raw_access), row["hash"], expires))
        self.db.commit()
        result = {
            "ok": True,
            "sessionToken": raw_session,
            "expiresAt": iso_timestamp(row["expires"]),
            "profile": {
                "accountId": account["accountId"],
                "username": account["username"],
                "role": account["role"],
                "displayName": self.account_profiles.display_name(account["accountId"]),
                "instanceId": row["instance"],
                "origin": instance["origin"],
                "authInstallationId": row["installation"],
                "legacyDeviceScope": instance.get("legacyDeviceScope", False),
                "legacyBuildId": instance.get("legacyBuildId", ""),
                "accessToken": raw_access,
                "accessExpiresAt": iso_timestamp(expires),
                "workbenches": self.dual.workbenches(row["instance"]),
                "canViewInstanceInventory": self.account_profiles.can_view_inventory(row["account"]),
                "canManageAccounts": self.account_profiles.can_manage_accounts(row["account"]),
                "canCreateIsolatedInstance": self.account_profiles.can_create_isolated(row["account"]),
            },
        }
        return result

    def observe_inventory_relay_bindings(self, row, headers):
        instance = row["instance"]
        if (
            not self.account_profiles.can_view_inventory(row["account"])
            or self.config.get("t3", {}).get("instanceId") != instance
            or not self.instances[instance].get("legacyDeviceScope")
        ):
            return
        observations = {}
        for scope, header in INVENTORY_RELAY_HEADERS.items():
            values = headers.getall(header, [])
            if len(values) == 1 and HASH_RE.fullmatch(values[0]):
                observations[scope] = values[0]
        if not observations or len(observations) != len(set(observations.values())):
            return
        workbench_installation = digest(row["installation"])
        self.db.executemany(
            """
            INSERT INTO inventory_relay_bindings(account, instance, workbench_installation, scope, channel_installation)
            VALUES(?,?,?,?,?) ON CONFLICT(account, instance, workbench_installation, scope)
            DO UPDATE SET channel_installation=excluded.channel_installation
            WHERE channel_installation!=excluded.channel_installation
            """,
            [(row["account"], instance, workbench_installation, scope, hashed) for scope, hashed in observations.items()],
        )

    async def tenant(self, request):
        _, ip = self.peer(request)
        if request.host != urlsplit(self.config["authOrigin"]).netloc:
            raise Reject(403, "untrusted_auth_host")
        data = await self.body(request)
        action = request.match_info["action"]
        if action == "login":
            self.rate.check("login-ip", ip, self.config.get("loginIpPerMinute", 10))
            self.rate.check("login-global", "all", self.config.get("loginGlobalPerMinute", 60))
            if (
                set(data) != {"username", "password", "installationId"}
                or not isinstance(data["username"], str)
                or not isinstance(data["password"], str)
                or len(data["username"]) > 80
                or not 1 <= len(data["password"]) <= 1024
            ):
                raise Reject(400, "invalid_request")
            installation = canonical_uuid(data["installationId"])
            self.rate.check("login-name", digest(data["username"]), self.config.get("loginNamePerMinute", 10))
            account = self.account_store.get_by_username(data["username"])
            encoded = account["passwordHash"] if account else self.dummy_hash
            async with self.password_slots:
                valid = await asyncio.to_thread(password_valid, data["password"], encoded)
            if not valid or not account or not account["enabled"] or account["instanceId"] not in self.instances:
                raise Reject(403, "invalid_credentials")
            async with self.lock:
                if self.db.execute("SELECT COUNT(*) FROM sessions WHERE revoked=0 AND expires>?", (self.clock(),)).fetchone()[0] >= 10000:
                    raise Reject(429, "session_limit")
                raw_session = secrets.token_urlsafe(48)
                self.db.execute(
                    "INSERT INTO sessions(hash,account,instance,installation,expires) VALUES(?,?,?,?,?)",
                    (digest(raw_session), account["accountId"], account["instanceId"], installation, self.clock() + SESSION_TTL),
                )
                self.account_store.record_login(account["accountId"])
                row = self.session(raw_session, installation)
                result = self.envelope(row, raw_session)
            return web.json_response(result)
        if action not in ("session", "logout") or set(data) != {"sessionToken", "installationId"}:
            raise Reject(400, "invalid_request")
        self.rate.check("session-ip", ip, 120)
        installation = canonical_uuid(data["installationId"])
        async with self.lock:
            row = self.session(data["sessionToken"], installation)
            if action == "session":
                self.observe_inventory_relay_bindings(row, request.headers)
                return web.json_response(self.envelope(row, data["sessionToken"]))
            self.db.execute("UPDATE sessions SET revoked=1 WHERE hash=?", (row["hash"],))
            self.db.execute("DELETE FROM accesses WHERE session=?", (row["hash"],))
            self.db.execute("UPDATE launches SET pending=1 WHERE session=?", (row["hash"],))
            self.db.commit()
            try:
                disconnected = await asyncio.wait_for(self.disconnect_pending(row["hash"]), timeout=5)
            except asyncio.TimeoutError:
                disconnected = False
            return web.json_response({"ok": True, "disconnected": disconnected})

    def legacy_invite(self, instance, value, installation):
        legacy = instance.get("legacy", {})
        return (
            isinstance(value, str)
            and 16 <= len(value) <= 2048
            and digest(installation) in legacy.get("knownInstallationHashes", [])
            and any(hmac.compare_digest(digest(value), hashed) for hashed in legacy.get("inviteSha256", []))
        )

    def legacy_register(self, instance, bearer, installation, device_token):
        legacy = instance.get("legacy", {})
        if not isinstance(device_token, str) or not 32 <= len(device_token) <= 256 or not hmac.compare_digest(digest(bearer), legacy.get("registrationKeySha256", "")):
            return False
        try:
            path = Path(legacy["registryPath"])
            if path.stat().st_size > 8 * 1024 * 1024:
                return False
            devices = json.loads(path.read_text(encoding="utf-8"))["devices"]
            return any(
                not x.get("disabled", False)
                and x.get("installation_hash") == digest(installation)
                and hmac.compare_digest(x.get("device_token_hash", ""), digest(device_token))
                for x in devices
            )
        except (OSError, ValueError, TypeError, KeyError):
            return False

    async def proxy(self, request):
        _, ip = self.peer(request)
        self.rate.check("proxy-ip", ip, 300)
        data = await self.body(request)
        installation = canonical_uuid(data.get("installationId"))
        is_t3 = request.path == "/_pc_t3/register"
        is_pc = request.path in ("/_pc/register", "/_pc_t3/register")
        if is_pc:
            if set(data) != {"installationId", "displayName", "deviceToken"}:
                raise Reject(400, "invalid_request")
            auth = request.headers.getall("Authorization", [])
            if len(auth) != 1 or not auth[0].startswith("Bearer ") or len(auth[0]) > 300:
                raise Reject()
            credential, scope = auth[0][7:], "backend"
        else:
            action = request.path.rsplit("/", 1)[1]
            allowed = {"invite", "installationId", "scope", "reset", "sessionId"} if action == "launch" else {"invite", "installationId", "sessionId"}
            if set(data) - allowed or not {"invite", "installationId"} <= set(data) or action != "launch" and set(data) != allowed:
                raise Reject(400, "invalid_request")
            scope = data.get("scope") if action == "launch" else "runtime"
            if scope not in ("runtime", "mobile") or type(data.get("reset", False)) is not bool:
                raise Reject(400, "invalid_request")
            if "sessionId" in data:
                canonical_uuid(data["sessionId"])
            if scope == "mobile" and "sessionId" in data:
                raise Reject(400, "invalid_request")
            credential = data["invite"]
        async with self.lock:
            instance_id, row = self.resolve_credential(request, credential, installation=installation, pc=is_pc, device_token=data.get("deviceToken"))
            instance = self.instances[instance_id]
            isolated_t3 = instance.get("kind") == "t3"
            if isolated_t3 and not is_t3:
                raise Reject()
            if is_t3:
                t3 = self.t3_config(instance_id)
                if row is None or t3 is None:
                    raise Reject()
                instance = dict(instance, relayUpstream=t3["relayUpstream"], internalRegistrationKey=t3["internalRegistrationKey"])
                scope = "backend:t3"
            if row:
                if not is_pc and scope == "runtime" and "sessionId" not in data:
                    raise Reject(400, "session_id_required")
                self.rate.check("access-session", row["hash"], 120)
                if not is_pc and request.path == "/_access/launch":
                    self.rate.check("launch-session", row["hash"], 30)
                self.bind(row, scope, installation)
                outgoing = dict(data)
                headers = {"Authorization": "Bearer " + instance["internalRegistrationKey"]} if is_pc else {}
                if not is_pc:
                    outgoing["invite"] = instance["internalInvite"]
            else:
                legacy = self.legacy_register(instance, credential, installation, data.get("deviceToken")) if is_pc else self.legacy_invite(instance, credential, installation)
                if not legacy:
                    raise Reject()
                outgoing, headers = data, {"Authorization": "Bearer " + credential} if is_pc else {}
            if row and not is_pc and request.path == "/_access/launch" and scope == "runtime" and "sessionId" in data:
                count = self.db.execute("SELECT COUNT(*) FROM launches WHERE session=?", (row["hash"],)).fetchone()[0]
                if count >= 16:
                    raise Reject(429, "launch_limit")
                self.db.execute("INSERT OR IGNORE INTO launches VALUES(?,?,?,0)", (row["hash"], installation, canonical_uuid(data["sessionId"])))
                self.db.commit()
            status, body, content_type = await self.forward(instance, "/_pc/register" if is_t3 else request.path, outgoing, headers)
            if 200 <= status < 300:
                body = self.dual.rewrite_ui_response(instance_id, request.path, body, scope=scope)
                self.dual.remember_response(instance_id, request.path, data, body, isolated_t3=isolated_t3)
            if row and not is_pc and request.path == "/_access/launch" and scope == "runtime" and 200 <= status < 300:
                self.db.execute(
                    "DELETE FROM launches WHERE session=? AND installation=? AND launch_session!=?",
                    (row["hash"], installation, canonical_uuid(data["sessionId"])),
                )
                self.db.commit()
            return web.Response(status=status, body=body, headers={"Content-Type": content_type})

    async def forward(self, instance, path, data, headers):
        if path not in ("/_access/launch", "/_access/heartbeat", "/_access/disconnect", "/_pc/register"):
            raise Reject()
        if self.transport is not None:
            return await self.transport(instance, path, data, headers)
        upstream = instance["relayUpstream" if path == "/_pc/register" else "accessUpstream"]
        client = self.clients.get(upstream)
        if client is None:
            connector = UnixConnector(path=upstream[5:], limit=16) if upstream.startswith("unix:") else TCPConnector(limit=16)
            client = self.clients[upstream] = ClientSession(connector=connector, trust_env=False, timeout=ClientTimeout(total=45, connect=3, sock_read=40))
        url = ("http://localhost" if upstream.startswith("unix:") else upstream.rstrip("/")) + path
        try:
            timeout = ClientTimeout(total=45 if path == "/_access/launch" else 8, connect=3, sock_read=40 if path == "/_access/launch" else 6)
            async with client.post(url, json=data, headers=headers, allow_redirects=False, timeout=timeout) as response:
                if 300 <= response.status < 400:
                    raise Reject(502, "upstream_unavailable")
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE:
                        raise Reject(502, "upstream_unavailable")
                return response.status, body, response.headers.get("Content-Type", "application/json")
        except Reject:
            raise
        except Exception:
            raise Reject(502, "upstream_unavailable") from None

    async def disconnect_pending(self, session_hash=None):
        query = "SELECT l.*,s.instance FROM launches l JOIN sessions s ON s.hash=l.session WHERE l.pending=1"
        rows = self.db.execute(query + (" AND l.session=?" if session_hash else " LIMIT 4"), (session_hash,) if session_hash else ()).fetchall()
        success = True
        for row in rows:
            instance = self.instances.get(row["instance"])
            if not instance or instance.get("kind") == "t3":
                success = False
                continue
            data = {"invite": instance["internalInvite"], "installationId": row["installation"], "sessionId": row["launch_session"]}
            try:
                status, _, _ = await self.forward(instance, "/_access/disconnect", data, {})
                if status not in (200, 409):
                    success = False
                    continue
                self.db.execute(
                    "DELETE FROM launches WHERE session=? AND installation=? AND launch_session=?",
                    (row["session"], row["installation"], row["launch_session"]),
                )
                self.db.commit()
            except Reject:
                success = False
        return success

    async def maintenance(self):
        while True:
            await asyncio.sleep(5)
            async with self.lock:
                self.db.execute("UPDATE launches SET pending=1 WHERE session IN (SELECT hash FROM sessions WHERE revoked=1 OR expires<=?)", (self.clock(),))
                self.db.commit()
                await self.disconnect_pending()

    async def refresh_instances(self):
        if self.instance_registry is None:
            return
        all_records = await asyncio.to_thread(self.instance_registry.read_all)
        shell_host = self.static_instances.get("trial") or self.static_instances.get("primary") or next(iter(self.static_instances.values()))
        # Unregister dynamically loaded instances that were removed from enabled.d
        removed = [key for key in list(self.instances) if key not in self.static_instances and key not in all_records]
        for key in removed:
            inst = self.instances.pop(key, None)
            if inst and inst.get("kind") == "t3":
                netloc = urlsplit(inst["origin"]).netloc
                if self.hosts.get(netloc) == key:
                    self.hosts.pop(netloc, None)
            self.account_store.disable_instance_accounts(key)

        for instance_id, record in all_records.items():
            if instance_id in self.instances:
                continue
            if record.get("version") == 2:
                fields = ("origin", *ISOLATED_T3_SOCKETS, "pairKey", "internalRegistrationKey")
                instance = {field: record[field] for field in fields}
                instance.update(kind="t3", displayName=record["displayName"], legacyDeviceScope=False)
            elif shell_host and self.config.get("sharedOriginRouting"):
                instance = {
                    field: record[field]
                    for field in ("publicUiShell", "accessUpstream", "relayUpstream", "internalInvite", "internalRegistrationKey")
                }
                instance.update(origin=shell_host["origin"], displayName=record["displayName"], legacyDeviceScope=False)
            else:
                continue
            candidate = dict(self.config, instances={**self.instances, instance_id: instance}, accounts=[])
            try:
                validate_config(candidate)
            except (TypeError, ValueError):
                continue
            self.instances[instance_id] = instance
            self.account_store.sync_provisioned_account(instance_id, record["displayName"], record["passwordHash"])
            if instance.get("kind") == "t3":
                self.hosts[urlsplit(instance["origin"]).netloc] = instance_id

    async def watch_instances(self):
        while True:
            await asyncio.sleep(REGISTRY_INTERVAL)
            await self.refresh_instances()

    async def start(self, app):
        self.status_sampler.start()
        self.proxy_monitor.start()
        if self.instance_registry is not None:
            await self.refresh_instances()
            self.registry_task = asyncio.create_task(self.watch_instances())
        self.task = asyncio.create_task(self.maintenance())

    async def close(self, app):
        await asyncio.to_thread(self.status_sampler.stop)
        await asyncio.to_thread(self.proxy_monitor.stop)
        for task in (self.task, self.registry_task):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        for client in self.clients.values():
            await client.close()
        await self.dual.close()
        self.db.close()


@web.middleware
async def safe_errors(request, handler):
    try:
        response = await handler(request)
    except Reject as error:
        response = web.json_response({"ok": False, "error": error.code}, status=error.status)
    except web.HTTPException as error:
        response = web.json_response({"ok": False, "error": "unsupported_request"}, status=error.status)
    except Exception:
        response = web.json_response({"ok": False, "error": "unavailable"}, status=503)
    response.headers.update({"Cache-Control": "no-store", "Pragma": "no-cache", "X-Content-Type-Options": "nosniff"})
    return response


def create_app(config, *, clock=time.time, transport=None, instance_registry=None, manager_caller=None):
    gateway = Gateway(
        config,
        clock=clock,
        transport=transport,
        instance_registry=instance_registry,
        manager_caller=manager_caller,
    )
    app = web.Application(client_max_size=MAX_BODY, middlewares=[safe_errors])
    app[web.AppKey("gateway", Gateway)] = gateway
    app.router.add_post("/_tenant/{action:login|session|logout}", gateway.tenant)
    for path in ("/_access/launch", "/_access/heartbeat", "/_access/disconnect", "/_pc/register", "/_pc_t3/register"):
        app.router.add_post(path, gateway.proxy)
    gateway.dual.add_routes(app)
    gateway.status_routes.add_routes(app)
    gateway.account_profiles.add_routes(app)
    gateway.account_routes.add_routes(app)
    app.on_startup.append(gateway.start)
    app.on_cleanup.append(gateway.close)
    return app


def main():
    parser = argparse.ArgumentParser(description="Cloud Studio authentication & routing gateway")
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    if os.name != "nt" and os.geteuid() == 0:
        raise SystemExit("Run the HTTP gateway under its dedicated unprivileged service identity")
    config = load_config(args.config)
    registry = InstanceRegistry(
        directory=config.get("enabledDir", os.environ.get("CLOUD_STUDIO_ENABLED_DIR", "/etc/cloud-studio/enabled.d")),
    )
    web.run_app(
        create_app(config, instance_registry=registry),
        host=config.get("listenHost", "127.0.0.1"),
        port=config.get("listenPort", 18468),
        access_log=None,
        print=None,
    )


if __name__ == "__main__":
    main()
