"""Prepare and verify a T3-only tenant using the reviewed Orca sandbox outer shell."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, suppress
from dataclasses import replace
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import sys
import time

from config import CONFIG
from isolated_template import render_isolated_template
import orca_apply as host


T3_RELEASE = CONFIG.t3_release_dir
T3_INTEGRATION = CONFIG.t3_integration_dir
BINARY = '/opt/t3code/t3'
T3_HOME = '/home/orca/t3'
T3_PORT = 3773
PAIR_PORT = 18338
RELAY_PORT = 18348
PUBLIC_PORTS = CONFIG.t3_public_ports
RUNTIME_FILES = ('fixture_probe.py', 'run-python.py')
RUNTIME_DIRS = ('cloud', 'python-access', 'python-relay', 'python-cloud')
RELEASE_HASHES = {
    't3': 'f13dd1f37eb2f719b41f45219b3800412799c80f724b022839b8a133e21aced1',
    'lib/libatomic.so.1': '9d8a34468e614a71a6427dbabb0ac24eb8cb1e324dc6aa3bf95eb6f59201f000',
    'client/index.html': '3e973589b491f50edaa196d2db5b7e4363f7f0ce03049adfe2388e99eb75c1ce',
}
RELAY_HASHES = {
    'server.py': '5adead24500d1d862868d5ad63a6ce8e33c6634005ce2dd81a9874d3cabbd6ec',
    'common.py': '41b404f75ef875652238e2c1a89b2d8a4b758cf3248ff584c90a193594bc7b87',
}
TRANSFER_HASHES = {
    'vps_mcp.py': '891d80b978122b94468bc3fb768103214b7aa936e06ccc02e4b28943aa906ea5',
    'pc_catalog_248474908a07eba/vps_mcp.py': '480ae27d91c5ffdf9ca4db78e7b52a10945d1fd5509003104cdb9fdf62b02f3e',
}
PAIR_HELPER_HASH = 'd7a7b3c1379d8228e389fadb2c96d32b312d6671d5a9d58c401163359d9bbe1c'
TENANT_INIT_HASH = '12d888166f13b4825e5d759a16d9837fd145a1ae72d8da36d6ac09682d9526a8'
SOURCE_DIR = Path(__file__).resolve().parent
CLI_HOST = '0.0.0.0'
EGRESS_WRAPPER = '''import signal
import sys

# The service is PID 1 in PrivatePIDs. Handle termination explicitly so the
# reviewed broker can exit its server context and close its listening socket.
def stop(_signum, _frame):
    raise SystemExit(0)

signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
sys.path.insert(0, '/opt/orca-tenant/egress')
from tenant_egress import main
main()
'''


def t3_public_entry(public_port, *, public_host=None):
    """The gateway's fixed public origin and URL paths for an isolated instance."""
    if type(public_port) is not int or public_port not in PUBLIC_PORTS:
        raise ValueError('Invalid isolated T3 HTTPS port')
    host_name = public_host or CONFIG.public_host
    return {'origin': f'https://{host_name}:{public_port}'}


def _replace_once(source, old, new):
    if source.count(old) != 1:
        raise host.OrcaApplyError('unreviewed_t3_template')
    return source.replace(old, new)


