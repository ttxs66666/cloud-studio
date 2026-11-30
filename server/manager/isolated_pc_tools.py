"""Register and verify local-pc inside one unprivileged isolated Orca tenant."""

from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
import sys
import time

HOME = Path("/home/orca")
CLAUDE_CONFIG = HOME / ".claude"
REGISTRY = HOME / "relay/registry.json"
SELECTIONS = HOME / "local-pc/selections"
TOOL_SCHEMAS = Path("/runtime/cloud/tool-schemas.json")
CLAUDE = "/usr/bin/claude"
MCP_NAME = "local-pc"
MCP_COMMAND = "/usr/bin/python3"
MCP_ARGS = ["-I", "/runtime/run-python.py", "/runtime/cloud/local_mcp.py"]
MCP_ENV = {"ORCA_PC_REGISTRY": str(REGISTRY), "ORCA_PC_SELECTIONS": str(SELECTIONS),
           "ORCA_LOCAL_AGENT": "Claude"}
MCP_SPEC = {"type": "stdio", "command": MCP_COMMAND, "args": MCP_ARGS, "env": MCP_ENV}
CONTROL_ENV = {"HOME": str(HOME), "PATH": "/runtime/bin:/usr/bin", "LANG": "C.UTF-8",
               "LC_ALL": "C.UTF-8", "NO_COLOR": "1", "CI": "1",
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}
ACCEPTABLE_CWDS = (Path("/workspace"), Path("/workspace/projects"))
TOOL_NAMES = frozenset({
    "pc_list_devices", "pc_connect", "pc_end_control", "pc_list_directory",
    "pc_glob", "pc_grep", "pc_read", "pc_edit", "pc_write", "pc_shell",
    "pc_send_to_pc", "pc_fetch_from_pc", "pc_desktop",
})
TOOL_COUNT = len(TOOL_NAMES)
MAX_JSON_BYTES = 8 * 1024 ** 2
MAX_FRAME = 256 * 1024
DEVICE_ID = re.compile(r"[a-f0-9]{32}")
DEVICE_FIELDS = {"device_id", "display_name", "epoch", "online"}
UID_RE = re.compile(r"[0-9]{1,10}")
CONNECTED = re.compile(r"^[ \t]*Status:[ \t]*(?:[✓✔][ \t]*)?Connected[ \t]*\r?$", re.MULTILINE)
MISSING = object()


class AuditError(Exception):
    """An error whose code is safe for output."""


def require(condition, error):
    if not condition:
        raise AuditError(error)


def _no_duplicates(pairs):
    out = {}
    for key, value in pairs:
        require(key not in out, "invalid_json")
        out[key] = value
    return out


def _load(raw):
    return json.loads(raw, object_pairs_hook=_no_duplicates)


def _context(argv):
    require(sys.platform == "linux" and sys.flags.isolated and sys.dont_write_bytecode,
            "invalid_execution_context")
    require(len(argv) == 1 and UID_RE.fullmatch(argv[0]), "invalid_uid")
    uid = int(argv[0])
    require((uid == 1101 or 30000 <= uid < 31000)
            and os.getresuid() == (uid,) * 3 and os.getresgid() == (uid,) * 3
            and not os.getgroups() and os.environ.get("HOME") == str(HOME),
            "invalid_execution_identity")
    cwd = Path.cwd()
    require(cwd in ACCEPTABLE_CWDS and cwd.resolve() == cwd, "invalid_workspace")
    fields = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
    require(fields.get("NoNewPrivs", "").strip() == "1"
            and all(int(fields.get(field, "-1"), 16) == 0
                    for field in ("CapEff", "CapPrm", "CapInh", "CapAmb")), "unexpected_privileges")
    return uid, cwd


