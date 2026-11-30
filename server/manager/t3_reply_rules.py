"""Permit only HTTPS replies for explicitly activated, root-reserved T3 ports.

Install GUARD_DROP_IN_PATH with GUARD_DROP_IN and refresh systemd's unit metadata
before provisioning. The provisioner calls enable_reply() before exposing the
HTTPS listener. The existing guard boot/reload sequence then restores active
ports after its own table replacement. This module only edits its tagged rules
in that table's output filter chain, including when restoring at boot.
"""

from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import subprocess
import sys


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import CONFIG
import orca_apply as host


PUBLIC_PORTS = CONFIG.t3_public_ports
GUARD_UNIT = CONFIG.egress_guard_unit
GUARD_DROP_IN_PATH = host.UNITS / f"{GUARD_UNIT}.d/97-t3-public-replies.conf"
_RESTORE_COMMAND = "/usr/bin/python3 -I -B /opt/cloud-studio/manager/t3_reply_rules.py --restore"
GUARD_DROP_IN = (
    "[Service]\n"
    f"ExecStartPost=-{_RESTORE_COMMAND}\n"
    f"ExecReload=-{_RESTORE_COMMAND}\n"
)

_NFT = "/usr/sbin/nft"
_FAMILY = "inet"
_TABLE = "orca_egress_guard"
_CHAIN = "output_guard"
_RULE_SCOPE = f"{_FAMILY} {_TABLE} {_CHAIN}"
_CADDY_USER = CONFIG.caddy_user
_CADDY_UID = CONFIG.caddy_uid
_UPLINK = CONFIG.uplink_interface
_MARKER = "t3-reply.json"
_COMMENT_PREFIX = "orca-t3-public-reply-"


def _error(code):
    return host.OrcaApplyError("t3_reply_" + code)


def _ports(ports):
    ports = tuple(ports)
    if any(type(port) is not int or port not in PUBLIC_PORTS for port in ports):
        raise _error("invalid_port")
    if len(ports) != len(set(ports)):
        raise _error("duplicate_port")
    return set(ports)


def _match(expression, key, value, op="=="):
    return {"match": {"op": op, "left": {expression: {"key": key}}, "right": value}}


def _tcp_source(value):
    return {"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": "sport"}},
                      "right": value}}


def _rule_expr(port):
    return [
        _match("meta", "nfproto", "ipv4"), _match("meta", "oifname", _UPLINK),
        _match("meta", "skuid", _CADDY_UID), _match("ct", "state", "established", "in"),
        _match("ct", "direction", "reply"), _tcp_source(port), {"counter": None}, {"accept": None},
    ]


_STOCK_REPLY_EXPR = [
    _match("ct", "direction", "reply"), _tcp_source({"set": [22, 80, 443, 6768]}),
    {"counter": "inbound_reply"}, {"accept": None},
]


def _valid_counter(expr):
    return (
        isinstance(expr, dict) and set(expr) == {"counter"}
        and (expr["counter"] is None or (
            isinstance(expr["counter"], dict) and set(expr["counter"]) == {"packets", "bytes"}
            and all(type(value) is int and value >= 0 for value in expr["counter"].values())
        ))
    )