def render_isolated_t3_template(slug, uid, gid, trusted_manifest, trusted_launcher, *, public_port):
    base = render_isolated_template(slug, uid, gid, trusted_manifest, trusted_launcher)
    public_entry = t3_public_entry(public_port)
    manifest = {**base.manifest, 'app': T3_RELEASE.as_posix()}
    launcher = _replace_once(base.launcher, repr(base.manifest), repr(manifest))
    launcher = _replace_once(
        launcher, "'--ro-bind', str(app), '/opt/orca',",
        "'--ro-bind', str(app), '/opt/t3code',\n"
        "          '--ro-bind', str(trusted(runtime / 't3-policy/managed-settings.json')),\n"
        "          '/etc/claude-code/managed-settings.json',",
    )
    launcher = _replace_once(launcher, "'/opt/orca/', '/runtime/', '/usr/bin/'",
                             "'/opt/t3code/', '/runtime/', '/usr/bin/'")
    launcher = _replace_once(launcher, "{'orca_argv', 'relay_argv', 'access_argv'}",
                             "{'t3_argv', 'relay_argv', 'access_argv'}")
    launcher = _replace_once(
        launcher, "    env['ORCA_TENANT_UID'] = str(uid)",
        "    env.update(T3CODE_HOME='/home/orca/t3', T3CODE_NO_BROWSER='true',\n"
        "               T3CODE_TELEMETRY_ENABLED='false',\n"
        "               ORCA_PC_REGISTRY='/home/orca/t3/relay/registry.json',\n"
        "               ORCA_PC_SELECTIONS='/home/orca/t3/selections')\n"
        "    env['ORCA_TENANT_UID'] = str(uid)",
    )
    compile(launcher, 'launch_tenant.py', 'exec')
    # The wildcard exists only inside the fresh loopback-only namespace. T3
    # classifies it as remote-reachable and requires official client credentials.
    instance = {
        't3_argv': [BINARY, 'serve', '--mode', 'web', '--host', CLI_HOST, '--port', str(T3_PORT), '--base-dir', T3_HOME,
                    '--no-browser'],
        'access_argv': ['/usr/bin/python3', '-I', '/runtime/run-python.py', '/runtime/t3_tenant_pair.py',
                        '--config', T3_HOME + '/config/pair.json'],
        'relay_argv': ['/usr/bin/python3', '-I', '/runtime/run-python.py', '/runtime/relay/server.py',
                       '--state-dir', T3_HOME + '/relay', 'serve', '--port', str(RELAY_PORT),
                       '--channel-id', 't3', '--first-proxy-port', '47900'],
    }
    fields = {
        'version': 2, 'instanceId': slug, **public_entry,
        't3Upstream': f'unix:{base.run_root}/ingress/orca.sock',
        'pairUpstream': f'unix:{base.run_root}/ingress/access.sock',
        'relayUpstream': f'unix:{base.run_root}/ingress/relay.sock',
    }
    units = dict(base.units)
    service = f'{base.unit_name}.service'
    units[service] = _replace_once(units[service], 'Description=Isolated Orca instance',
                                  'Description=Isolated T3 instance')
    egress = f'{base.unit_name}-egress.service'
    units[egress] = _replace_once(
        units[egress], 'ExecStart=/usr/bin/python3.14 /opt/orca-tenant/egress/tenant_egress.py',
        f'ExecStart=/usr/bin/python3.14 -I {base.program_root}/host/t3_egress.py',
    )
    units[egress] = _replace_once(units[egress], 'Restart=no\n', 'TimeoutStopSec=10\nRestart=no\n')
    return replace(base, manifest=manifest, launcher=launcher, instance=instance, units=units,
                   broker_config=public_entry, gateway_fields=fields, startup_requirements=())


def _render_init(source):
    if hashlib.sha256(source).hexdigest() != TENANT_INIT_HASH:
        raise host.OrcaApplyError('unreviewed_t3_template')
    init = source.decode('utf-8')
    init = _replace_once(init, "    os.makedirs('/tmp/.X11-unix', mode=0o1777, exist_ok=False)\n"
                               "    os.chmod('/tmp/.X11-unix', 0o1777)\n", '')
    init = _replace_once(init, "    commands = [\n        ('xvfb', ['/usr/bin/Xvfb', ':90', '-screen', '0', '1280x800x24',\n"
                               "                  '-nolisten', 'tcp', '-ac']),\n"
                               "        ('dbus', ['/usr/bin/dbus-daemon', '--session', '--nofork',\n"
                               "                  '--address=unix:path=/run/tenant/dbus.sock']),\n    ]\n",
                         "    commands = [('dbus', ['/usr/bin/dbus-daemon', '--session', '--nofork',\n"
                         "                          '--address=unix:path=/run/tenant/dbus.sock'])]\n")
    init = _replace_once(init, "('access_argv', 'relay_argv', 'orca_argv')", "('access_argv', 'relay_argv', 't3_argv')")
    init = _replace_once(init, "                argv, stdin=subprocess.DEVNULL, stdout=1, stderr=2,\n"
                               "                cwd='/workspace', env=dict(os.environ), start_new_session=True,\n",
                         "                argv, stdin=subprocess.DEVNULL,\n"
                         "                stdout=subprocess.DEVNULL if name.endswith('_argv') else 1,\n"
                         "                stderr=subprocess.DEVNULL if name.endswith('_argv') else 2,\n"
                         "                cwd='/workspace/projects' if name == 't3_argv' else '/workspace',\n"
                         "                env=dict(os.environ), start_new_session=True,\n")
    init = _replace_once(init, "                stage('wait-private-display-and-dbus')\n"
                               "                deadline = time.monotonic() + 10\n"
                               "                while not (os.path.exists('/run/tenant/dbus.sock') and\n"
                               "                           os.path.exists('/tmp/.X11-unix/X90')):\n",
                         "                stage('wait-private-dbus')\n"
                         "                deadline = time.monotonic() + 10\n"
                         "                while not os.path.exists('/run/tenant/dbus.sock'):\n")
    init = _replace_once(init, "            for child in children.values():\n                if child.pid == pid:\n"
                               "                    child.returncode = os.waitstatus_to_exitcode(status)\n"
                               "                    diagnostic('child-exited', child_pid=pid, exit_code=child.returncode)\n",
                         "            for name, child in children.items():\n                if child.pid == pid:\n"
                         "                    child.returncode = os.waitstatus_to_exitcode(status)\n"
                         "                    diagnostic('child-exited', child=name, child_pid=pid, exit_code=child.returncode)\n")
    compile(init, 'tenant_init.py', 'exec')
    return init


