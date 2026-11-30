"""Render the reviewed isolated Orca runtime without filesystem or process I/O.

The caller supplies a server-reserved slug, an unused dedicated Linux UID/GID,
and the trusted deployed trial manifest and launcher bytes. The result is a
configuration candidate. A separate privileged installer must prepare and check
each prerequisite before verifying the isolated runtime and registering its
authenticated gateway route. This module never installs or activates anything.
"""

from dataclasses import dataclass
import hashlib
import json
import re

from config import CONFIG

_SLUG = re.compile(r"i-[a-f0-9]{24}")
_SECRET = re.compile(r"[A-Za-z0-9_-]{43,128}")
_LAUNCHER_SHA256 = "b620c2ac1ac5bf7632bd8afb9df182b6f0a8b124fff24c8fbe3a17b867111235"
_INGRESS_GID = CONFIG.ingress_gid
_EGRESS_ID = CONFIG.egress_uid
_SHARED_PROGRAMS = f"{CONFIG.orca_template_root.as_posix()}/programs"
_PUBLIC_ORIGIN = CONFIG.public_origin
_STATE_LEAVES = ("home", "data", "workspace")
_INGRESS_NAMES = ("orca", "relay", "access")

_TRUSTED_MANIFEST_SCOPE = {
    "uid": 1101,
    "gid": 1101,
    "runtime": "/opt/orca-tenant/runtime",
    "app": "/opt/orca-desktop-1.4.268/opt/Orca",
    "claude": f"{_SHARED_PROGRAMS}/claude",
    "home": "/var/lib/orca-tenant-trial/home",
    "data": "/var/lib/orca-tenant-trial/data",
    "workspace": "/var/lib/orca-tenant-trial/workspace",
    "ingress": "/run/orca-tenant-trial/ingress",
    "egress": "/run/orca-tenant-trial/egress",
}
_BINARIES = frozenset((
    "python3 bash dash sh env git curl ls cat head tail grep find sed awk rg sort uniq "
    "wc tee mkdir rmdir rm cp mv touch date sleep printf true false Xvfb xkbcomp dbus-daemon "
    "xdg-open node readlink dirname basename uname stat cut tr which sha256sum tar gzip xargs"
).split())
_BINARY_PATH_OVERRIDES = {
    "awk": "/usr/bin/gawk",
    "cp": "/usr/bin/gnucp",
    "mv": "/usr/bin/gnumv",
    "node": f"{_SHARED_PROGRAMS}/node",
    "python3": "/usr/bin/python3.14",
    "rm": "/usr/bin/gnurm",
    "sh": "/usr/bin/dash",
    "true": "/usr/bin/gnutrue",
    "which": "/usr/bin/which.debianutils",
}
_COREUTILS = frozenset((
    "basename cat cut date dirname env false head ls mkdir printf readlink rmdir sha256sum "
    "sleep sort stat tail tee touch tr uname uniq wc"
).split())
_SYSTEM_DIRS = frozenset({
    "/etc/dbus-1", "/etc/fonts", "/etc/ssl/certs", "/usr/lib", "/usr/lib64",
    "/usr/share/X11", "/usr/share/ca-certificates", "/usr/share/dbus-1", "/usr/share/fontconfig",
    "/usr/share/fonts", "/usr/share/glib-2.0", "/usr/share/locale", "/usr/share/xkeyboard-config-2",
})


@dataclass(frozen=True)
class IsolatedTemplate:
    """Candidate service data. Keys of units/etcs are relative filenames."""

    slug: str
    account_name: str
    unit_name: str
    program_root: str
    state_root: str
    run_root: str
    manifest_path: str
    manifest: dict
    launcher: str
    instance: dict
    units: dict[str, str]
    etc_files: dict[str, str]
    broker_config: dict
    gateway_fields: dict
    startup_requirements: tuple[str, ...]


def _validate_slug(slug):
    if not isinstance(slug, str) or not _SLUG.fullmatch(slug):
        raise ValueError("Expected a server-reserved isolated instance slug")


