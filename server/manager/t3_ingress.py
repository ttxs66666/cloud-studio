"""Isolated T3 HTTPS listeners. Port reservations are serialized by the instance manager."""
from __future__ import annotations

import hashlib
import http.client
import json
from pathlib import Path
import socket
import ssl
import time

from config import CONFIG
import orca_apply as host
from inventory_collector import GATEWAY_CONFIG
from t3_runtime import PUBLIC_PORTS, t3_public_entry

PUBLIC_IP = CONFIG.public_host
CADDY = CONFIG.caddy_binary
CERT = CONFIG.tls_cert_prefix
GATEWAY = CONFIG.gateway_upstream
CADDY_USER = CONFIG.caddy_user
GATEWAY_PATHS = ["/_t3/launch", "/_pc_t3/register", "/_pc_t3/connect", "/_pc_t3/pair",
                 "/_pc_t3/pair-code", "/_access/account-profile", "/_access/server-status"]


def _available(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("0.0.0.0", port))
        except OSError:
            return False
    return True


def reservations(private_root):
    result = {}
    for path in private_root.iterdir():
        if not host.SLUG_RE.fullmatch(path.name):
            continue
        host._trusted_directory(path)
        rec = json.loads(host._read(path / "record.json", gid=0, modes=(0o600,)))
        if rec.get("kind", "orca") == "orca" and "public_port" not in rec:
            continue
        port = rec.get("public_port")
        if (rec.get("kind") != "t3" or rec.get("slug") != path.name
                or type(port) is not int or port not in PUBLIC_PORTS or port in result):
            raise host.OrcaApplyError("t3_port_reservation_conflict")
        result[port] = path.name
    return result


def configured_ports(path=None):
    """Read the gateway's reviewed allocation list, in its configured order."""
    path = GATEWAY_CONFIG if path is None else path
    try:
        host._trusted_directory(path.parent)
        data = host._read(path, uid=0, modes=(0o600, 0o640), anchored=True)
    except (OSError, host.OrcaApplyError):
        raise host.OrcaApplyError("t3_public_ports_config_unavailable") from None
    try:
        config = json.loads(data)
    except (ValueError, RecursionError):
        raise host.OrcaApplyError("t3_public_ports_config_invalid") from None
    ports = config.get("isolatedT3Ports", []) if isinstance(config, dict) else None
    if (not isinstance(ports, list) or len(ports) > len(PUBLIC_PORTS)
            or any(type(port) is not int or port not in PUBLIC_PORTS for port in ports)
            or len(set(ports)) != len(ports)):
        raise host.OrcaApplyError("t3_public_ports_config_invalid")
    return tuple(ports)


def unreserved_ports(private_root, *, config_path=None):
    approved = configured_ports(config_path)
    if host._lstat(private_root) is None:
        host._trusted_directory(private_root.parent)
        return approved
    host._trusted_directory(private_root)
    used = reservations(private_root)
    return tuple(port for port in approved if port not in used)


def reserve_port(private_root):
    for port in unreserved_ports(private_root):
        if _available(port):
            return port
    raise host.OrcaApplyError("t3_public_ports_exhausted")


def _route(match, handler):
    route = {"handle": [handler], "terminal": True}
    if match:
        route["match"] = [match]
    return route


def _response(code, **fields):
    return {"handler": "static_response", "status_code": code, **fields}


def _proxy(dial, authority, cookie_name=None, *, keep_cookie=False):
    request = {"set": {"Host": [authority], "X-Orca-Client-IP": ["{http.request.remote.host}"]},
               "delete": ["Forwarded", "X-Real-IP", "X-Forwarded-*", "Proxy-Authorization"]}
    response = {"delete": ["Clear-Site-Data", "Alt-Svc"]}
    if keep_cookie:
        request["set"]["Cookie"] = ["{http.regexp.t3cookie.1}"]
    else:
        request["delete"].append("Cookie")
    if cookie_name:
        # An empty substituted Set-Cookie value is ignored by the browser. Only this
        # instance can set its official session cookie, even when several ports use one IP.
        response["replace"] = {"Set-Cookie": [{
            "search_regexp": rf"^(?:({cookie_name}=[^;\r\n]*(?:;[^\r\n]*)?)|.*)$", "replace": "$1"}]}
    else:
        response["delete"].append("Set-Cookie")
    return {"handler": "reverse_proxy", "upstreams": [{"dial": dial}],
            "headers": {"request": request, "response": response}}