def _render_bridge(source, slug):
    bridge = host._render_socket_bridge(source, slug).decode('utf-8')
    bridge = _replace_once(bridge, "'orca': 17668", f"'orca': {T3_PORT}")
    compile(bridge, 'socket_bridge.py', 'exec')
    return bridge


def _asset_files():
    return (
        *((T3_RELEASE / name, digest) for name, digest in RELEASE_HASHES.items()),
        *((T3_INTEGRATION / 'relay' / name, digest) for name, digest in RELAY_HASHES.items()),
        *((host.TEMPLATE_ROOT / 'runtime/cloud' / name, digest) for name, digest in TRANSFER_HASHES.items()),
        (T3_INTEGRATION / 'gateway/t3_pair_helper.py', PAIR_HELPER_HASH),
        (host.TEMPLATE_ROOT / 'runtime/tenant_init.py', TENANT_INIT_HASH),
        (host.TEMPLATE_ROOT / 'runtime/socket_bridge.py', host.SOCKET_BRIDGE_SHA256),
    )


def _trusted_asset(path):
    host._trusted_directory(path.parent)
    info = path.lstat()
    return (host._regular(info, 0, 0, None) and info.st_size > 0
            and not info.st_mode & (stat.S_ISUID | stat.S_ISGID))


def t3_assets_available(root=Path('/')):
    """Read-only presence and ownership check for manager discovery."""
    root = Path(root)
    try:
        for source in [*(path for path, _ in _asset_files()),
                       *(host.TEMPLATE_ROOT / 'runtime' / name for name in RUNTIME_FILES),
                       host.TEMPLATE_ROOT / 'runtime/cloud/tool-schemas.json',
                       host.TEMPLATE_ROOT / 'runtime/python-access/qrcode/__init__.py']:
            if not _trusted_asset(root / source.relative_to('/')):
                return False
        for path in (T3_RELEASE / 'node_modules', T3_RELEASE / 'resource-monitor',
                     *(host.TEMPLATE_ROOT / 'runtime' / name for name in RUNTIME_DIRS)):
            host._trusted_directory(root / path.relative_to('/'))
        return bool((root / T3_RELEASE.relative_to('/') / 't3').stat().st_mode & 0o111)
    except (OSError, ValueError, host.OrcaApplyError):
        return False


def _verify_assets():
    if not t3_assets_available():
        raise host.OrcaApplyError('t3_assets_unavailable')
    for path, expected in _asset_files():
        with host._read_file(path, gid=0) as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
                raise host.OrcaApplyError('t3_asset_checksum_mismatch')


def _scope_transfer_paths(source):
    transfer = source.decode('utf-8').replace('\r\n', '\n')
    transfer = _replace_once(transfer, '    return Path(value)\n\n\ndef _check_local',
                             '    target = Path(value)\n'
                             '    transfers = Path("/workspace/transfers")\n'
                             '    if not target.is_relative_to(transfers):\n'
                             '        raise ValueError("T3 server_path must be under /workspace/transfers")\n'
                             '    return target\n\n\ndef _check_local')
    compile(transfer, 'vps_mcp.py', 'exec')
    return transfer