def render_live_batch(snapshot, ports):
    """Plan one atomic nft batch from the reviewed chain and desired ports."""
    wanted = _ports(ports)
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("nftables"), list):
        raise _error("invalid_rule_snapshot")
    if any(not isinstance(item, dict) for item in snapshot["nftables"]):
        raise _error("invalid_rule_snapshot")
    chains = [item["chain"] for item in snapshot["nftables"] if "chain" in item]
    chain_fields = {"family": _FAMILY, "table": _TABLE, "name": _CHAIN, "type": "filter",
                    "hook": "output", "prio": 0, "policy": "accept"}
    if (len(chains) != 1 or not isinstance(chains[0], dict)
            or any(chains[0].get(key) != value for key, value in chain_fields.items())):
        raise _error("unexpected_output_chain")

    rules = [item["rule"] for item in snapshot["nftables"] if "rule" in item]
    anchors = []
    managed = {}
    handles = set()
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict) or (rule.get("family"), rule.get("table"), rule.get("chain")) != (
            _FAMILY, _TABLE, _CHAIN,
        ):
            raise _error("invalid_rule_scope")
        handle, expr = rule.get("handle"), rule.get("expr")
        if type(handle) is not int or not 0 < handle < 2 ** 64 or handle in handles or not isinstance(expr, list):
            raise _error("invalid_rule_handle")
        handles.add(handle)
        if expr == _STOCK_REPLY_EXPR:
            anchors.append((index, handle))
        comment = rule.get("comment", "")
        if not isinstance(comment, str):
            raise _error("invalid_rule_snapshot")
        if not comment.startswith(_COMMENT_PREFIX):
            continue
        tagged_ports = [port for port in PUBLIC_PORTS if comment == f"{_COMMENT_PREFIX}{port}"]
        if len(tagged_ports) != 1:
            raise _error("unexpected_managed_rule")
        port = tagged_ports[0]
        expected_expr = _rule_expr(port)
        if (port in managed or len(expr) != len(expected_expr) or expr[:-2] != expected_expr[:-2]
                or not _valid_counter(expr[-2]) or expr[-1] != expected_expr[-1]):
            raise _error("unexpected_managed_rule")
        managed[port] = (index, handle)

    if len(anchors) != 1:
        raise _error("stock_reply_anchor_changed")
    anchor_index, anchor_handle = anchors[0]
    remove = {port for port, (index, _) in managed.items() if port not in wanted or index >= anchor_index}
    insert = wanted - (managed.keys() - remove)
    commands = [f"delete rule {_RULE_SCOPE} handle {managed[port][1]}" for port in sorted(remove)]
    for port in sorted(insert):
        commands.append(
            f'insert rule {_RULE_SCOPE} handle {anchor_handle} '
            f'meta nfproto ipv4 oifname "{_UPLINK}" meta skuid {_CADDY_UID} '
            f'ct state established ct direction reply tcp sport {port} counter accept '
            f'comment "{_COMMENT_PREFIX}{port}"'
        )
    return "".join(command + "\n" for command in commands)


@contextmanager
def _locked_reservations():
    if sys.platform != "linux" or os.geteuid() != 0:
        raise _error("root_required")
    import fcntl

    directory = host.PRIVATE_ROOT
    host._trusted_directory(directory)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        entry = os.fstat(fd)
        if entry.st_uid != 0 or entry.st_gid != 0 or entry.st_mode & 0o777 != 0o700:
            raise _error("untrusted_reservation_directory")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield directory
    finally:
        os.close(fd)


def _read_json(path):
    try:
        value = json.loads(host._read(path, uid=0, gid=0, modes=(0o600,), anchored=True))
    except (ValueError, UnicodeError):
        raise _error("invalid_reservation") from None
    if not isinstance(value, dict):
        raise _error("invalid_reservation")
    return value


def _reservations(directory):
    records = {}
    active = set()
    for leaf in sorted(directory.iterdir()):
        if not host.SLUG_RE.fullmatch(leaf.name):
            continue
        host._trusted_directory(leaf)
        data = _read_json(leaf / "record.json")
        kind = data.get("kind", "orca")
        if (type(data.get("version")) is not int or data["version"] != 1 or data.get("slug") != leaf.name
                or type(data.get("uid")) is not int or data["uid"] not in host.UID_POOL):
            raise _error("invalid_reservation")
        marker = leaf / _MARKER
        active_marker = host._lstat(marker) is not None
        if kind == "orca" and "public_port" not in data and not active_marker:
            continue
        if kind != "t3":
            raise _error("invalid_reservation")
        port = data.get("public_port")
        _ports((port,))
        records[leaf.name] = port
        if active_marker:
            expected = {"version": 1, "slug": leaf.name, "port": port}
            if _read_json(marker) != expected:
                raise _error("invalid_persistence_marker")
            active.add(port)
    _ports(records.values())
    return records, active


