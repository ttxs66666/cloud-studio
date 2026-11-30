#!/usr/bin/env python3
"""Build the administrator inventory from local, read-only sources."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from uuid import UUID

from config import CONFIG


@dataclass(frozen=True)
class Instance:
    id: str
    name: str
    kind: str
    isolation: str
    tenant: str
    scope: str
    relay: Path | None
    managed: bool = False

    def public(self, relay_status=None, service_state=None):
        fields = {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "isolation": self.isolation,
            "managed": self.managed,
        }
        if service_state is not None:
            fields["serviceState"] = service_state
        if self.managed:
            fields["relayStatus"] = relay_status
        return fields


CATALOG = CONFIG.catalog_file
ENABLED_ISOLATED = CONFIG.enabled_dir
PROVISIONED_ORCA_SLUG = re.compile(r"i-[a-f0-9]{24}")
MANAGEMENT_GID = CONFIG.gateway_gid
MANAGED_STATE_ROOT = CONFIG.managed_state_root
RELAY_LOCATIONS = {"orca": Path("home/relay"), "t3": Path("home/t3/relay")}
RELAY_SCOPES = {"orca": "backend", "t3": "backend:t3"}
PROVIDERS = frozenset({"claude", "codex", "antigravity"})
GATEWAY_CONFIG = CONFIG.gateway_config
T3_SETTINGS = CONFIG.t3_settings_file
ORCA_DATA = CONFIG.orca_data_dir
MAX_JSON_BYTES = 8 * 1024 * 1024
SHA256_RE = re.compile(r"[0-9a-f]{64}")
PROFILE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
TENANT_ID_RE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")


class SourceError(Exception):
    pass


@dataclass(frozen=True)
class Channel:
    instance: Instance
    device_id: str
    installation: str
    name: str
    online: bool


def digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def canonical_installation(value):
    return digest(str(UUID(value)))


def is_hash(value):
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def fingerprint(value):
    return value if is_hash(value) else canonical_installation(value)


def load_json(path, source):
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            raise SourceError(f"{source}: exceeds the JSON size limit")
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise SourceError(f"{source}: read failed ({type(exc).__name__})") from exc
    if not isinstance(data, dict):
        raise SourceError(f"{source}: expected JSON object")
    return data


def distinct_keys(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate JSON key")
        fields[key] = value
    return fields


def read_anchored_json(path, source, *, catalog=False):
    """Open a fixed local path without following links in any component."""
    path = path.absolute()
    descriptor = None
    try:
        if os.name == "nt":
            # Local development uses Windows; the production collector runs on Linux.
            for item in (*reversed(path.parents), path):
                info = item.lstat()
                if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError("linked path")
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("invalid source")
            descriptor = os.open(path, os.O_RDONLY | os.O_BINARY)
        else:
            directory_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
            parent = os.open(path.anchor, directory_flags)
            try:
                for part in (*path.parts[1:-1], None):
                    if catalog:
                        info = os.fstat(parent)
                        if info.st_uid != 0 or info.st_mode & 0o022:
                            raise ValueError("untrusted catalog directory")
                    if part is not None:
                        child = os.open(part, directory_flags, dir_fd=parent)
                        os.close(parent)
                        parent = child
                descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                     dir_fd=parent)
            finally:
                os.close(parent)
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("invalid source")
            if catalog and (info.st_uid != 0 or stat.S_IMODE(info.st_mode) not in (0o600, 0o640)):
                raise ValueError("untrusted catalog file")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = None
            raw = stream.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            raise ValueError("oversized JSON source")
        return json.loads(raw, object_pairs_hook=distinct_keys)
    except (OSError, ValueError, RecursionError) as exc:
        raise SourceError(f"{source}: read failed ({type(exc).__name__})") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def catalog_label(value):
    return (isinstance(value, str) and 0 < len(value) <= 80 and value == value.strip()
            and value.isprintable() and not any(character in value for character in "@/\\"))


def instance_display_name(value):
    if not isinstance(value, str):
        raise SourceError("instance catalog: invalid display name")
    name = unicodedata.normalize("NFC", value).strip()
    if not name or len(name) > 64 or any(
        unicodedata.category(char).startswith("C") or char in "\u2028\u2029" for char in name
    ):
        raise SourceError("instance catalog: invalid display name")
    return name


def catalog_id(value, limit):
    return isinstance(value, str) and len(value) <= limit and TENANT_ID_RE.fullmatch(value) is not None


def parse_catalog(document, managed_root=MANAGED_STATE_ROOT):
    if (not isinstance(document, dict) or set(document) != {"version", "instances", "agents"}
            or type(document["version"]) is not int or document["version"] != 1
            or not isinstance(document["instances"], list) or not isinstance(document["agents"], list)
            or len(document["instances"]) > 2048 or len(document["agents"]) > 2048):
        raise SourceError("instance catalog: unsupported format")

    instances = {}
    for row in document["instances"]:
        required = {"id", "name", "kind", "isolation", "tenant", "relay"}
        if not isinstance(row, dict) or not required <= set(row) or not set(row) <= (required | {"relayPath"}):
            raise SourceError("instance catalog: invalid instance fields")
        instance_id, name, kind, isolation, tenant, relay_state = (
            row[key] for key in ("id", "name", "kind", "isolation", "tenant", "relay"))
        name = instance_display_name(name)
        if (not catalog_id(tenant, 48) or kind not in ("orca", "t3")
                or instance_id != f"{tenant}-{kind}" or instance_id in instances
                or isolation not in ("isolated", "shared")
                or relay_state not in ("registered", "unconfigured")):
            raise SourceError("instance catalog: invalid or duplicate instance")
        is_managed = bool(PROVISIONED_ORCA_SLUG.fullmatch(tenant))
        custom_relay = row.get("relayPath")
        if isinstance(custom_relay, str) and custom_relay.strip():
            relay = Path(custom_relay.strip()) if relay_state == "registered" else None
        elif is_managed:
            relay = (managed_root / f"orca-tenant-{tenant}" / RELAY_LOCATIONS[kind]
                     if relay_state == "registered" else None)
        else:
            relay = None
        instances[instance_id] = Instance(instance_id, name, kind, isolation, tenant, RELAY_SCOPES[kind],
                                          relay, is_managed)

    agents = []
    agent_ids = set()
    for row in document["agents"]:
        if not isinstance(row, dict) or set(row) != {"id", "name", "provider", "tenant", "instanceIds"}:
            raise SourceError("instance catalog: invalid agent fields")
        agent_id, name, provider, tenant, references = (
            row[key] for key in ("id", "name", "provider", "tenant", "instanceIds"))
        if (not catalog_id(tenant, 48) or not catalog_id(agent_id, 120)
                or not agent_id.startswith(f"{tenant}-") or agent_id in agent_ids
                or not catalog_label(name) or not isinstance(provider, str) or provider not in PROVIDERS
                or not isinstance(references, list) or not 1 <= len(references) <= len(RELAY_SCOPES)
                or any(not isinstance(ref, str) or ref not in instances or instances[ref].tenant != tenant
                       for ref in references)
                or len(references) != len(set(references))):
            raise SourceError("instance catalog: invalid or cross-tenant agent registration")
        agent_ids.add(agent_id)
        agents.append({"id": f"managed-{agent_id}", "name": name, "provider": provider,
                       "instanceIds": references})
    return tuple(instances.values()), agents


def _committed_orca_slugs(slugs, enabled):
    """Observe the gateway commit marker without reading account credentials."""
    if not slugs:
        return set()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(enabled.anchor, flags)
    try:
        for component in enabled.parts[1:]:
            info = os.fstat(directory)
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise SourceError("instance registration: unsafe directory")
            child = os.open(component, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        info = os.fstat(directory)
        if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (0, MANAGEMENT_GID, 0o750):
            raise SourceError("instance registration: unsafe directory")
        committed = set()
        for slug in slugs:
            try:
                marker = os.stat(slug + ".json", dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (stat.S_ISREG(marker.st_mode) and marker.st_nlink == 1
                    and (marker.st_uid, marker.st_gid, stat.S_IMODE(marker.st_mode)) == (0, MANAGEMENT_GID, 0o640)):
                committed.add(slug)
        return committed
    except FileNotFoundError:
        return set()
    finally:
        os.close(directory)


def filter_unpublished_orca(instances, agents, *, enabled=ENABLED_ISOLATED, committed=None):
    """Keep legacy catalog entries and expose new deployments at their commit point."""
    candidates = {
        instance.tenant for instance in instances
        if instance.managed and PROVISIONED_ORCA_SLUG.fullmatch(instance.tenant)
    }
    if committed is None:
        committed = _committed_orca_slugs(candidates, enabled)
    hidden = candidates - committed
    shown = tuple(instance for instance in instances if instance.tenant not in hidden)
    shown_ids = {instance.id for instance in shown}
    agents = [agent for agent in agents if all(ref in shown_ids for ref in agent["instanceIds"])]
    return shown, agents


def open_read_only(database, source):
    # SQLite can create its WAL side files when a reader opens a WAL database
    # in a writable directory. Require existing side files before connecting.
    with database.open("rb") as stream:
        header = stream.read(20)
    if header[18:20] == b"\x02\x02":
        for extension in ("-wal", "-shm"):
            if not database.with_name(database.name + extension).is_file():
                raise SourceError(f"{source}: read-only WAL metadata unavailable")
    return closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2.0))


def relay_rows(instance, filename):
    source = f"{instance.id} {filename}"
    loader = read_anchored_json if instance.managed else load_json
    document = loader(instance.relay / filename, source)
    if not isinstance(document, dict):
        raise SourceError(f"{source}: expected JSON object")
    rows = document.get("devices")
    if document.get("version") != 1 or not isinstance(rows, list):
        raise SourceError(f"{source}: unsupported registry format")
    if any(not isinstance(row, dict) or not isinstance(row.get("device_id"), str)
           or not row["device_id"] for row in rows):
        raise SourceError(f"{source}: invalid device entry")
    if len({row["device_id"] for row in rows}) != len(rows):
        raise SourceError(f"{source}: duplicate device entry")
    return rows


def read_channels(instance):
    # The relay writes state before publishing its registry. Retry if a read
    # coincides with a registration being removed or replaced.
    for attempt in range(3):
        rows = relay_rows(instance, "registry.json")
        state = {row["device_id"]: row for row in relay_rows(instance, "state.json")}
        if all(row["device_id"] in state and
               row.get("epoch") == state[row["device_id"]].get("epoch") for row in rows):
            break
        if attempt < 2:
            time.sleep(0.025)
    else:
        raise SourceError(f"{instance.id}: registry and state disagree")

    channels = []
    for row in rows:
        device_id = row["device_id"]
        installation = state[device_id].get("installation_hash")
        name, online = row.get("display_name"), row.get("online")
        if not is_hash(installation) or not isinstance(name, str) or type(online) is not bool:
            raise SourceError(f"{instance.id}: invalid device metadata")

        # Keep the relay's user-facing name and strip controls before display.
        name = "".join(char for char in name if char.isprintable()).strip()
        channels.append(Channel(instance, device_id, installation, name[:80] or "未命名设备", online))
    return channels


def read_bindings(instances, config):
    source = "gateway bindings"
    document = load_json(config, source)
    database = document.get("database")
    if not isinstance(database, str) or not Path(database).is_absolute():
        raise SourceError(f"{source}: invalid database path")
    by_scope = {(instance.tenant, instance.scope): instance.id for instance in instances}
    results = defaultdict(set)
    try:
        with open_read_only(Path(database), source) as connection:
            connection.execute("BEGIN")
            query = """
                SELECT s.account, s.instance, s.installation, b.scope, b.installation
                FROM bindings AS b JOIN sessions AS s ON s.hash = b.session
                WHERE b.scope IN ('backend', 'backend:t3')
            """
            has_history = connection.execute("""
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'inventory_relay_bindings'
            """).fetchone()
            if has_history:
                query += """
                    UNION ALL
                    SELECT account, instance, workbench_installation, scope, channel_installation
                    FROM inventory_relay_bindings WHERE scope IN ('backend', 'backend:t3')
                """
            for account, tenant, physical, scope, channel in connection.execute(query):
                instance_id = by_scope.get((tenant, scope))
                if instance_id is None:
                    continue
                if not isinstance(account, str) or not account:
                    raise SourceError(f"{source}: invalid account identifier")
                # The gateway stores canonical UUIDs, and the relay stores
                # their SHA-256 digests.
                identity = (tenant, digest(account), fingerprint(physical))
                results[instance_id, fingerprint(channel)].add(identity)
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error) as exc:
        raise SourceError(f"{source}: read failed ({type(exc).__name__})") from exc
    return results


def read_verified_links(path, instances):
    if path is None:
        return {}
    document = load_json(path, "verified links")
    rows = document.get("links")
    if document.get("version") != 1 or not isinstance(rows, list):
        raise SourceError("verified links: unsupported format")
    by_id = {instance.id: instance for instance in instances}
    results = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("instanceId"), str):
            raise SourceError("verified links: invalid entry")
        instance = by_id.get(row["instanceId"])
        channel, account, physical = (row.get(field) for field in
                                      ("channelHash", "accountHash", "workbenchHash"))
        if instance is None or not all(map(is_hash, (channel, account, physical))):
            raise SourceError("verified links: invalid identity")
        key = (instance.id, channel)
        identity = (instance.tenant, account, physical)
        if key in results:
            raise SourceError("verified links: duplicate entry")
        results[key] = identity
    return results


def relay_identity(channel):
    return ("relay", channel.instance.id, channel.installation, channel.device_id)


def group_devices(channels, bindings, verified):
    groups = defaultdict(list)
    stats = Counter(gateway=0, verified=0, unlinked=0, ambiguous=0)
    for channel in channels:
        instance = channel.instance
        key = (instance.id, channel.installation)
        candidates = set(bindings.get(key, ()))
        configured = verified.get(key)
        if configured is not None:
            candidates.add(configured)
        if len(candidates) == 1:
            identity = ("workbench", *next(iter(candidates)))
            source = "gateway" if bindings.get(key) else "verified"
        else:
            # An unproven installation remains local to its relay. Conflicting
            # evidence also cannot merge it with a different workbench.
            identity = relay_identity(channel)
            source = "ambiguous" if candidates else "unlinked"
        stats[source] += 1
        groups[identity].append((channel, source))

    devices = []

    def add_device(identity, members):
        devices.append({
            "id": "device-" + digest(json.dumps(identity, separators=(",", ":")))[:32],
            "name": members[0].name,
            "connections": [{"instanceId": channel.instance.id, "online": channel.online}
                            for channel in members],
        })

    for identity, members in groups.items():
        counts = Counter(channel.instance.id for channel, source in members)
        unique = []
        for channel, source in members:
            if counts[channel.instance.id] == 1:
                unique.append(channel)
            else:
                # One workstation identity can only identify one channel per
                # scope. Retain both actual relay records if it claims two.
                add_device(relay_identity(channel), [channel])
                stats[source] -= 1
                stats["ambiguous"] += 1
        if unique:
            add_device(identity, unique)
    return devices, dict(stats)


def resolved_home(value):
    if not isinstance(value, str) or not value.strip():
        return None
    path = Path(value.strip())
    return path.resolve() if path.is_absolute() else None


def orca_agent_homes(data_dir):
    source = "main Orca profile"
    index = load_json(data_dir / "orca-profile-index.json", source)
    profile_id = index.get("activeProfileId")
    if not isinstance(profile_id, str) or not PROFILE_ID_RE.fullmatch(profile_id):
        raise SourceError(f"{source}: invalid active profile")
    database = data_dir / "profiles" / profile_id / "profile-state.db"
    fields = (
        ("claude", "$.claudeManagedAccounts", "$.managedAuthPath"),
        ("codex", "$.codexManagedAccounts", "$.managedHomePath"),
    )
    homes = {}
    try:
        with open_read_only(database, source) as connection:
            for provider, document, path in fields:
                rows = connection.execute("""
                    SELECT DISTINCT json_extract(accounts.value, ?)
                    FROM profile_state_documents AS settings, json_each(settings.payload, ?) AS accounts
                    WHERE settings.domain = 'settings' AND accounts.type = 'object'
                    ORDER BY accounts.key
                """, (path, document))
                homes[provider] = list(dict.fromkeys(
                    home for (value,) in rows if (home := resolved_home(value)) is not None
                ))
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        raise SourceError(f"{source}: read failed ({type(exc).__name__})") from exc
    return homes


def agent_name(value, default):
    if not isinstance(value, str) or "@" in value:
        return default
    safe = "".join(char for char in value if char.isprintable()).strip()
    return safe[:80] or default


def registered_agents(t3_settings, orca_data, primary_tenant="primary"):
    def agent(account, name, provider, *instances):
        return {"id": account, "name": name, "provider": provider, "instanceIds": list(instances)}

    providers = {}
    if t3_settings is not None and Path(t3_settings).is_file():
        loaded = load_json(t3_settings, "T3 settings").get("providerInstances")
        if isinstance(loaded, dict):
            providers = loaded
    agents = []
    orca_homes = {"claude": [], "codex": []}
    if orca_data is not None and (Path(orca_data) / "orca-profile-index.json").is_file():
        orca_homes = orca_agent_homes(orca_data)
    enabled = [(key, profile) for key, profile in providers.items()
               if isinstance(profile, dict) and profile.get("enabled") is True]
    for provider, driver, label in (("claude", "claudeAgent", "Claude"), ("codex", "codex", "Codex")):
        t3_homes = {}
        for key, profile in enabled:
            config = profile.get("config")
            if profile.get("driver") == driver and isinstance(config, dict):
                home = resolved_home(config.get("homePath"))
                if home is not None:
                    t3_homes[home] = agent_name(profile.get("displayName"), label)
        for number, home in enumerate(orca_homes[provider], 1):
            instances = [f"{primary_tenant}-orca"]
            if home in t3_homes:
                instances.append(f"{primary_tenant}-t3")
            name = label if len(orca_homes[provider]) == 1 else f"{label} 账号 {number}"
            agents.append(agent(f"orca-{provider}-{digest(str(home))[:24]}", name, provider,
                                *instances))
        for home, name in t3_homes.items():
            if home not in orca_homes[provider]:
                agents.append(agent(f"t3-{provider}-{digest(str(home))[:24]}", name, provider,
                                    f"{primary_tenant}-t3"))

    antigravity = [(key, profile) for key, profile in enabled
                   if profile.get("driver") == "antigravity"]
    for number, (key, profile) in enumerate(antigravity, 1):
        label = agent_name(profile.get("displayName"), f"Antigravity 账号 {number}")
        agents.append(agent(f"t3-antigravity-{digest(key)[:24]}", label, "antigravity", f"{primary_tenant}-t3"))

    return agents


def _service_state(instance: Instance) -> str | None:
    if not instance.managed or sys.platform != "linux":
        return None
    try:
        res = subprocess.run(
            ["/usr/bin/systemctl", "--no-pager", "--no-ask-password", "is-active", f"orca-tenant-{instance.tenant}.service"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=4, check=False,
        )
        out = (res.stdout or "").strip()
        return out if out in ("active", "activating", "inactive", "deactivating", "failed") else "inactive"
    except OSError:
        return None


def has_private_claude_login(instance, root=MANAGED_STATE_ROOT):
    """Observe only official CLI file metadata, without opening the credential file."""
    if (os.name != "posix" or not instance.managed
            or not PROVISIONED_ORCA_SLUG.fullmatch(instance.tenant)):
        return False
    import pwd
    from contextlib import ExitStack
    try:
        uid = pwd.getpwnam("orca-" + instance.tenant).pw_uid
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as stack:
            parent = None
            for part in (root.anchor, *root.parts[1:], "orca-tenant-" + instance.tenant, "home", ".claude"):
                parent = os.open(part, flags, dir_fd=parent)
                stack.callback(os.close, parent)
                info = os.fstat(parent)
                if info.st_uid != (uid if part in ("home", ".claude") else 0) or info.st_mode & 0o022:
                    return False
            info = os.stat(".credentials.json", dir_fd=parent, follow_symlinks=False)
            return (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                    and info.st_uid == uid and info.st_gid == uid and info.st_nlink == 1 and info.st_size > 0)
    except (OSError, KeyError):
        return False


def collect(instances, gateway_config, verified_links, t3_settings, orca_data, *, catalog_agents=(), service_state_fn=_service_state):
    bindings = read_bindings(instances, gateway_config)
    verified = read_verified_links(verified_links, instances)
    channels, instance_rows = [], []
    for instance in instances:
        relay_status = "not-configured"
        if instance.relay is not None:
            try:
                channels.extend(read_channels(instance))
                relay_status = "available"
            except SourceError:
                if not instance.managed:
                    raise
                relay_status = "unavailable"
        instance_rows.append(instance.public(relay_status, service_state_fn(instance)))
    devices, stats = group_devices(channels, bindings, verified)
    agents = registered_agents(t3_settings, orca_data) + list(catalog_agents)
    for instance in instances:
        if (has_private_claude_login(instance)
                and not any(row["provider"] == "claude" and instance.id in row["instanceIds"] for row in agents)):
            agents.append({"id": instance.id + "-claude", "provider": "claude", "name": "Claude（已登记登录资料）",
                           "instanceIds": [instance.id]})
    return {
        "updatedAt": time.time_ns() // 1_000_000,
        "instances": instance_rows,
        "agents": agents,
        "devices": devices,
    }, stats


def publish(snapshot, destination):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent,
                                         prefix=".inventory-", delete=False) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o640)
            json.dump(snapshot, stream, ensure_ascii=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--verified-links", type=Path)
    parser.add_argument("--report", action="store_true", help="print anonymized counts")
    args = parser.parse_args()
    try:
        instances, agents = parse_catalog(read_anchored_json(CATALOG, "instance catalog", catalog=True))
        instances, agents = filter_unpublished_orca(instances, agents)
        snapshot, stats = collect(instances, GATEWAY_CONFIG, args.verified_links, T3_SETTINGS,
                                  ORCA_DATA, catalog_agents=agents)
        publish(snapshot, args.output)
    except SourceError as exc:
        print(f"inventory collection failed: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"inventory publication failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    if args.report:
        print(json.dumps({"instances": len(snapshot["instances"]), "agents": len(snapshot["agents"]),
                          "devices": len(snapshot["devices"]), "channelMatches": stats}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