def _copy_dependency_tree(src, dest, scratch):
    host._trusted_directory(src)
    host._directory(dest)
    for directory, subdirs, files in os.walk(src, followlinks=False):
        source = Path(directory)
        dest_dir = dest / source.relative_to(src)
        expected = set(subdirs + files)
        if not {item.name for item in dest_dir.iterdir()} <= expected:
            raise host.OrcaApplyError('t3_dependency_conflict')
        for name in subdirs:
            host._trusted_directory(source / name)
            host._directory(dest_dir / name)
        for name in files:
            original, output = source / name, dest_dir / name
            relative = original.relative_to(src).as_posix()
            if src.name == 'cloud' and relative in TRANSFER_HASHES:
                raw = host._read(original, gid=0, modes=(0o644,))
                if hashlib.sha256(raw).hexdigest() != TRANSFER_HASHES[relative]:
                    raise host.OrcaApplyError('t3_asset_checksum_mismatch')
                host._write(output, _scope_transfer_paths(raw), mode=0o644)
            else:
                host._copy_runtime_file(original, output, scratch)


def _program_policy(pending):
    from t3_agent_policy import render_claude_files

    policy = render_claude_files()
    host._directory(pending / 't3-policy')
    for path, (data, mode) in policy.items():
        target = Path(path)
        if target.parent.as_posix() == '/runtime/t3-policy' or path == '/etc/claude-code/managed-settings.json':
            host._write(pending / 't3-policy' / target.name, data, mode=mode)
    host._read(pending / 't3-policy/managed-settings.json', gid=0, modes=(0o644,))


def prepare_t3_runtime(template, record):
    """Stage root-owned code. True means a previous attempt published the runtime tree."""
    _verify_assets()
    program, manifest = Path(template.program_root), Path(template.manifest_path)
    runtime = program / 'runtime'
    for path in (program, program / 'host', manifest.parent):
        host._directory(path)
    host._write(program / 'host/launch_tenant.py', template.launcher, mode=0o644)
    host._write(program / 'host/t3_egress.py', EGRESS_WRAPPER, mode=0o644)
    host._write(manifest, host._encode(template.manifest), mode=0o644)
    resumed = host._lstat(runtime) is not None
    pending = runtime if resumed else program / 'runtime-preparing'
    host._directory(pending)
    source = host.TEMPLATE_ROOT / 'runtime'
    for name in RUNTIME_FILES:
        host._copy_runtime_file(source / name, pending / name, program)
    for name in RUNTIME_DIRS:
        _copy_dependency_tree(source / name, pending / name, program)
    host._directory(pending / 'relay')
    for name in RELAY_HASHES:
        host._copy_runtime_file(T3_INTEGRATION / 'relay' / name, pending / 'relay' / name, program)
    host._copy_runtime_file(T3_INTEGRATION / 'gateway/t3_pair_helper.py', pending / 't3_pair_helper.py', program)
    for name in ('t3_tenant_pair.py', 't3_mcp_probe.py', 'isolated_pc_tools.py'):
        host._copy_runtime_file(SOURCE_DIR / name, pending / name, program)
    init = _render_init(host._read(source / 'tenant_init.py', gid=0, modes=(0o644,)))
    bridge = _render_bridge(host._read(source / 'socket_bridge.py', gid=0, modes=(0o644,)), template.slug)
    host._write(pending / 'tenant_init.py', init, mode=0o644)
    host._write(pending / 'socket_bridge.py', bridge, mode=0o644)
    host._directory(pending / 'etc')
    for name, data in template.etc_files.items():
        host._write(pending / 'etc' / name, data, mode=0o644)
    host._write(pending / 'etc/machine-id', record['machine_id'] + '\n', mode=0o644)
    _program_policy(pending)
    host._write(pending / 'instance.json', host._encode(template.instance), mode=0o644)
    if not resumed:
        host._rename_new(pending, runtime)
        host._sync_dir(program)
    return resumed