@contextmanager
def _pinned_parent(path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path.anchor, flags)
    try:
        for name in path.parts[1:-1]:
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read_json(path, *, uid, optional=False, modes=None):
    try:
        with _pinned_parent(path) as parent:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(fd)
                require(stat.S_ISREG(info.st_mode) and info.st_uid == uid and info.st_nlink == 1
                        and not info.st_mode & 0o022 and info.st_size <= MAX_JSON_BYTES
                        and (modes is None or stat.S_IMODE(info.st_mode) in modes), "unsafe_config_file")
                raw = handle.read(MAX_JSON_BYTES + 1)
        require(len(raw) <= MAX_JSON_BYTES, "invalid_json")
        return _load(raw)
    except FileNotFoundError:
        if optional:
            return MISSING
        raise


def _private_directory(path, uid, *, create=False):
    with _pinned_parent(path) as parent:
        if create:
            with suppress(FileExistsError):
                os.mkdir(path.name, 0o700, dir_fd=parent)
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        mode = stat.S_IMODE(info.st_mode)
        private = mode == 0o700 or (uid == 1101 and path == SELECTIONS.parent
                                   and mode & 0o7700 == 0o700 and not mode & 0o022)
        require(stat.S_ISDIR(info.st_mode) and (info.st_uid, info.st_gid) == (uid, uid)
                and private, "unsafe_state_directory")


def _trusted_runtime_file(path, *, executable=False):
    info = path.lstat()
    # The root-owned bind can appear as the overflow UID under rootless bwrap.
    require(stat.S_ISREG(info.st_mode) and info.st_uid in (0, 65534)
            and not info.st_mode & 0o6022 and info.st_nlink == 1
            and bool(os.statvfs(path).f_flag & os.ST_RDONLY)
            and (not executable or bool(info.st_mode & 0o111)), "untrusted_runtime_file")
    return info.st_uid


def _configuration_paths():
    return ((False, HOME / ".claude.json"), (True, CLAUDE_CONFIG / ".claude.json"))


def _descriptor(value):
    if not isinstance(value, dict):
        return False
    regular = {key: value.get(key) for key in MCP_SPEC}
    return (regular == MCP_SPEC and set(value) <= set(MCP_SPEC) | {"alwaysLoad"}
            and value.get("alwaysLoad", False) is False)


def _entry(container):
    require(isinstance(container, dict), "invalid_claude_config")
    servers = container.get("mcpServers", {})
    require(isinstance(servers, dict), "invalid_claude_config")
    if MCP_NAME not in servers:
        return False
    require(_descriptor(servers[MCP_NAME]), "mcp_registration_conflict")
    return True


def _profile(path, uid, cwd):
    value = _read_json(path, uid=uid, optional=True)
    if value is MISSING:
        return False
    exists = _entry(value)
    projects = value.get("projects", {})
    require(isinstance(projects, dict), "invalid_claude_config")
    for project in (Path("/workspace"), cwd):
        if str(project) in projects:
            _entry(projects[str(project)])
    return exists


def _project_conflicts(uid, cwd):
    # A project/local entry can shadow a user-scoped registration. Inspect its
    # fixed descriptor before letting Claude try to connect to the named server.
    candidates = (Path("/workspace/.mcp.json"),)
    if cwd == Path("/workspace/projects"):
        candidates += (cwd / ".mcp.json",)
    for path in candidates:
        project = _read_json(path, uid=uid, optional=True)
        if project is not MISSING:
            _entry(project)


@contextmanager
def _child(argv, *, env, cwd, interactive):
    process = subprocess.Popen(
        argv, cwd=cwd, env=env, start_new_session=True, close_fds=True,
        stdin=subprocess.PIPE if interactive else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=2)
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()


def _claude(subcommand, *, explicit, cwd):
    env = dict(CONTROL_ENV)
    if explicit:
        env["CLAUDE_CONFIG_DIR"] = str(CLAUDE_CONFIG)
    with _child([CLAUDE, "mcp", *subcommand], env=env, cwd=cwd, interactive=False) as process:
        try:
            output, _ = process.communicate(timeout=25)
        except subprocess.TimeoutExpired:
            raise AuditError("claude_mcp_timeout") from None
        require(process.returncode == 0 and len(output) <= MAX_FRAME, "claude_mcp_failed")
        return output


