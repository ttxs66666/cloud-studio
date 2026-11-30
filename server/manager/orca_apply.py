"""Root-only creation of one independent Orca runtime from the installed template."""
from __future__ import annotations

from contextlib import contextmanager, suppress
from functools import partial
from pathlib import Path
import ctypes
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid

if sys.platform == "linux":
    import fcntl
    import grp
    import pwd

from config import CONFIG
from creation_plan import display_name
from inventory_collector import SourceError, parse_catalog

PRIVATE_ROOT = CONFIG.private_root
CATALOG = CONFIG.catalog_file
ENABLED = CONFIG.enabled_dir
UNITS = CONFIG.systemd_units_dir
TEMPLATE_ROOT = CONFIG.orca_template_root
TRIAL_MANIFEST = CONFIG.orca_manifest_file
MANAGEMENT_GID = CONFIG.gateway_gid
INGRESS_GID = CONFIG.ingress_gid
EGRESS_UID = CONFIG.egress_uid
UID_POOL = CONFIG.uid_pool
IMAGE_BYTES = CONFIG.volume_bytes
SPARE_BYTES = CONFIG.spare_bytes
TENANT_MEMORY_MAX = CONFIG.memory_limit_bytes
TRIAL_MEMORY_MAX = 5 * 1024 ** 3 // 2
SLUG_RE = re.compile(r"i-[a-f0-9]{24}")
HASH_RE = re.compile(r"scrypt\$16384\$8\$1\$[a-f0-9]{32}\$[a-f0-9]{64}")
OPERATION_RE = re.compile(r"[a-f0-9]{32}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
SOCKET_BRIDGE_SHA256 = "1b31a06b625f9ed9e8cd6e84dc7b74258d90cd5a5b157e48912ca900104093cb"
RUNTIME_FILES = (
    "tenant_init.py", "fixture_probe.py", "broker.py",
    "run-python.py", "orca-mobile.apk",
)
RUNTIME_DIRS = ("relay", "cloud", "python-access", "python-relay", "python-cloud", "bin", "server")
DISABLED_AGENTS = (
    "claude-agent-teams openclaude codex grok copilot opencode2 opencode mimo-code ante trae muse dsh "
    "qoder qoder-cn zcode pi omp prime-agent gemini antigravity aider goose amp kilo kiro crush aug "
    "autohand cline codebuff freebuff command-code continue cursor droid kimi mistral-vibe qwen-code "
    "rovo hermes devin openclaw codebuddy jcode"
).split()
JSON_LIMIT = 8 * 1024 * 1024
ENV = {"PATH": "/usr/sbin:/usr/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
       "SYSTEMD_COLORS": "0", "SYSTEMD_PAGER": "cat"}


class OrcaApplyError(RuntimeError):
    """A sanitized, stable provisioning outcome suitable for the operation record."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _validated(job, password_hash, kind="orca"):
    try:
        name, slug, operation = display_name(job.plan.name), job.slug, job.operation_id
        if (kind not in ("orca", "t3") or job.plan.kind != kind or job.plan.isolation != "isolated"
                or job.plan.shared_agent_ids != () or name != job.plan.name
                or not SLUG_RE.fullmatch(slug) or not OPERATION_RE.fullmatch(operation)
                or not isinstance(password_hash, str) or not HASH_RE.fullmatch(password_hash)):
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise OrcaApplyError("invalid_isolated_plan") from None
    return slug, name, operation


def _command(executable, *args, timeout=25):
    result = subprocess.run(
        [executable, *map(str, args)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, check=False, timeout=timeout, env=ENV, cwd="/",
        text=True, encoding="utf-8",
    )
    if result.returncode:
        raise OrcaApplyError("host_command_failed")
    return result.stdout.strip()


_systemctl = partial(_command, "/usr/bin/systemctl", "--no-pager", "--no-ask-password")


def _lstat(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _trusted_directory(path):
    for parent in (path, *path.parents):
        entry = _lstat(parent)
        if (entry is None or not stat.S_ISDIR(entry.st_mode)
                or entry.st_uid != 0 or entry.st_mode & 0o022):
            raise OrcaApplyError("untrusted_root_directory")


def _directory(path, mode=0o755, uid=0, gid=0):
    entry = _lstat(path)
    if entry is None:
        scratch = Path(tempfile.mkdtemp(prefix=".mkdir-", dir=path.parent))
        try:
            os.chown(scratch, uid, gid, follow_symlinks=False)
            os.chmod(scratch, mode)
            with suppress(FileExistsError):
                _rename_new(scratch, path)
        finally:
            if scratch.exists():
                scratch.rmdir()
        entry = path.lstat()
        _sync_dir(path.parent)
    if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid != uid or entry.st_gid != gid
            or stat.S_IMODE(entry.st_mode) != mode):
        raise OrcaApplyError("directory_conflict")


def _sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _rename_new(source, target):
    """Publish at one new pathname, even if a competing process has reserved it."""
    renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _regular(entry, uid, gid, modes):
    return (stat.S_ISREG(entry.st_mode) and entry.st_uid == uid
            and (gid is None or entry.st_gid == gid) and entry.st_nlink == 1
            and (modes is None and not entry.st_mode & 0o022 or
                 modes is not None and stat.S_IMODE(entry.st_mode) in modes))


@contextmanager
def _read_file(path, *, uid=0, gid=None, modes=None, anchored=False):
    # Read only ordinary files, and pin tenant-mutable directory names via dirfds.
    directory = None
    if anchored:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(path.anchor, flags)
    try:
        if anchored:
            for part in path.parts[1:-1]:
                child = os.open(part, flags, dir_fd=directory)
                os.close(directory)
                directory = child
        fd = os.open(path.name if anchored else path,
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        if directory is not None:
            os.close(directory)
    with os.fdopen(fd, "rb") as handle:
        if not _regular(os.fstat(fd), uid, gid, modes):
            raise OrcaApplyError("untrusted_file")
        yield handle


def _read(path, **kwargs):
    with _read_file(path, **kwargs) as handle:
        data = handle.read(JSON_LIMIT + 1)
    if len(data) > JSON_LIMIT:
        raise OrcaApplyError("oversized_input")
    return data


def _encode(data):
    return (json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def _write(path, data, *, mode, uid=0, gid=0, replace=False):
    if isinstance(data, str):
        data = data.encode()
    if not replace and _lstat(path) is not None:
        if _read(path, uid=uid, gid=gid, modes=(mode,)) != data:
            raise OrcaApplyError("file_conflict")
        return
    fd, scratch = tempfile.mkstemp(prefix=".orca-", dir=path.parent)
    temporary = Path(scratch)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchown(fd, uid, gid)
            os.fchmod(fd, mode)
            handle.write(data)
            handle.flush()
            os.fsync(fd)
        if replace:
            os.replace(temporary, path)
        else:
            _rename_new(temporary, path)
        _sync_dir(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _entry(lookup, value):
    try:
        return lookup(value)
    except KeyError:
        return None


def _reserve_uid():
    reserved = set()
    for directory in PRIVATE_ROOT.iterdir():
        if SLUG_RE.fullmatch(directory.name):
            _trusted_directory(directory)
            record = json.loads(_read(directory / "record.json", gid=0, modes=(0o600,)))
            if type(record.get("uid")) is not int or record["uid"] not in UID_POOL:
                raise OrcaApplyError("invalid_apply_record")
            reserved.add(record["uid"])
    for uid in UID_POOL:
        if uid not in reserved and not _entry(pwd.getpwuid, uid) and not _entry(grp.getgrgid, uid):
            return uid
    raise OrcaApplyError("instance_uid_exhausted")


def _ensure_account(account, uid, home):
    user = _entry(pwd.getpwnam, account)
    group = _entry(grp.getgrnam, account)
    by_uid = _entry(pwd.getpwuid, uid)
    by_gid = _entry(grp.getgrgid, uid)
    if (user != by_uid or group != by_gid
            or group is not None and (group.gr_gid != uid or group.gr_mem)
            or user is not None and (user.pw_uid != uid or user.pw_gid != uid
                                     or user.pw_dir != str(home) or user.pw_shell != "/usr/sbin/nologin"
                                     or os.getgrouplist(account, uid) != [uid])
            or user is not None and group is None):
        raise OrcaApplyError("tenant_account_conflict")
    if group is None:
        _command("/usr/sbin/groupadd", "--system", "--gid", uid, account)
    if user is None:
        _command("/usr/sbin/useradd", "--system", "--uid", uid, "--gid", uid,
                 "--no-create-home", "--no-log-init", "--home-dir", home,
                 "--shell", "/usr/sbin/nologin", account)


def _check_absent(paths):
    if any(_lstat(path) is not None for path in paths):
        raise OrcaApplyError("existing_tenant_resources")


def _read_catalog():
    _trusted_directory(CATALOG.parent)
    document = json.loads(_read(CATALOG, modes=(0o600, 0o640)))
    parse_catalog(document)
    return document


def _catalog_update(slug, name, document, kind="orca"):
    row = {"id": f"{slug}-{kind}", "name": name, "kind": kind, "isolation": "isolated",
           "tenant": slug, "relay": "registered"}
    for existing in document["instances"]:
        if existing["tenant"] == slug:
            if existing != row:
                raise OrcaApplyError("catalog_conflict")
            return False
    if any(display_name(item["name"]).casefold() == name.casefold() for item in document["instances"]):
        raise OrcaApplyError("catalog_name_conflict")
    document["instances"].append(row)
    parse_catalog(document)
    return True


def _record(directory, slug, name, operation, password_hash, paths, kind="orca"):
    record_file = directory / "record.json"
    if _lstat(directory) is None:
        # A fresh operation must not adopt an existing account, service, volume or row.
        _check_absent(paths)
        if (_entry(pwd.getpwnam, f"orca-{slug}") is not None
                or _entry(grp.getgrnam, f"orca-{slug}") is not None):
            raise OrcaApplyError("tenant_account_conflict")
        if not _catalog_update(slug, name, _read_catalog(), kind):
            raise OrcaApplyError("catalog_conflict")
        record = {
            "version": 1, "slug": slug, "name": name, "operation": operation,
            "password_hash": password_hash, "uid": _reserve_uid(), "volume_uuid": str(uuid.uuid4()),
            "machine_id": secrets.token_hex(16), "invite": secrets.token_urlsafe(32),
            "registration_key": secrets.token_urlsafe(32),
        }
        if kind == "t3":
            from t3_ingress import reserve_port
            record.update(kind="t3", public_port=reserve_port(PRIVATE_ROOT))
        scratch = Path(tempfile.mkdtemp(prefix=".reserve-", dir=PRIVATE_ROOT))
        try:
            _write(scratch / "record.json", _encode(record), mode=0o600)
            _rename_new(scratch, directory)
            _sync_dir(PRIVATE_ROOT)
        finally:
            if scratch.exists():
                (scratch / "record.json").unlink(missing_ok=True)
                scratch.rmdir()
    _trusted_directory(directory)
    record = json.loads(_read(record_file, gid=0, modes=(0o600,)))
    if (record.get("version") != 1 or record.get("kind", "orca") != kind
            or record.get("slug") != slug or record.get("name") != name
            or record.get("operation") != operation
            or not secrets.compare_digest(record.get("password_hash", ""), password_hash)
            or type(record.get("uid")) is not int or record["uid"] not in UID_POOL
            or not re.fullmatch(r"[a-f0-9]{32}", record.get("machine_id", ""))
            or not TOKEN_RE.fullmatch(record.get("invite", ""))
            or not TOKEN_RE.fullmatch(record.get("registration_key", ""))
            or record["invite"] == record["registration_key"]
            or str(uuid.UUID(record.get("volume_uuid", ""))) != record["volume_uuid"]):
        raise OrcaApplyError("apply_record_conflict")
    return record


def _verify_image(image, expected_uuid):
    entry = image.lstat()
    if (not _regular(entry, 0, 0, (0o600,)) or entry.st_size != IMAGE_BYTES
            or entry.st_blocks * 512 < IMAGE_BYTES):
        raise OrcaApplyError("untrusted_volume")
    output = _command("/usr/sbin/blkid", "--probe", "--output", "export", image)
    fields = dict(line.split("=", 1) for line in output.splitlines())
    if fields.get("TYPE") != "ext4" or fields.get("UUID") != expected_uuid:
        raise OrcaApplyError("volume_identity_conflict")
    return entry


def _unpublished_image(image, volume_uuid):
    # Only format an open, newly created regular file in this job's private directory.
    pending = image.with_suffix(".unpublished")
    existing = _lstat(pending)
    if existing is not None:
        if not _regular(existing, 0, 0, (0o600, 0o400)):
            raise OrcaApplyError("untrusted_unpublished_volume")
        pending.unlink()
        _sync_dir(image.parent)
    if shutil.disk_usage(image.parent).free < IMAGE_BYTES + SPARE_BYTES:
        raise OrcaApplyError("insufficient_volume_headroom")
    fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
            os.posix_fallocate(fd, 0, IMAGE_BYTES)
            _command("/usr/sbin/mke2fs", "-F", "-q", "-t", "ext4", "-U", volume_uuid,
                     "-E", "nodiscard,lazy_itable_init=0,lazy_journal_init=0", pending, timeout=90)
            os.fsync(fd)
        finally:
            os.close(fd)
        _verify_image(pending, volume_uuid)
        _rename_new(pending, image)
        _sync_dir(image.parent)
    finally:
        pending.unlink(missing_ok=True)


def _mount_unit_name(state):
    result = _command("/usr/bin/systemd-escape", "--path", "--suffix=mount", state)
    expected = str(state).lstrip("/").replace("-", r"\x2d").replace("/", "-") + ".mount"
    if result != expected:
        raise OrcaApplyError("mount_unit_identity_conflict")
    return result


def _mount_content(state, image):
    return (f"[Unit]\nDescription=Orca instance state volume\n\n[Mount]\n"
            f"What={image}\nWhere={state}\nType=ext4\nOptions=loop,nodev,nosuid\nTimeoutSec=35\n")


def _mount_entry(path):
    lines = Path("/proc/self/mountinfo").read_text().splitlines()
    matches = [line.split() for line in lines if line.split()[4] == str(path)]
    if len(matches) > 1:
        raise OrcaApplyError("stacked_volume_mount")
    return matches[0] if matches else None


def _verify_mount(state, image, image_entry):
    mount = _mount_entry(state)
    if mount is None:
        raise OrcaApplyError("volume_not_mounted")
    separator = mount.index("-")
    filesystem, source = mount[separator + 1:separator + 3]
    if (filesystem != "ext4" or mount[3] != "/" or not re.fullmatch(r"/dev/loop[0-9]+", source)
            or not {"rw", "nosuid", "nodev"} <= set(mount[5].split(","))):
        raise OrcaApplyError("unexpected_volume_mount")
    output = _command("/usr/sbin/losetup", "--list", "--noheadings", "--output",
                      "NAME,BACK-INO,BACK-MAJ:MIN,OFFSET,SIZELIMIT,RO", source)
    device = f"{os.major(image_entry.st_dev)}:{os.minor(image_entry.st_dev)}"
    if output.split() != [source, str(image_entry.st_ino), device, "0", "0", "0"]:
        raise OrcaApplyError("unexpected_volume_backing")
    if (Path("/sys/dev/block") / mount[2] / "loop/backing_file").read_text().strip() != str(image):
        raise OrcaApplyError("unexpected_volume_backing")
    _trusted_directory(state)


def _copy_runtime(source, target):
    _trusted_directory(source)
    temporary_root = target.parent
    for name in RUNTIME_FILES:
        _copy_runtime_file(source / name, target / name, temporary_root)
    for name in RUNTIME_DIRS:
        old, new = source / name, target / name
        _trusted_directory(old)
        _directory(new)
        for here, dirs, files in os.walk(old, followlinks=False):
            path = Path(here)
            out = new / path.relative_to(old)
            if not {item.name for item in out.iterdir() if not item.name.startswith(".mkdir-")} <= set(dirs + files):
                raise OrcaApplyError("runtime_copy_conflict")
            for child in dirs:
                _trusted_directory(path / child)
                _directory(out / child)
            for child in files:
                _copy_runtime_file(path / child, out / child, temporary_root)


def _copy_runtime_file(source, destination, temporary_root):
    with _read_file(source) as handle:
        status = os.fstat(handle.fileno())
        mode = 0o755 if status.st_mode & 0o111 else 0o644
        if _lstat(destination) is not None:
            with _read_file(destination, gid=0, modes=(mode,)) as existing:
                if hashlib.file_digest(existing, "sha256").digest() != hashlib.file_digest(handle, "sha256").digest():
                    raise OrcaApplyError("runtime_copy_conflict")
            return
        fd, scratch = tempfile.mkstemp(prefix=".copy-", dir=temporary_root)
        try:
            with os.fdopen(fd, "wb") as dest:
                os.fchmod(fd, mode)
                shutil.copyfileobj(handle, dest, length=1024 * 1024)
                dest.flush()
                os.fsync(fd)
            _rename_new(scratch, destination)
        finally:
            Path(scratch).unlink(missing_ok=True)
        _sync_dir(destination.parent)


def _render_socket_bridge(source, slug):
    previous = b"/run/orca-tenant-trial/ingress/"
    if (not SLUG_RE.fullmatch(slug) or hashlib.sha256(source).hexdigest() != SOCKET_BRIDGE_SHA256
            or source.count(previous) != 1):
        raise OrcaApplyError("unreviewed_socket_bridge_template")
    rendered = source.replace(previous, f"/run/orca-tenant-{slug}/ingress/".encode("ascii"))
    compile(rendered, "socket_bridge.py", "exec")
    return rendered


def _prepare_socket_bridge(runtime, slug, *, staged):
    source = TEMPLATE_ROOT / "runtime"
    _trusted_directory(source)
    rendered = _render_socket_bridge(_read(source / "socket_bridge.py", gid=0, modes=(0o644,)), slug)
    path = runtime / "socket_bridge.py"
    if staged and _lstat(path) is None:
        _write(path, rendered, mode=0o644)
        return
    existing = _read(path, gid=0, modes=(0o644,))
    if existing == rendered:
        return
    if (hashlib.sha256(existing).hexdigest() != SOCKET_BRIDGE_SHA256
            or _lstat(ENABLED / (slug + ".json")) is not None):
        raise OrcaApplyError("socket_bridge_upgrade_conflict")
    # Retried jobs can contain exactly the old copy in the unpublished runtime.
    # Replace only that one file and leave the state volume and other code intact.
    _write(path, rendered, mode=0o644, replace=True)


def _prepare_runtime(template, record):
    program = Path(template.program_root)
    manifest = Path(template.manifest_path)
    runtime = program / "runtime"
    for directory in (program, program / "host", manifest.parent):
        _directory(directory)
    _write(program / "host/launch_tenant.py", template.launcher, mode=0o644)
    _write(manifest, _encode(template.manifest), mode=0o644)
    prepared = runtime / "instance.json"
    if _lstat(prepared) is not None:
        _trusted_directory(runtime)
        _write(prepared, _encode(template.instance), mode=0o644)
        _prepare_socket_bridge(runtime, record["slug"], staged=False)
        return True
    pending = program / "runtime-preparing"
    _directory(pending)
    _copy_runtime(TEMPLATE_ROOT / "runtime", pending)
    _prepare_socket_bridge(pending, record["slug"], staged=True)
    _directory(pending / "etc")
    for name, data in template.etc_files.items():
        _write(pending / "etc" / name, data, mode=0o644)
    _write(pending / "etc/machine-id", record["machine_id"] + "\n", mode=0o644)
    # This optional diagnostics description is boot-relative, while the volume and account are durable.
    expectations = {"uid": record["uid"], "host_ns": {
        name: os.readlink(f"/proc/1/ns/{name}") for name in ("mnt", "pid", "net", "ipc", "uts")
    }}
    _write(pending / "probe-expectations.json", _encode(expectations), mode=0o644, replace=True)
    _write(pending / "instance.json", _encode(template.instance), mode=0o644)
    _check_absent((runtime,))
    _rename_new(pending, runtime)
    _sync_dir(program)
    return False


def _prepare_state(template, state, record, prepare_credentials, directory):
    marker = directory / "state-seeded"
    if _lstat(marker) is not None:
        _write(marker, b"1\n", mode=0o600)
        return
    uid = record["uid"]
    for name in ("home", "data", "workspace"):
        _directory(state / name, 0o700, uid, uid)
    home = state / "home"
    for name in ("access", "relay", ".claude"):
        _directory(home / name, 0o700, uid, uid)
    initial = prepare_credentials(record["slug"], record["invite"], record["registration_key"])
    for name, content in initial.items():
        _write(home / name, content, mode=0o600, uid=uid, gid=uid)
    _write(home / "access/broker.json", _encode(template.broker_config), mode=0o600, uid=uid, gid=uid)
    _write(marker, b"1\n", mode=0o600)


def _install_unit(name, contents):
    target = UNITS / name
    for root in (UNITS, Path("/run/systemd/system"), Path("/usr/lib/systemd/system")):
        _check_absent((root / (name + ".d"),))
        if root != UNITS:
            _check_absent((root / name,))
    _write(target, contents, mode=0o644)
def _loaded_unit(name):
    lines = _systemctl("show", "-p", "FragmentPath", "-p", "DropInPaths", "-p", "LoadState", name)
    fields = dict(line.split("=", 1) for line in lines.splitlines() if "=" in line)
    if fields != {"LoadState": "loaded", "FragmentPath": str(UNITS / name), "DropInPaths": ""}:
        raise OrcaApplyError("systemd_unit_conflict")


def _service_active(unit):
    return _systemctl("is-active", unit) == "active"


def _socket_kind(path, uid, gid):
    entry = path.lstat()
    if (not stat.S_ISSOCK(entry.st_mode) or (entry.st_uid, entry.st_gid) != (uid, gid)
            or stat.S_IMODE(entry.st_mode) != 0o660):
        raise OrcaApplyError("unexpected_socket_identity")


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=3)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def _http(sock, endpoint, *, payload=None, headers=None):
    conn = _UnixHTTP(sock)
    try:
        request_headers = headers or {}
        body = None
        if payload is not None:
            body = _encode(payload)
            request_headers = {"Content-Type": "application/json", **request_headers}
        conn.request("GET" if payload is None else "POST", endpoint, body, request_headers)
        response = conn.getresponse()
        data = response.read(128 * 1024 + 1)
        return response.status, response.getheader("Content-Type", ""), data
    finally:
        conn.close()


def _check_ingress(run, template, uid):
    ingress = run / "ingress"
    access, relay, orca = (ingress / f"{name}.sock" for name in ("access", "relay", "orca"))
    for path in (access, relay, orca):
        _socket_kind(path, 0, INGRESS_GID)
    _socket_kind(run / "egress/proxy.sock", EGRESS_UID, uid)
    base = template.broker_config["public_origin"].removeprefix("https://")
    headers = {"Host": base}
    status, _, content = _http(access, "/_access/health", headers=headers)
    if status != 200 or content != b"ok":
        raise OrcaApplyError("access_health_failed")
    status, _, content = _http(relay, "/_pc/health", headers=headers)
    if status != 200 or json.loads(content).get("ok") is not True:
        raise OrcaApplyError("relay_health_failed")
    status, kind, content = _http(orca, "/", headers=headers)
    if status != 200 or not kind.startswith("text/html") or b"<html" not in content.lower():
        raise OrcaApplyError("orca_ui_unready")


def _check_broker_credentials(run, origin, record):
    ingress = run / "ingress"
    headers = {"Host": origin.removeprefix("https://"), "Origin": origin}
    proof = {"invite": secrets.token_urlsafe(32), "installationId": str(uuid.uuid4()),
             "sessionId": str(uuid.uuid4())}
    access = ingress / "access.sock"
    status, _, body = _http(access, "/_access/heartbeat", payload=proof, headers=headers)
    if status != 403 or json.loads(body).get("error") != "invalid_invite":
        raise OrcaApplyError("access_invite_not_protected")
    proof["invite"] = record["invite"]
    status, _, body = _http(access, "/_access/heartbeat", payload=proof, headers=headers)
    if status != 409 or json.loads(body).get("error") != "stale_session":
        raise OrcaApplyError("access_invite_verifier_failed")
    relay = ingress / "relay.sock"
    unauthorized = {"Authorization": "Bearer " + secrets.token_urlsafe(32)}
    status, _, body = _http(relay, "/_pc/register", payload={}, headers=unauthorized)
    if status != 403 or json.loads(body).get("error") != "Registration authorization rejected":
        raise OrcaApplyError("relay_register_not_protected")
    authorized = {"Authorization": "Bearer " + record["registration_key"]}
    status, _, body = _http(relay, "/_pc/register", payload={}, headers=authorized)
    if status != 403 or json.loads(body).get("error") != "Device details or existing device proof rejected":
        raise OrcaApplyError("relay_registration_verifier_failed")
    status, _, _ = _http(run / "egress/proxy.sock", "/")
    if status != 403:
        raise OrcaApplyError("egress_peer_not_protected")


def _proc_status(path):
    return dict(line.split(":", 1) for line in (path / "status").read_text().splitlines() if ":" in line)


def _check_runtime_identity(unit, uid):
    cgroup = _systemctl("show", unit, "-p", "ControlGroup", "--value")
    if cgroup != f"/system.slice/{unit}":
        raise OrcaApplyError("unexpected_tenant_cgroup")
    limits = Path("/sys/fs/cgroup") / cgroup.lstrip("/")
    cpu = (limits / "cpu.max").read_text().split()
    memory_limits = {str(TENANT_MEMORY_MAX)}
    if unit == "orca-tenant-trial.service" and uid == 1101:
        memory_limits.add(str(TRIAL_MEMORY_MAX))
    if (len(cpu) != 2 or cpu[0] == "max" or int(cpu[0]) != int(cpu[1]) * 2
            or (limits / "memory.max").read_text().strip() not in memory_limits
            or (limits / "pids.max").read_text().strip() != "512"):
        raise OrcaApplyError("unexpected_tenant_limits")
    candidates = []
    for pid in (limits / "cgroup.procs").read_text().split():
        if not re.fullmatch(r"[1-9][0-9]*", pid):
            raise OrcaApplyError("unexpected_cgroup_process")
        path = Path("/proc") / pid
        try:
            fields = _proc_status(path)
            args = (path / "cmdline").read_bytes().split(b"\x00")
            if (fields.get("NSpid", "").split()[-1:] == ["1"]
                    and args[:3] == [b"/usr/bin/python3", b"-I", b"/runtime/tenant_init.py"]):
                candidates.append((path, fields))
        except FileNotFoundError:
            pass
    if len(candidates) != 1:
        raise OrcaApplyError("isolated_init_not_ready")
    path, fields = candidates[0]
    before = (path / "stat").read_text().rsplit(")", 1)[1].split()[19]
    expected = [str(uid)] * 4
    if (fields["Uid"].split() != expected or fields["Gid"].split() != expected
            or fields["Groups"].split() or fields["NoNewPrivs"].strip() != "1"
            or any(int(fields[key], 16) for key in ("CapEff", "CapPrm", "CapInh", "CapAmb"))
            or any((path / map_name).read_text().split() != [str(uid), str(uid), "1"]
                   for map_name in ("uid_map", "gid_map"))):
        raise OrcaApplyError("unexpected_tenant_identity")
    for namespace in ("mnt", "pid", "net", "ipc", "uts", "user"):
        if os.readlink(path / "ns" / namespace) == os.readlink(Path("/proc/1/ns") / namespace):
            raise OrcaApplyError("host_namespace_visible")
    nic = (path / "net/dev").read_text().splitlines()[2:]
    routes = (path / "net/route").read_text().splitlines()[1:]
    if ({line.split(":", 1)[0].strip() for line in nic} != {"lo"}
            or any(line.split()[0] != "lo" for line in routes if line.strip())):
        raise OrcaApplyError("tenant_direct_network")
    if (path / "stat").read_text().rsplit(")", 1)[1].split()[19] != before:
        raise OrcaApplyError("tenant_process_changed")
    return path


def _local_pc_result(raw, status):
    if len(raw) > 1024:
        raise OrcaApplyError("local_pc_readiness_failed")
    try:
        row = json.loads(raw)
    except (ValueError, UnicodeError):
        raise OrcaApplyError("local_pc_readiness_failed") from None
    if status != 0 or not isinstance(row, dict) or row.get("ok") is not True:
        raise OrcaApplyError("local_pc_readiness_failed")
    fields = {"changedProfiles", "toolCount", "deviceCount", "onlineCount"}
    if (set(row) != fields | {"ok"} or any(type(row[key]) is not int for key in fields)
            or row["changedProfiles"] not in (0, 1, 2) or row["toolCount"] != 13
            or not 0 <= row["onlineCount"] <= row["deviceCount"] <= 64):
        raise OrcaApplyError("local_pc_readiness_failed")
    return row


def _configure_local_pc(slug, uid):
    """Use the tenant's Claude CLI and device registry with the tenant's own permissions."""
    if not ((slug == "trial" and uid == 1101) or (SLUG_RE.fullmatch(slug) and uid in UID_POOL)):
        raise OrcaApplyError("unexpected_tenant_identity")
    unit = f"orca-tenant-{slug}.service"
    proc = _check_runtime_identity(unit, uid)
    home = Path("/var/lib") / f"orca-tenant-{slug}" / "home"
    source = _read(Path(__file__).resolve().with_name("isolated_pc_tools.py"), uid=0, gid=0, modes=(0o644,))
    fd = os.open(proc, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        anchor = Path(f"/proc/{os.getpid()}/fd/{fd}")
        if ((anchor / "cgroup").read_text().strip() != f"0::/system.slice/{unit}"
                or (anchor / "uid_map").read_text().split() != [str(uid), str(uid), "1"]):
            raise OrcaApplyError("unexpected_tenant_identity")
        # Pin the target namespaces and filesystem before starting any tenant code.
        for part in (Path("."), Path("relay")):
            host = (home / part).lstat()
            guest = (anchor / "root/home/orca" / part).lstat()
            if (not stat.S_ISDIR(host.st_mode) or (host.st_uid, host.st_gid) != (uid, uid)
                    or not os.path.samestat(host, guest)):
                raise OrcaApplyError("local_pc_scope_mismatch")
        namespaces = {"user": "user", "mount": "mnt", "pid": "pid", "ipc": "ipc", "uts": "uts", "net": "net"}
        command = ["/usr/bin/setpriv", "--clear-groups", "--no-new-privs",
                   "/usr/bin/nsenter", "--target", proc.name, "--join-cgroup",
                   *(f"--{option}={anchor}/ns/{name}" for option, name in namespaces.items()),
                   f"--root={anchor}/root", "--wdns=/workspace", f"--setgid={uid}", f"--setuid={uid}",
                   "--", "/usr/bin/python3", "-I", "-B", "-c", source.decode("utf-8"), str(uid)]
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env={**ENV, "HOME": "/home/orca"}, cwd="/", start_new_session=True) as process:
            try:
                raw, _ = process.communicate(timeout=135)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise OrcaApplyError("local_pc_readiness_timeout") from None
            return _local_pc_result(raw, process.returncode)
    finally:
        os.close(fd)


def _wait_ready(run, template, uid):
    unit = f"{template.unit_name}.service"
    until = time.monotonic() + 45
    last = None
    while time.monotonic() < until:
        try:
            if not _service_active(unit):
                raise OrcaApplyError("tenant_service_not_active")
            _check_ingress(run, template, uid)
            _check_runtime_identity(unit, uid)
            return
        except OrcaApplyError as ex:
            last = ex
        except (ValueError, OSError, http.client.HTTPException):
            last = OrcaApplyError("instance_socket_unready")
        time.sleep(1)
    raise last or OrcaApplyError("instance_readiness_timeout")


def _assert_empty_relays(state, uid):
    for name in ("registry.json", "state.json"):
        path = state / "home/relay" / name
        document = json.loads(_read(path, uid=uid, gid=uid, anchored=True))
        if document != {"version": 1, "devices": []}:
            raise OrcaApplyError("existing_device_registration")


def _runtime_rpc(path, uid, token, method, params):
    request_id = uuid.uuid4().hex
    request = {"id": request_id, "authToken": token, "method": method, "params": params}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(10)
        conn.connect(str(path))
        size = struct.calcsize("3i")
        _, peer_uid, peer_gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
        if (peer_uid, peer_gid) != (uid, uid):
            raise OrcaApplyError("orca_rpc_peer_conflict")
        conn.sendall(json.dumps(request).encode() + b"\n")
        with conn.makefile("rb") as response:
            budget = 4 * 1024 * 1024
            while budget > 0:
                line = response.readline(budget + 1)
                if not line or not line.endswith(b"\n") or len(line) > budget:
                    break
                budget -= len(line)
                result = json.loads(line)
                if result.get("id") == request_id:
                    if result.get("ok") is True:
                        return result.get("result")
                    break
    raise OrcaApplyError("orca_settings_rpc_failed")


def _configure_official_claude(state, uid):
    """Use the same official settings RPC as the verified instance bootstrap."""
    data = state / "data"
    runtime = json.loads(_read(data / "orca-runtime.json", uid=uid, gid=uid, modes=(0o600,), anchored=True))
    transports = [item.get("endpoint") for item in runtime.get("transports", ()) if item.get("kind") == "unix"]
    token = runtime.get("authToken")
    if (len(transports) != 1 or not isinstance(transports[0], str)
            or not re.fullmatch(r"/data/o-[a-zA-Z0-9_-]{1,48}\.sock", transports[0])
            or not isinstance(token, str) or not 16 <= len(token) <= 1024):
        raise OrcaApplyError("invalid_orca_rpc_endpoint")
    path = data / transports[0].rsplit("/", 1)[1]
    entry = path.lstat()
    if (not stat.S_ISSOCK(entry.st_mode) or (entry.st_uid, entry.st_gid) != (uid, uid)
            or stat.S_IMODE(entry.st_mode) != 0o600):
        raise OrcaApplyError("invalid_orca_rpc_endpoint")
    expected = {"defaultTuiAgent": "claude", "disabledTuiAgents": DISABLED_AGENTS}
    current = _runtime_rpc(path, uid, token, "settings.get", {})["settings"]
    if any(current.get(key) != value for key, value in expected.items()):
        _runtime_rpc(path, uid, token, "settings.update", expected)
    current = _runtime_rpc(path, uid, token, "settings.get", {})["settings"]
    if (current.get("defaultTuiAgent") != "claude"
            or set(current.get("disabledTuiAgents", ())) != set(DISABLED_AGENTS)):
        raise OrcaApplyError("claude_settings_unverified")


def _gateway_record(template, record):
    key = "pairKey" if record.get("kind") == "t3" else "internalInvite"
    return {**template.gateway_fields, "displayName": record["name"],
            "passwordHash": record["password_hash"], key: record["invite"],
            "internalRegistrationKey": record["registration_key"]}


def _check_host_ready(image_reserved, kind="orca"):
    from preflight import isolated_orca_review, read_state

    review = isolated_orca_review(read_state(kind=kind))
    checks = review["existingTemplateChecks"]
    failed = {key for key, result in checks.items() if result is not True}
    if image_reserved:
        failed.discard("diskHeadroom")
    if review["memoryAvailableBytes"] < 2 * 1024 ** 3:
        failed.add("memoryHeadroom")
    if failed:
        raise OrcaApplyError("host_preflight_failed")


def _publish(marker, slug, name, entry, kind="orca"):
    # The inventory hides newly catalogued slugs until this gateway marker exists.
    # Both writes are ordered and durable. Reconciliation completes a catalog-only
    # publication on retry without replacing another job's registration.
    doc = _read_catalog()
    if _catalog_update(slug, name, doc, kind):
        previous = CATALOG.lstat()
        _write(CATALOG, _encode(doc), mode=stat.S_IMODE(previous.st_mode),
               gid=previous.st_gid, replace=True)
    _write(marker, _encode(entry), mode=0o640, gid=MANAGEMENT_GID)


def _apply(slug, name, operation, password_hash, kind="orca"):
    from isolated_template import initial_credentials, render_isolated_template
    if kind == "t3":
        import t3_runtime
        import t3_ingress

    stem = f"orca-tenant-{slug}"
    state = Path("/var/lib") / stem
    program = Path("/opt") / stem
    run = Path("/run") / stem
    manifest_dir = Path("/etc") / stem
    directory = PRIVATE_ROOT / slug
    image = directory / "volume.ext4"
    marker = ENABLED / (slug + ".json")
    mount_name = _mount_unit_name(state)
    service = f"{stem}.service"
    unit_names = (f"{stem}.socket", service, f"{stem}-egress.socket", f"{stem}-egress.service", mount_name)
    wanted = UNITS / "multi-user.target.wants" / service
    paths = (state, program, run, manifest_dir, marker, wanted, *(UNITS / name for name in unit_names))
    for p in (state.parent, program.parent, run.parent, manifest_dir.parent, UNITS, ENABLED):
        _trusted_directory(p)
    if _lstat(wanted.parent) is not None:
        _trusted_directory(wanted.parent)
    enabled_info = ENABLED.lstat()
    if enabled_info.st_gid != MANAGEMENT_GID or stat.S_IMODE(enabled_info.st_mode) != 0o750:
        raise OrcaApplyError("untrusted_enable_directory")
    record = _record(directory, slug, name, operation, password_hash, paths, kind)
    uid = record["uid"]
    launcher = TEMPLATE_ROOT / "host/launch_tenant.py"
    _trusted_directory(launcher.parent)
    _trusted_directory(TRIAL_MANIFEST.parent)
    inputs = (slug, uid, uid, json.loads(_read(TRIAL_MANIFEST)), _read(launcher))
    if kind == "t3":
        template = t3_runtime.render_isolated_t3_template(*inputs, public_port=record["public_port"])
    else:
        template = render_isolated_template(*inputs)
    entry = _gateway_record(template, record)
    if _lstat(marker) is not None:
        # Previous commit may have succeeded before the worker persisted completion.
        if (_read(marker, gid=MANAGEMENT_GID, modes=(0o640,)) != _encode(entry)
                or _catalog_update(slug, name, _read_catalog(), kind)):
            raise OrcaApplyError("publication_conflict")
        return
    stage = "host_preflight"
    try:
        image_reserved = _lstat(image) is not None
        _check_host_ready(image_reserved, kind)
        stage = "tenant_account"
        _ensure_account(template.account_name, uid, state / "home")
        stage = "volume_prepare"
        if not image_reserved:
            _unpublished_image(image, record["volume_uuid"])
        image_info = _verify_image(image, record["volume_uuid"])
        if not _mount_entry(state):
            _directory(state)
            if any(state.iterdir()):
                raise OrcaApplyError("nonempty_state_mountpoint")
        else:
            _verify_mount(state, image, image_info)
        stage = "runtime_prepare"
        if kind == "t3":
            resumed_runtime = t3_runtime.prepare_t3_runtime(template, record)
        else:
            resumed_runtime = _prepare_runtime(template, record)
        for path in (run, run / "ingress", run / "egress"):
            _directory(path)
        stage = "unit_install"
        _install_unit(mount_name, _mount_content(state, image))
        for unit, contents in template.units.items():
            _install_unit(unit, contents)
        _systemctl("daemon-reload")
        for unit in unit_names:
            _loaded_unit(unit)
        stage = "volume_mount"
        _systemctl("start", mount_name, timeout=45)
        _verify_mount(state, image, image_info)
        stage = "state_seed"
        if kind == "t3":
            t3_runtime.prepare_t3_state(template, state, record, directory)
        else:
            _prepare_state(template, state, record, initial_credentials, directory)
        stage = "runtime_start"
        _systemctl("reset-failed", service)
        _systemctl("restart" if resumed_runtime else "start", service, timeout=55)
        stage = "runtime_verify"
        if kind == "t3":
            t3_runtime.check_t3_ingress(run, template, uid, record)
            stage = "t3_https"
            t3_ingress.activate(record)
        else:
            _wait_ready(run, template, uid)
            _check_broker_credentials(run, template.broker_config["public_origin"], record)
            _assert_empty_relays(state, uid)
            _configure_official_claude(state, uid)
            stage = "local_pc_tools"
            if _configure_local_pc(slug, uid)["deviceCount"] != 0:
                raise OrcaApplyError("unexpected_initial_devices")
        _verify_mount(state, image, image_info)
        stage = "boot_enable"
        link = _lstat(wanted)
        if link is not None and (not stat.S_ISLNK(link.st_mode) or wanted.readlink() != UNITS / service):
            raise OrcaApplyError("unexpected_boot_enable_link")
        _systemctl("enable", service)
        linked = wanted.lstat()
        if not stat.S_ISLNK(linked.st_mode) or wanted.readlink() != UNITS / service:
            raise OrcaApplyError("tenant_boot_enable_failed")
        _sync_dir(wanted.parent)
        stage = "publish"
        _publish(marker, slug, name, entry, kind)
    except (OrcaApplyError, OSError, SourceError, ValueError, subprocess.SubprocessError, http.client.HTTPException) as error:
        code = error.code if isinstance(error, OrcaApplyError) else f"{stage}_failed"
        with suppress(OSError, OrcaApplyError):
            _write(directory / "last-failure.json", _encode({"stage": stage, "code": code}), mode=0o600,
                   replace=True)
        raise OrcaApplyError(code) from None


def apply_isolated_orca(job, password_hash: str) -> None:
    """Compatibility entry point for previously queued Orca work."""
    _validated(job, password_hash)
    apply_isolated_instance(job, password_hash)


def apply_isolated_instance(job, password_hash: str) -> None:
    """Apply the fixed engine persisted with this request, including after a retry."""
    kind = job.plan.kind
    slug, name, operation = _validated(job, password_hash, kind)
    if sys.platform != "linux" or os.geteuid() != 0:
        raise OrcaApplyError("host_root_required")
    try:
        _trusted_directory(PRIVATE_ROOT.parent)
        _directory(PRIVATE_ROOT, 0o700)
        lock_path = PRIVATE_ROOT / "apply.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
        try:
            if not _regular(os.fstat(fd), 0, 0, (0o600,)):
                raise OrcaApplyError("untrusted_apply_lock")
            fcntl.flock(fd, fcntl.LOCK_EX)
            _apply(slug, name, operation, password_hash, kind)
        finally:
            os.close(fd)
    except (OSError, SourceError, ValueError, subprocess.SubprocessError):
        raise OrcaApplyError("host_apply_failed") from None