def prepare_t3_state(template, state, record, directory):
    """Seed private state before startup. Never reapply seed data to a running tenant."""
    from t3_agent_policy import provider_instances, render_claude_files

    marker = directory / 'state-seeded'
    if host._lstat(marker) is not None:
        host._write(marker, b't3\n', mode=0o600)
        return
    uid = record['uid']
    home, t3 = state / 'home', state / 'home/t3'
    workspace = state / 'workspace'
    for path in (home, state / 'data', workspace, workspace / 'projects', workspace / 'transfers', home / '.claude', t3,
                 t3 / 'relay', t3 / 'config', t3 / 'selections', t3 / 'userdata'):
        host._directory(path, 0o700, uid, uid)
    for path, (data, mode) in render_claude_files().items():
        if path == '/workspace/projects/CLAUDE.md':
            host._write(workspace / 'projects/CLAUDE.md', data, mode=mode, uid=uid, gid=uid)
    pair_key, reg = record['invite'], record['registration_key']
    if (not host.TOKEN_RE.fullmatch(pair_key) or not host.TOKEN_RE.fullmatch(reg)
            or secrets.compare_digest(pair_key, reg)):
        raise host.OrcaApplyError('t3_credential_conflict')
    config = {'cli': BINARY, 'baseDir': T3_HOME, 'key': pair_key, **template.broker_config}
    settings = {'providerInstances': provider_instances()}
    host._write(t3 / 'config/pair.json', host._encode(config), mode=0o600, uid=uid, gid=uid)
    host._write(t3 / 'userdata/settings.json', host._encode(settings), mode=0o600, uid=uid, gid=uid)
    digest = hashlib.sha256(reg.encode('ascii')).hexdigest()
    host._write(t3 / 'relay/registration-key.sha256', digest + '\n', mode=0o600, uid=uid, gid=uid)
    host._write(marker, b't3\n', mode=0o600)


def _ingress_ready(run, template, uid):
    service = f'{template.unit_name}.service'
    if host._systemctl('show', service, '-p', 'ActiveState', '--value') != 'active':
        raise host.OrcaApplyError('t3_service_not_active')
    ingress = run / 'ingress'
    for name in ('orca', 'access', 'relay'):
        host._socket_kind(ingress / f'{name}.sock', 0, host.INGRESS_GID)
    host._socket_kind(run / 'egress/proxy.sock', host.EGRESS_UID, uid)
    headers = {'Host': template.broker_config['origin'].removeprefix('https://')}
    backend = ingress / 'orca.sock'
    status, content_type, body = host._http(backend, '/', headers=headers)
    if status != 200 or not content_type.startswith('text/html') or b'<html' not in body.lower():
        raise host.OrcaApplyError('t3_ui_unready')
    status, _, body = host._http(backend, '/.well-known/t3/environment', headers=headers)
    document = _json_object(body)
    environment = document.get('environmentId')
    if status != 200 or not isinstance(environment, str) or not environment or document.get('serverVersion') != '0.1.11':
        raise host.OrcaApplyError('t3_discovery_unready')
    status, _, body = host._http(backend, '/api/auth/session', headers=headers)
    session = _json_object(body)
    auth = session.get('auth', {})
    cookie = 't3_session_' + hashlib.sha256(environment.encode()).hexdigest()[:12]
    if (status != 200 or session.get('authenticated') is not False or not isinstance(auth, dict)
            or auth.get('policy') != 'remote-reachable'
            or auth.get('sessionCookieName') != cookie):
        raise host.OrcaApplyError('t3_session_not_protected')
    status, _, _ = host._http(backend, '/api/projects', headers=headers)
    if status != 401:
        raise host.OrcaApplyError('t3_projects_not_protected')
    status, _, body = host._http(ingress / 'relay.sock', '/_pc/health', headers=headers)
    if status != 200 or _json_object(body).get('ok') is not True:
        raise host.OrcaApplyError('t3_relay_unready')
    return host._check_runtime_identity(service, uid), environment


def _json_object(raw):
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('Expected a T3 readiness object')
    return value