def _register_profiles(uid, cwd, profiles):
    changed = 0
    for explicit, path, exists in profiles:
        if not exists:
            # Check again after the other profile; add-json must never be used to
            # overwrite a conflicting definition.
            exists = _profile(path, uid, cwd)
        if not exists:
            command = ["add-json", "--scope", "user", MCP_NAME, json.dumps(MCP_SPEC, separators=(",", ":"))]
            _claude(command, explicit=explicit, cwd=cwd)
            require(_profile(path, uid, cwd), "claude_profile_verification_failed")
            changed += 1
    for explicit, path, _ in profiles:
        require(_profile(path, uid, cwd), "claude_profile_verification_failed")
        output = _claude(["get", MCP_NAME], explicit=explicit, cwd=cwd).decode("utf-8")
        require(CONNECTED.search(output) is not None, "claude_mcp_not_connected")
    return changed


class _Mcp:
    def __init__(self, process):
        self.process = process
        self.pending = bytearray()
        self.sequence = 0
        self.selector = selectors.DefaultSelector()

    def __enter__(self):
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        return self

    def __exit__(self, *_):
        self.selector.close()

    def send(self, payload):
        wire = json.dumps({"jsonrpc": "2.0", **payload}, separators=(",", ":")).encode() + b"\n"
        self.process.stdin.write(wire)
        self.process.stdin.flush()

    def request(self, method, params):
        self.sequence += 1
        identifier = self.sequence
        self.send({"id": identifier, "method": method, "params": params})
        deadline = time.monotonic() + 12
        for _ in range(64):
            while b"\n" not in self.pending:
                remaining = deadline - time.monotonic()
                require(remaining > 0 and self.selector.select(remaining), "mcp_protocol_timeout")
                block = os.read(self.process.stdout.fileno(), 8192)
                require(block, "mcp_protocol_closed")
                self.pending.extend(block)
                require(len(self.pending) <= MAX_FRAME, "mcp_protocol_oversize")
            require(time.monotonic() < deadline, "mcp_protocol_timeout")
            line, _, tail = self.pending.partition(b"\n")
            self.pending = tail
            row = _load(line)
            require(isinstance(row, dict) and row.get("jsonrpc") == "2.0", "invalid_mcp_reply")
            if row.get("id") != identifier:
                require("id" not in row, "invalid_mcp_reply")
                continue
            require("error" not in row and isinstance(row.get("result"), dict), "mcp_request_failed")
            return row["result"]
        raise AuditError("mcp_protocol_oversize")


def _registry_rows(uid):
    value = _read_json(REGISTRY, uid=uid, modes=(0o600, 0o640))
    require(isinstance(value, dict) and value.get("version") == 1, "invalid_device_registry")
    return _rows(value.get("devices"))


def _rows(items, *, public=False):
    require(isinstance(items, list) and len(items) <= 64, "invalid_device_listing")
    result = {}
    for row in items:
        require(isinstance(row, dict) and (not public or set(row) == DEVICE_FIELDS),
                "invalid_device_listing")
        device = row.get("device_id")
        label, epoch, online = row.get("display_name"), row.get("epoch"), row.get("online")
        require(isinstance(device, str) and DEVICE_ID.fullmatch(device) and device not in result
                and isinstance(label, str) and type(epoch) is int and epoch >= 0 and type(online) is bool,
                "invalid_device_listing")
        result[device] = (label, epoch, online)
    return result