def _validate_ids(uid, gid):
    # SO_PEERCRED is decoded with signed integers by the reviewed egress broker.
    reserved = {1101, 1102, _EGRESS_ID, 65534, 65535}
    if any(type(value) is not int or not 1000 <= value <= 2**31 - 1 or value in reserved
           for value in (uid, gid)):
        raise ValueError("Expected a dedicated, nonreserved numeric Linux UID and GID")


def _binary_allowed(name, path):
    if name not in _BINARIES or not isinstance(path, str):
        return False
    canonical = _BINARY_PATH_OVERRIDES.get(name, f"/usr/bin/{name}")
    return path == canonical or (name in _COREUTILS and path == f"/usr/lib/cargo/bin/coreutils/{name}")


def _manifest_programs(template):
    if (not isinstance(template, dict)
            or template.keys() != _TRUSTED_MANIFEST_SCOPE.keys() | {"binaries", "system_dirs"}
            or any(template[key] != value for key, value in _TRUSTED_MANIFEST_SCOPE.items())):
        raise ValueError("Manifest is outside the reviewed trial template scope")
    binaries = template["binaries"]
    if (not isinstance(binaries, dict) or not {"python3", "node", "bash", "sh", "Xvfb", "dbus-daemon", "xkbcomp"} <= binaries.keys()
            or not all(_binary_allowed(name, path) for name, path in binaries.items())):
        raise ValueError("Expected the complete approved headless runtime binary mapping")
    directories = template["system_dirs"]
    if (not isinstance(directories, list) or not all(isinstance(path, str) for path in directories)
            or len(directories) != len(set(directories)) or not set(directories) <= _SYSTEM_DIRS
            or not {"/usr/lib", "/usr/share/X11", "/etc/ssl/certs", "/usr/share/xkeyboard-config-2"} <= set(directories)):
        raise ValueError("Expected approved system directories for the headless runtime")
    return {"binaries": dict(sorted(binaries.items())), "system_dirs": sorted(directories)}


def _render_launcher(source, manifest_path, scope, unit_name, account_name):
    if not isinstance(source, bytes) or hashlib.sha256(source).hexdigest() != _LAUNCHER_SHA256:
        raise ValueError("Launcher does not match the reviewed host source")
    launcher = source.decode("utf-8")
    replacements = (
        ("MANIFEST = Path('/etc/orca-tenant-trial/manifest.json')",
         f"MANIFEST = Path({manifest_path!r})\nEXPECTED_MANIFEST = {scope!r}"),
        ("'--hostname', 'orca-tenant-trial',", f"'--hostname', {unit_name!r},"),
        ("'USER': 'orca-trial', 'LOGNAME': 'orca-trial',", f"'USER': {account_name!r}, 'LOGNAME': {account_name!r},"),
        ("    config = read_json(MANIFEST)\n    argv = build(config)",
         "    config = read_json(MANIFEST)\n"
         "    if config != EXPECTED_MANIFEST:\n"
         "        raise ValueError('Unexpected isolated instance manifest')\n"
         "    argv = build(config)"),
    )
    for old, new in replacements:
        if launcher.count(old) != 1:
            raise ValueError("Reviewed launcher layout changed")
        launcher = launcher.replace(old, new, 1)
    compile(launcher, "launch_tenant.py", "exec")
    return launcher