def _wait_ready(run, template, uid):
    deadline = time.monotonic() + 45
    last = None
    while time.monotonic() < deadline:
        try:
            return _ingress_ready(run, template, uid)
        except host.OrcaApplyError as error:
            last = error
        except (ValueError, OSError, http.client.HTTPException):
            last = host.OrcaApplyError('t3_ingress_unready')
        time.sleep(0.5)
    raise last or host.OrcaApplyError('t3_readiness_timeout')


def _probe_pairing(pair, key):
    connection = host._UnixHTTP(pair)
    connection.timeout = 110
    try:
        connection.request('POST', '/_internal/probe', headers={'Authorization': 'Bearer ' + key})
        response = connection.getresponse()
        body = response.read(257)
        if response.status != 200 or json.loads(body) != {'ok': True}:
            raise host.OrcaApplyError('t3_official_pairing_failed')
    finally:
        connection.close()


def _check_credentials(run, record):
    pair, relay = (run / 'ingress' / f'{name}.sock' for name in ('access', 'relay'))
    invalid = {'Authorization': 'Bearer ' + secrets.token_urlsafe(32)}
    status, _, _ = host._http(pair, '/launch', payload={}, headers=invalid)
    if status != 403:
        raise host.OrcaApplyError('t3_pair_secret_not_protected')
    status, _, body = host._http(relay, '/_pc/register', payload={}, headers=invalid)
    if status != 403 or _json_object(body).get('error') != 'Registration authorization rejected':
        raise host.OrcaApplyError('t3_relay_secret_not_protected')
    status, _, body = host._http(relay, '/_pc/register', payload={},
                                 headers={'Authorization': 'Bearer ' + record['registration_key']})
    if status != 403 or _json_object(body).get('error') != 'Device details or existing device proof rejected':
        raise host.OrcaApplyError('t3_relay_secret_mismatch')
    status, _, _ = host._http(run / 'egress/proxy.sock', '/')
    if status != 403:
        raise host.OrcaApplyError('egress_peer_not_protected')
    _probe_pairing(pair, record['invite'])


@contextmanager
def _tenant_exec(proc, unit, uid):
    fd = os.open(proc, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        anchor = Path(f'/proc/{os.getpid()}/fd/{fd}')
        if ((anchor / 'cgroup').read_text().strip() != f'0::/system.slice/{unit}'
                or (anchor / 'uid_map').read_text().split() != [str(uid), str(uid), '1']):
            raise host.OrcaApplyError('t3_runtime_identity_mismatch')
        ns_names = {'user': 'user', 'mount': 'mnt', 'pid': 'pid', 'ipc': 'ipc', 'uts': 'uts', 'net': 'net'}
        command = ['/usr/bin/setpriv', '--clear-groups', '--no-new-privs',
                   '/usr/bin/nsenter', '--target', proc.name, '--join-cgroup',
                   *(f'--{option}={anchor}/ns/{name}' for option, name in ns_names.items()),
                   f'--root={anchor}/root', '--wdns=/workspace', f'--setgid={uid}', f'--setuid={uid}', '--']
        yield anchor, command
    finally:
        os.close(fd)


def _check_mcp(proc, template, uid):
    unit = f'{template.unit_name}.service'
    home = Path(template.state_root) / 'home'
    with _tenant_exec(proc, unit, uid) as (anchor, command):
        for part in (Path('.'), Path('t3'), Path('t3/relay'), Path('t3/selections'), Path('t3/userdata')):
            src, dest = (home / part).lstat(), (anchor / 'root/home/orca' / part).lstat()
            if (not stat.S_ISDIR(src.st_mode) or (src.st_uid, src.st_gid) != (uid, uid)
                    or not os.path.samestat(src, dest)):
                raise host.OrcaApplyError('t3_device_registry_scope_mismatch')
        command += ['/usr/bin/python3', '-I', '-B', '/runtime/run-python.py', '/runtime/t3_mcp_probe.py', str(uid)]
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env={**host.ENV, 'HOME': '/home/orca'}, cwd='/', start_new_session=True) as process:
            try:
                output, _ = process.communicate(timeout=50)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise host.OrcaApplyError('t3_local_pc_readiness_timeout') from None
            if (process.returncode or len(output) > 250
                    or json.loads(output) != {'pcTools': 13, 'clockTools': 1, 'devices': 0}):
                raise host.OrcaApplyError('t3_local_pc_tools_not_ready')