def _validate_target(records, slug, port):
    _ports((port,))
    if not isinstance(slug, str) or not host.SLUG_RE.fullmatch(slug) or records.get(slug) != port:
        raise _error("reserved_port_mismatch")


def _require_persistence():
    host._trusted_directory(GUARD_DROP_IN_PATH.parent)
    if host._read(GUARD_DROP_IN_PATH, uid=0, gid=0, modes=(0o644,), anchored=True) != GUARD_DROP_IN.encode():
        raise _error("invalid_guard_drop_in")
    unit = host._systemctl("show", "-p", "ExecStartPost", "-p", "ExecReload", GUARD_UNIT)
    entries = unit.splitlines()
    if any(not any(line.startswith(field + "=") and f"argv[]={_RESTORE_COMMAND} ;" in line for line in entries)
           for field in ("ExecStartPost", "ExecReload")):
        raise _error("guard_drop_in_not_loaded")


def _nft_snapshot():
    try:
        raw = host._command(_NFT, "-j", "-a", "--stateless", "list", "chain", _FAMILY, _TABLE, _CHAIN)
        return json.loads(raw)
    except (ValueError, host.OrcaApplyError):
        raise _error("output_guard_unavailable") from None


def _run_batch(batch):
    for args in (("-c", "-f", "-"), ("-f", "-")):
        result = subprocess.run([_NFT, *args], input=batch, text=True, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, cwd="/", env=host.ENV, check=False, timeout=20)
        if result.returncode:
            raise _error("rule_transaction_failed")


def _reconcile(ports):
    import pwd

    try:
        uid = pwd.getpwnam(_CADDY_USER).pw_uid
    except KeyError:
        raise _error("caddy_uid_changed") from None
    if uid != _CADDY_UID:
        raise _error("caddy_uid_changed")
    changed = False
    for attempt in range(2):
        batch = render_live_batch(_nft_snapshot(), ports)
        if not batch:
            return changed
        try:
            _run_batch(batch)
        except host.OrcaApplyError:
            # The base guard may have replaced the anchor since the snapshot.
            if attempt:
                raise
        else:
            changed = True
            if not render_live_batch(_nft_snapshot(), ports):
                return changed
    raise _error("rules_unverified")


def enable_reply(slug, port):
    """Verify the exact reply exception and return whether this call enabled it."""
    with _locked_reservations() as directory:
        records, active = _reservations(directory)
        _validate_target(records, slug, port)
        _require_persistence()
        marker = directory / slug / _MARKER
        created = port not in active
        if created:
            host._write(marker, host._encode({"version": 1, "slug": slug, "port": port}), mode=0o600)
        try:
            _reconcile(active | {port})
        except (OSError, subprocess.SubprocessError, host.OrcaApplyError):
            if created:
                marker.unlink(missing_ok=True)
                host._sync_dir(marker.parent)
                with suppress(OSError, subprocess.SubprocessError, host.OrcaApplyError):
                    _reconcile(active)
            raise
        return created


def disable_reply(slug, port):
    """Remove one reserved port's boot marker and the corresponding live rule."""
    with _locked_reservations() as directory:
        records, active = _reservations(directory)
        _validate_target(records, slug, port)
        marker = directory / slug / _MARKER
        marker.unlink(missing_ok=True)
        host._sync_dir(marker.parent)
        return _reconcile(active - {port}) or port in active


def restore_replies():
    """Reapply verified root-owned activation markers after boot or guard reload."""
    with _locked_reservations() as directory:
        _, active = _reservations(directory)
        return _reconcile(active)


if __name__ == "__main__":
    if sys.argv[1:] != ["--restore"]:
        raise SystemExit(64)
    try:
        print(json.dumps({"changed": restore_replies()}))
    except (OSError, subprocess.SubprocessError, host.OrcaApplyError) as error:
        print(error.code if isinstance(error, host.OrcaApplyError) else "t3_reply_restore_failed", file=sys.stderr)
        raise SystemExit(1) from None