def _device_counts(before, result, after):
    require(result.get("isError", False) is False, "mcp_device_listing_failed")
    content = result.get("content")
    require(isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict)
            and content[0].get("type") == "text" and isinstance(content[0].get("text"), str),
            "invalid_device_listing")
    listed = _load(content[0]["text"])
    require(isinstance(listed, dict)
            and set(listed) <= {"devices", "selected_device", "selection_required"},
            "invalid_device_listing")
    devices = _rows(listed.get("devices"), public=True)
    selected = listed.get("selected_device")
    if selected is not None:
        (device, row), = _rows([selected], public=True).items()
        current = devices.get(device)
        require(current == row if current is not None else not row[2], "invalid_device_listing")
    selection_required = selected is None and len(devices) > 1
    require(listed.get("selection_required") is selection_required, "invalid_device_listing")
    require(devices in (before, after), "device_registry_mismatch")
    return len(devices), sum(row[2] for row in devices.values())


def _tool_count(result, expected):
    tools = result.get("tools")
    require(isinstance(tools, list) and len(tools) == TOOL_COUNT and not result.get("nextCursor"),
            "mcp_tools_mismatch")
    received = {}
    for tool in tools:
        require(isinstance(tool, dict) and isinstance(tool.get("name"), str)
                and tool["name"] not in received and isinstance(tool.get("_meta"), dict)
                and tool["_meta"].get("anthropic/alwaysLoad") is False
                and tool.get("alwaysLoad", False) is False,
                "mcp_tool_not_on_demand")
        received[tool["name"]] = tool.get("inputSchema")
    require(received == expected, "mcp_tools_mismatch")
    return len(received)


def _tool_schema():
    expected = _read_json(TOOL_SCHEMAS, uid=_trusted_runtime_file(TOOL_SCHEMAS))
    require(isinstance(expected, dict) and len(expected) == TOOL_COUNT
            and all(isinstance(schema, dict) for schema in expected.values()),
            "tool_schema_unavailable")
    require(expected.keys() == TOOL_NAMES, "tool_schema_names_unreviewed")
    return expected


def _audit_tools(uid, cwd):
    expected = _tool_schema()
    baseline = _registry_rows(uid)
    env = {**CONTROL_ENV, **MCP_ENV}
    with _child([MCP_COMMAND, *MCP_ARGS], env=env, cwd=cwd, interactive=True) as process, _Mcp(process) as mcp:
        init = mcp.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                         "clientInfo": {"name": "orca-local-pc-audit", "version": "1"}})
        require(init.get("protocolVersion") == "2024-11-05", "invalid_mcp_initialization")
        mcp.send({"method": "notifications/initialized", "params": {}})
        tools = _tool_count(mcp.request("tools/list", {}), expected)
        result = mcp.request("tools/call", {"name": "pc_list_devices", "arguments": {}})
    device_count, online_count = _device_counts(baseline, result, _registry_rows(uid))
    return tools, device_count, online_count


def apply(uid, cwd):
    _private_directory(HOME, uid)
    _private_directory(CLAUDE_CONFIG, uid)
    _trusted_runtime_file(Path(CLAUDE), executable=True)
    _project_conflicts(uid, cwd)
    profiles = [(explicit, path, _profile(path, uid, cwd)) for explicit, path in _configuration_paths()]
    # Establish that this exact descriptor works and reads only the tenant's registry
    # before registering it with either profile.
    _private_directory(SELECTIONS.parent, uid, create=True)
    _private_directory(SELECTIONS, uid, create=True)
    tools, devices, online = _audit_tools(uid, cwd)
    changed = _register_profiles(uid, cwd, profiles)
    return {"ok": True, "changedProfiles": changed, "toolCount": tools,
            "deviceCount": devices, "onlineCount": online}


def main(argv):
    try:
        uid, cwd = _context(argv)
        os.umask(0o077)
        result = apply(uid, cwd)
        status = 0
    except AuditError as exc:
        result, status = {"ok": False, "error": str(exc)}, 1
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        result, status = {"ok": False, "error": "local_pc_audit_failed"}, 1
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
    return status


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