def _check_t3_process(proc, uid):
    children = (proc / 'task' / proc.name / 'children').read_text().split()
    matching = []
    for child in children:
        if not re.fullmatch(r'[1-9][0-9]*', child):
            raise host.OrcaApplyError('t3_runtime_identity_mismatch')
        path = Path('/proc') / child
        try:
            if (path / 'cmdline').read_bytes().split(b'\x00')[:2] == [BINARY.encode(), b'serve']:
                matching.append(path)
        except FileNotFoundError:
            continue
    if len(matching) != 1:
        raise host.OrcaApplyError('t3_process_not_ready')
    path = matching[0]
    fields = host._proc_status(path)
    if (fields['Uid'].split() != [str(uid)] * 4 or fields['Gid'].split() != [str(uid)] * 4
            or fields['Groups'].split() or fields['NoNewPrivs'].strip() != '1'
            or any(int(fields[key], 16) for key in ('CapEff', 'CapPrm', 'CapInh', 'CapAmb'))
            or any(os.readlink(path / 'ns' / name) != os.readlink(proc / 'ns' / name)
                   for name in ('mnt', 'pid', 'net', 'ipc', 'uts', 'user'))):
        raise host.OrcaApplyError('t3_runtime_identity_mismatch')


def check_t3_ingress(run, template, uid, record):
    """Refuse publication until private T3, relay, pairing and tool probes are clean."""
    proc, environment = _wait_ready(run, template, uid)
    _check_t3_process(proc, uid)
    _check_credentials(run, record)
    state = Path(template.state_root)
    persisted_id = state / 'home/t3/userdata/environment-id'
    if host._read(persisted_id, uid=uid, gid=uid, anchored=True).decode().strip() != environment:
        raise host.OrcaApplyError('t3_environment_identity_mismatch')
    for name in ('registry.json', 'state.json'):
        path = state / 'home/t3/relay' / name
        if json.loads(host._read(path, uid=uid, gid=uid, anchored=True)) != {'version': 1, 'devices': []}:
            raise host.OrcaApplyError('t3_initial_devices_not_empty')
    _check_mcp(proc, template, uid)


def claude_admin_auth(slug, action):
    """Start the official Claude login in a verified tenant, from a trusted host terminal."""
    if sys.platform != 'linux' or os.geteuid() != 0:
        raise host.OrcaApplyError('host_root_required')
    if not isinstance(slug, str) or not host.SLUG_RE.fullmatch(slug) or action not in ('status', 'login'):
        raise host.OrcaApplyError('invalid_t3_auth_request')
    if action == 'login' and not sys.stdin.isatty():
        raise host.OrcaApplyError('interactive_t3_auth_required')
    directory = host.PRIVATE_ROOT / slug
    host._trusted_directory(directory)
    record = _json_object(host._read(directory / 'record.json', gid=0, modes=(0o600,)))
    uid = record.get('uid')
    if record.get('kind') != 't3' or record.get('slug') != slug or type(uid) is not int or uid not in host.UID_POOL:
        raise host.OrcaApplyError('t3_runtime_identity_mismatch')
    unit = f'orca-tenant-{slug}.service'
    proc = host._check_runtime_identity(unit, uid)
    _check_t3_process(proc, uid)
    proxy, bypass = 'http://127.0.0.1:18337', '127.0.0.1,localhost,::1'
    env = {**host.ENV, 'HOME': '/home/orca', 'HTTP_PROXY': proxy, 'HTTPS_PROXY': proxy, 'NO_PROXY': bypass,
           'http_proxy': proxy, 'https_proxy': proxy, 'no_proxy': bypass}
    with _tenant_exec(proc, unit, uid) as (_, command):
        return subprocess.run([*command, '/runtime/t3-policy/claude', 'auth', action],
                              env=env, cwd='/', timeout=600 if action == 'login' else 20, check=False).returncode


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Manage Claude sign-in for an isolated T3 instance.')
    parser.add_argument('action', choices=('status', 'login'))
    parser.add_argument('instance_id')
    options = parser.parse_args()
    try:
        raise SystemExit(claude_admin_auth(options.instance_id, options.action))
    except (host.OrcaApplyError, OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, (error.code if isinstance(error, host.OrcaApplyError) else 't3_auth_failed') + '\n')