def _units(stem, program, state, run, uid, gid):
    ingress = "".join(f"ListenStream={run}/ingress/{name}.sock\n" for name in _INGRESS_NAMES)
    return {
        f"{stem}.service": f"""[Unit]
Description=Isolated Orca instance {stem}
After=network-online.target {stem}.socket {stem}-egress.socket
Requires={stem}.socket {stem}-egress.socket
RequiresMountsFor={state}
ConditionPathIsMountPoint={state}
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=simple
Sockets={stem}.socket
ExecStart=/usr/bin/python3 -I {program}/host/launch_tenant.py
WorkingDirectory=/
UMask=0077
StandardInput=null
StandardOutput=journal
StandardError=journal
NoNewPrivileges=yes
PrivateNetwork=yes
PrivateTmp=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths={state}
ReadOnlyPaths={run}/ingress {run}/egress
# Rootless bwrap needs an unmasked parent procfs to mount its own procfs.
ProtectKernelTunables=no
ProtectKernelModules=yes
ProtectControlGroups=yes
LockPersonality=yes
RestrictRealtime=yes
RestrictNamespaces=mnt pid ipc uts net user
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
CPUQuota=200%
MemoryHigh=1792M
MemoryMax=2G
TasksMax=512
LimitNOFILE=4096
KillMode=control-group
TimeoutStopSec=15
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
""",
        f"{stem}.socket": f"""[Unit]
Description=Private Orca ingress sockets for {stem}

[Socket]
{ingress}SocketUser=root
SocketGroup={_INGRESS_GID}
SocketMode=0660
DirectoryMode=0755
Accept=no
Service={stem}.service
RemoveOnStop=yes
""",
        f"{stem}-egress.socket": f"""[Unit]
Description=Private egress socket for {stem}

[Socket]
ListenStream={run}/egress/proxy.sock
SocketUser={_EGRESS_ID}
SocketGroup={gid}
SocketMode=0660
DirectoryMode=0755
Accept=no
Service={stem}-egress.service
RemoveOnStop=yes
""",
        f"{stem}-egress.service": f"""[Unit]
Description=Restricted egress for {stem}
Requires={stem}-egress.socket
After={stem}-egress.socket

[Service]
Type=simple
User={_EGRESS_ID}
Group={_EGRESS_ID}
ExecStart=/usr/bin/python3.14 /opt/orca-tenant/egress/tenant_egress.py --socket {run}/egress/proxy.sock --policy /etc/orca-whitelist/policy.json --tenant-uid {uid} --tenant-gid {gid}
WorkingDirectory=/opt/orca-tenant/egress
StandardInput=null
UMask=0077
NoNewPrivileges=yes
PrivatePIDs=yes
PrivateTmp=yes
ProtectHome=yes
ProtectSystem=strict
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
CapabilityBoundingSet=
RestrictNamespaces=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
LockPersonality=yes
RestrictRealtime=yes
MemoryMax=256M
TasksMax=96
LimitNOFILE=512
Restart=no
""",
    }