def render(slug, port, environment_id):
    if not host.SLUG_RE.fullmatch(slug) or not isinstance(environment_id, str) or not 1 <= len(environment_id) <= 250:
        raise ValueError("Invalid T3 listener identity")
    origin = t3_public_entry(port)["origin"]
    authority = origin.removeprefix("https://")
    cookie = "t3_session_" + hashlib.sha256(environment_id.encode()).hexdigest()[:12]
    backend = f"unix//run/orca-tenant-{slug}/ingress/orca.sock"
    bad_host = {"expression": f"{{http.request.hostport}} != '{authority}'"}
    wrong_origin = {"header": {"Origin": ["*"]}, "not": [{"header": {"Origin": [origin]}}]}
    routes = [
        _route(bad_host, _response(421)),
        _route(wrong_origin, _response(403)),
        _route({"path": GATEWAY_PATHS}, _proxy(GATEWAY, authority)),
        _route({"path": ["/_t3/pair"]}, _response(302, headers={"Location": ["/pair"], "Cache-Control": ["no-store"]})),
        _route({"path": ["/_*"]}, _response(404)),
        _route({"header_regexp": {"Cookie": {"name": "t3cookie",
                 "pattern": rf"(?:^|;\s*)({cookie}=[^;,\s]+)(?:;|$)"}}},
               _proxy(backend, authority, cookie, keep_cookie=True)),
        _route({}, _proxy(backend, authority, cookie)),
    ]
    admin = f"unix//run/orca-t3-https-{slug}/admin.sock"
    return {"admin": {"listen": admin, "config": {"persist": False}},
            "apps": {"tls": {"certificates": {"load_files": [{"certificate": CERT + ".crt", "key": CERT + ".key"}]}},
                     "http": {"servers": {"isolated": {"listen": [f"tcp4/0.0.0.0:{port}"],
                             "protocols": ["h1", "h2"], "automatic_https": {"disable": True},
                             "tls_connection_policies": [{"default_sni": PUBLIC_IP}], "routes": routes}}}}}


def units(slug, config):
    if not host.SLUG_RE.fullmatch(slug):
        raise ValueError("Invalid T3 listener identity")
    stem = "orca-t3-https-" + slug
    runtime = "orca-tenant-" + slug + ".service"
    reload_args = f"{CADDY} reload --force --address unix//run/{stem}/admin.sock --config {config}"
    return {
        stem + ".service": f"""[Unit]
Description=HTTPS for isolated T3 {slug}
After={runtime} orca-egress-guard.service
Requires={runtime}

[Service]
User=caddy-orca
Group=caddy-orca
RuntimeDirectory={stem}
RuntimeDirectoryMode=0700
Environment=GOMAXPROCS=2
Environment=HOME=/run/{stem}
ExecStart={CADDY} run --config {config}
ExecReload={reload_args}
Restart=on-failure
RestartSec=5s
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
CapabilityBoundingSet=
UMask=0077
MemoryMax=128M
TasksMax=64

[Install]
WantedBy=multi-user.target
""",
        stem + "-cert.path": f"""[Unit]
Description=Watch renewed T3 IP certificate
[Path]
PathChanged={CERT}.crt
PathChanged={CERT}.key
Unit={stem}-cert.service
[Install]
WantedBy=multi-user.target
""",
        stem + "-cert.service": f"""[Unit]
Description=Refresh isolated T3 IP certificate
After={stem}.service
[Service]
Type=oneshot
ExecStart=/usr/bin/systemctl reload {stem}.service
""",
    }


def _tls_probe(port, path, **headers):
    authority = f"{PUBLIC_IP}:{port}"
    conn = http.client.HTTPSConnection(PUBLIC_IP, port, timeout=3)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as raw:
            conn.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=PUBLIC_IP)
            conn.request("GET", path, headers={"Host": authority, **headers})
            resp = conn.getresponse()
            return resp.status, resp.getheader("Location"), resp.read(8192)
    finally:
        conn.close()


def activate(record):
    from t3_reply_rules import disable_reply, enable_reply

    port, slug, uid = record["public_port"], record["slug"], record["uid"]
    if reservations(host.PRIVATE_ROOT).get(port) != slug:
        raise host.OrcaApplyError("t3_port_reservation_conflict")
    state = Path("/var/lib") / ("orca-tenant-" + slug)
    env_id = host._read(state / "home/t3/userdata/environment-id", uid=uid, gid=uid, anchored=True).decode().strip()
    config = Path("/etc") / ("orca-tenant-" + slug) / "t3-https.json"
    host._trusted_directory(config.parent)
    host._write(config, host._encode(render(slug, port, env_id)), mode=0o644)
    host._command("/usr/sbin/runuser", "-u", "caddy-orca", "--", CADDY, "validate", "--config", config)
    names = units(slug, config)
    for name, text in names.items():
        host._install_unit(name, text)
    host._systemctl("daemon-reload")
    for name in names:
        host._loaded_unit(name)
    listener = "orca-t3-https-" + slug
    newly_allowed = enable_reply(slug, port)
    try:
        _start_verified(listener, port, env_id)
    except Exception:
        if newly_allowed:
            host._systemctl("stop", listener + ".service")
            disable_reply(slug, port)
        raise


def _start_verified(listener, port, env_id):
    host._systemctl("start", listener + ".service")
    for attempt in range(18):
        try:
            status, _, body = _tls_probe(port, "/.well-known/t3/environment")
            if (status == 200 and json.loads(body).get("environmentId") == env_id
                    and _tls_probe(port, "/api/projects")[0] == 401
                    and _tls_probe(port, "/api/auth/session", Origin="https://" + PUBLIC_IP)[0] == 403
                    and _tls_probe(port, "/", Host=PUBLIC_IP)[0] == 421
                    and _tls_probe(port, "/_t3/pair")[:2] == (302, "/pair")
                    and _tls_probe(port, "/_tenant/login")[0] == 404):
                break
        except (OSError, ValueError, http.client.HTTPException):
            pass
        if attempt == 17:
            raise host.OrcaApplyError("t3_https_verification_failed")
        time.sleep(0.5)
    host._systemctl("enable", listener + ".service")
    host._systemctl("enable", "--now", listener + "-cert.path")