def render_isolated_template(slug, uid, gid, trusted_manifest, trusted_launcher):
    """Produce a deterministic candidate using the verified trial host template."""
    _validate_slug(slug)
    _validate_ids(uid, gid)
    programs = _manifest_programs(trusted_manifest)

    stem = f"orca-tenant-{slug}"
    account = f"orca-{slug}"
    program = f"/opt/{stem}"
    state = f"/var/lib/{stem}"
    run = f"/run/{stem}"
    manifest_path = f"/etc/{stem}/manifest.json"
    manifest = {
        "uid": uid, "gid": gid, "runtime": f"{program}/runtime",
        "app": _TRUSTED_MANIFEST_SCOPE["app"], "claude": _TRUSTED_MANIFEST_SCOPE["claude"],
        **{name: f"{state}/{name}" for name in _STATE_LEAVES},
        "ingress": f"{run}/ingress", "egress": f"{run}/egress", **programs,
    }
    launcher = _render_launcher(trusted_launcher, manifest_path, manifest, stem, account)
    instance = {
        "orca_argv": ["/usr/bin/node", "/runtime/server/orcad/orcad.js", "--port", "17668",
                      "--bind", "0.0.0.0", "--pairing-address", "ws://127.0.0.1:17768",
                      "--refuse-public", "--web-client-root", "/runtime/server/web", "--no-pairing", "--json"],
        "access_argv": ["/usr/bin/python3", "-I", "/runtime/run-python.py", "/runtime/broker.py",
                        "--config", "/home/orca/access/broker.json"],
        "relay_argv": ["/usr/bin/python3", "-I", "/runtime/run-python.py", "/runtime/relay/server.py",
                       "--state-dir", "/home/orca/relay", "serve", "--port", "18348"],
    }
    etc_files = {
        "passwd": f"root:x:0:0:root:/root:/usr/sbin/nologin\n{account}:x:{uid}:{gid}:Isolated Orca:/home/orca:/usr/bin/bash\n",
        "group": f"root:x:0:\n{account}:x:{gid}:\n",
        "hosts": "127.0.0.1 localhost\n::1 localhost\n",
        "nsswitch.conf": "passwd: files\ngroup: files\nhosts: files dns\n",
        "resolv.conf": "# DNS is mediated by the egress broker; no direct resolver.\n",
    }
    broker = {
        "public_origin": _PUBLIC_ORIGIN, "listen_host": "127.0.0.1", "listen_port": 18338,
        "state_path": "/home/orca/access/state.json", "invites_path": "/home/orca/access/invites.json",
        "orca_devices_path": "/data/orca-devices.json", "orca_cli": "/runtime/bin/orca",
        "orca_home": "/home/orca", "orca_user_data": "/data", "upstream": "ws://127.0.0.1:17668",
        "apk_path": "/runtime/orca-mobile.apk", "client_ip_header": "X-Orca-Client-IP", "lease_seconds": 180,
        "watchdog_seconds": 5, "pair_timeout_seconds": 30, "max_devices": 8,
    }
    gateway = {
        "version": 1, "instanceId": slug, "publicUiShell": "trial",
        "accessUpstream": f"unix:{run}/ingress/access.sock", "relayUpstream": f"unix:{run}/ingress/relay.sock",
    }
    requirements = (
        f"Reserve and verify unused Linux user/group {account} and IDs {uid}:{gid}.",
        f"Mount a separately provisioned bounded volume at {state}. Create private tenant-owned home, data and workspace leaves and home/access, home/relay and home/.claude directories, all mode 0700.",
        f"Create root-owned 0755 ingress and egress directories under {run}. The reviewed gateway requires access as group {_INGRESS_GID}.",
        f"Stage the generated launcher and manifest plus the verified, root-owned runtime tree at {program}. Include the pinned Orca server, bridge/init/probe scripts and their packaged dependencies, the generated instance.json and etc files, a fresh etc/machine-id, and host probe expectations.",
        "Verify the shared read-only application and binary paths, rootless bwrap, and the existing egress broker, policy and guard on the Linux host.",
        "Install the fixed broker configuration and fresh invite/registration verifiers as tenant-owned mode 0600. Broker and relay create empty state on first use. Keep the new Claude home empty for its own official login.",
        "Verify namespace, processes, storage, socket access and paired routes in the new instance before registering it with the existing HTTPS gateway. The gateway supplies credentials and reuses the fixed trial public UI shell.",
    )
    return IsolatedTemplate(
        slug=slug, account_name=account, unit_name=stem, program_root=program, state_root=state, run_root=run,
        manifest_path=manifest_path, manifest=manifest, launcher=launcher, instance=instance,
        units=_units(stem, program, state, run, uid, gid), etc_files=etc_files, broker_config=broker,
        gateway_fields=gateway, startup_requirements=requirements,
    )


def initial_credentials(slug, internal_invite, internal_registration_key):
    """Return tenant-home verifier files derived from independent root-only secrets."""
    _validate_slug(slug)
    both = (internal_invite, internal_registration_key)
    if (any(not isinstance(value, str) or not _SECRET.fullmatch(value) for value in both)
            or internal_invite == internal_registration_key):
        raise ValueError("Expected distinct server-generated internal credentials")
    invite, registration = (hashlib.sha256(value.encode("ascii")).hexdigest() for value in both)
    return {
        "access/invites.json": json.dumps({"invites": [{"id": slug, "sha256": invite, "enabled": True}]}, indent=2) + "\n",
        "relay/registration-key.sha256": registration + "\n",
    }
