"""Local privilege-separated broker for one-click studio provisioning & lifecycle management.

Supports:
- One-click isolated Orca AND isolated T3 Code provisioning (`preview`, `create`, `status`, `recent`)
- Safe managed lifecycle controls (`start`, `stop`, `restart`, `destroy`)
- Maintenance retry of failed jobs (`--retry-failed`)
- Dynamic authorization via gateway SQLite admin role OR static `creators.json`
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import hmac
import inspect
import json
import os
from pathlib import Path
import re
import secrets
import socket
import socketserver
import sqlite3
import stat
import struct
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parent))
from config import CONFIG, ManagerConfig
from creation_plan import plan_creation
from lifecycle import InstanceLifecycle, LifecycleError
from preflight import isolated_orca_review, read_state, t3_port_capacity
from provision_jobs import ProvisionConflict, ProvisionJobStore, ProvisionState

STATE = CONFIG.state_dir
CATALOG = CONFIG.catalog_file
CREATORS = CONFIG.creators_file
ENABLED = CONFIG.enabled_dir
SOCKET = CONFIG.socket_path
GATEWAY_UID = CONFIG.gateway_uid
GATEWAY_GID = CONFIG.gateway_gid
EXECUTOR = "cloud-studio-v3"
PEERCRED = struct.Struct("3i")
OPERATION_ID = re.compile("[0-9a-f]{32}")
LIFECYCLE_ACTIONS = frozenset(("start", "stop", "restart", "destroy"))


def verifier(password, salt):
    key = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32, maxmem=64 * 1024 * 1024)
    return f"scrypt$16384$8$1${salt.hex()}${key.hex()}"


def job_summary(job):
    return {
        "operationId": job.operation_id,
        "instanceId": job.instance_id,
        "name": job.plan.name,
        "kind": job.plan.kind,
        "username": job.slug,
        "state": job.state.value,
        "failureCode": job.failure_code or "",
    }


def _call_host_review(host_review, kind: str):
    sig = inspect.signature(host_review)
    if len(sig.parameters) >= 1:
        return host_review(kind)
    return host_review()


class Manager:
    def __init__(
        self,
        database,
        catalog,
        creators,
        host_review,
        apply,
        *,
        port_capacity=t3_port_capacity,
        lifecycle: InstanceLifecycle | None = None,
        cfg: ManagerConfig = CONFIG,
    ):
        self.database, self.catalog, self.creators = database, catalog, creators
        self.host_review, self.apply = host_review, apply
        self.port_capacity = port_capacity
        self.cfg = cfg
        self.store = ProvisionJobStore(database, tenant_limit=cfg.tenant_limit)
        self.lifecycle = lifecycle or InstanceLifecycle(cfg=cfg, store=self.store)
        if self.lifecycle.store is None:
            self.lifecycle.store = self.store
        self.wake = threading.Event()
        self.stopping = threading.Event()

    def _authorized(self, account: str) -> bool:
        if not isinstance(account, str) or not account:
            return False
        return account in self.creators()

    def process(self, account, action, data):
        if not self._authorized(account):
            raise PermissionError()
        if not isinstance(data, dict):
            raise ValueError("参数格式无效。")

        if action == "recent" and not data:
            with closing(sqlite3.connect(self.database)) as db:
                ids = db.execute(
                    "SELECT operation_id FROM provision_jobs WHERE owner_id=? ORDER BY rowid DESC LIMIT 20",
                    (account,),
                ).fetchall()
            return {"jobs": [job_summary(self.store.get_job(row[0], owner_id=account)) for row in ids]}

        if action == "status" and set(data) == {"operationId"}:
            if not isinstance(data["operationId"], str) or not OPERATION_ID.fullmatch(data["operationId"]):
                raise ValueError("无效的操作编号。")
            return job_summary(self.store.get_job(data["operationId"], owner_id=account))

        if action in LIFECYCLE_ACTIONS:
            return self._process_lifecycle(action, data)

        fields = {"name"} if action == "preview" else {"name", "requestId", "password"}
        if action not in ("preview", "create") or set(data) not in (fields, fields | {"kind"}):
            raise ValueError("不支持此创建操作。")

        kind = data.get("kind")
        if kind is None:
            if action == "create":
                rid = data["requestId"]
                if isinstance(rid, str) and OPERATION_ID.fullmatch(rid):
                    kind = self.store.submission_kind(account, rid) or "orca"
                else:
                    kind = "orca"
            else:
                kind = "orca"
        if kind not in ("orca", "t3"):
            raise ValueError("工作室模板仅支持 orca 或 t3。")

        if action == "create":
            rid, password = data["requestId"], data["password"]
            if not isinstance(rid, str) or not OPERATION_ID.fullmatch(rid):
                raise ValueError("创建请求编号无效。")
            if not isinstance(password, str) or not 12 <= len(password) <= 128 or not password.isprintable():
                raise ValueError("请使用 12 至 128 个可显示字符作为新工作室密码。")

        rows = self.catalog()["instances"]
        plan = plan_creation(
            dict(name=data["name"], kind=kind, isolation="isolated", sharedAgentIds=[]),
            {"instances": rows if action == "preview" else [], "agents": []},
            set(),
        )

        if action == "preview":
            if kind == "t3":
                self.require_t3_port()
            return {"name": plan.name, "kind": plan.kind, **_call_host_review(self.host_review, kind)}

        existing = dict(existing_slugs={row["tenant"] for row in rows}, existing_names=[row["name"] for row in rows])
        previous = self.store.submission_verifier(account, rid)
        if kind == "t3" and previous is None:
            self.require_t3_port()
        proposed = self.password_verifier(password, previous)
        job, saved = self.store.submit_job(plan, account, rid, proposed, **existing)
        if not hmac.compare_digest(saved, proposed):
            self.password_verifier(password, saved)
            if job.state == ProvisionState.PENDING_CONFIRMATION:
                job, _ = self.store.submit_job(plan, account, rid, saved, **existing)
        if job.state == ProvisionState.QUEUED:
            self.wake.set()
        return job_summary(job)

    def _process_lifecycle(self, action: str, data: dict) -> dict:
        allowed = {"instanceId", "keepVolume"} if action == "destroy" else {"instanceId"}
        if "instanceId" not in data or not set(data) <= allowed:
            raise ValueError("缺少或包含无效的实例控制参数。")
        instance_id = data["instanceId"]
        if action == "start":
            return self.lifecycle.start(instance_id)
        if action == "stop":
            return self.lifecycle.stop(instance_id)
        if action == "restart":
            return self.lifecycle.restart(instance_id)
        if action == "destroy":
            keep_vol = data.get("keepVolume", False)
            if type(keep_vol) is not bool:
                raise ValueError("keepVolume 必须为布尔值。")
            return self.lifecycle.destroy(instance_id, keep_volume=keep_vol)
        raise ValueError("不支持的实例生命周期操作。")

    def require_t3_port(self):
        if not self.port_capacity():
            raise ProvisionConflict("隔离 T3 的专用端口已用完。")

    def retry_failed(self, operation_id):
        if not isinstance(operation_id, str) or not OPERATION_ID.fullmatch(operation_id):
            raise ValueError("无效的操作编号。")
        job = self.store.get_maintenance_job(operation_id)
        if not self._authorized(job.owner_id):
            raise PermissionError()
        if job.state != ProvisionState.FAILED:
            raise ProvisionConflict("只能重试失败的作业。")
        try:
            (self.cfg.enabled_dir / (job.slug + ".json")).lstat()
        except FileNotFoundError:
            pass
        else:
            raise ProvisionConflict("此实例已经发布，不能重新分配。")
        rows = self.catalog()["instances"]
        job = self.store.retry_failed_job(
            operation_id,
            owner_id=job.owner_id,
            existing_slugs={row["tenant"] for row in rows},
            existing_names=[row["name"] for row in rows],
        )
        self.wake.set()
        return job_summary(job)

    @staticmethod
    def password_verifier(password, previous):
        salt = bytes.fromhex(previous.split("$")[-2]) if previous else secrets.token_bytes(16)
        proposed = verifier(password, salt)
        if previous and not hmac.compare_digest(previous, proposed):
            raise ProvisionConflict("这个请求已使用另一个密码，原密码仍然有效。")
        return proposed

    def execute(self, claim):
        try:
            with closing(sqlite3.connect(self.database)) as db:
                saved = db.execute(
                    "SELECT verifier FROM local_verifiers WHERE operation=?",
                    (claim.job.operation_id,),
                ).fetchone()
            if saved is None or not self._authorized(claim.job.owner_id):
                raise PermissionError()
            self.apply(claim.job, saved[0])
        except Exception as error:
            code = getattr(error, "code", "provision_failed")
            if not isinstance(code, str) or not re.fullmatch("[a-z][a-z0-9_]{0,63}", code):
                code = "provision_failed"
            self.store.finish_job(claim, ProvisionState.FAILED, failure_code=code)
            print(f"operation={claim.job.operation_id} outcome={code}", file=sys.stderr, flush=True)
        else:
            self.store.finish_job(claim, ProvisionState.SUCCEEDED)

    def work(self):
        for claim in self.store.list_running_claims(executor_id=EXECUTOR):
            self.execute(claim)
        while not self.stopping.is_set():
            self.wake.clear()
            if self.stopping.is_set():
                break
            claim = self.store.claim_next_job(executor_id=EXECUTOR)
            if claim:
                self.execute(claim)
            else:
                self.wake.wait()

    def stop(self):
        self.stopping.set()
        self.wake.set()


def peer_uid(connection):
    if sys.platform != "linux" or connection.family != socket.AF_UNIX:
        raise PermissionError()
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEERCRED.size)
    uid = PEERCRED.unpack(credentials)[1]
    if uid not in (0, GATEWAY_UID):
        raise PermissionError()
    return uid


def dispatch(manager, uid, message):
    if not isinstance(message, dict):
        raise ValueError()
    if uid == 0 and set(message) == {"maintenance", "operationId"} and message["maintenance"] == "retry-failed":
        return manager.retry_failed(message["operationId"])
    if uid == GATEWAY_UID and set(message) == {"account", "action", "params"}:
        return manager.process(message["account"], message["action"], message["params"])
    raise PermissionError()


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(60)
        try:
            uid = peer_uid(self.connection)
            wire = self.rfile.readline(8193)
            if len(wire) > 8192 or not wire.endswith(b"\n"):
                raise ValueError()
            result = dispatch(self.server.manager, uid, json.loads(wire))
            reply = {"ok": True, "result": result}
        except PermissionError:
            reply = {"ok": False, "status": 403, "message": "此账号没有实例管理权限。"}
        except LifecycleError as exc:
            reply = {"ok": False, "status": exc.status, "message": exc.message}
        except (ValueError, LookupError) as exc:
            message = str(exc)
            reply = {
                "ok": False,
                "status": 409 if isinstance(exc, ProvisionConflict) else 400,
                "message": message if message and message[0] >= "\u4e00" and len(message) <= 100 else "无法处理此请求。",
            }
        except Exception:
            reply = {"ok": False, "status": 503, "message": "实例管理服务暂时不可用。"}
        try:
            self.wfile.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass


def read_root_config(path, *, group=None, limit=262144):
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o022:
        raise PermissionError()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        modes = (0o640,) if group is not None else (0o600, 0o640)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) not in modes
            or (group is not None and info.st_gid != group)
            or not 0 < info.st_size <= limit
        ):
            raise PermissionError()
        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError()
        return json.loads(raw)


def read_creators():
    """Return active creator account IDs from static creators.json + gateway SQLite admins."""
    allowed: set[str] = set()
    if CREATORS.is_file():
        value = read_root_config(CREATORS, group=GATEWAY_GID, limit=8192)
        if isinstance(value, list) and all(isinstance(item, str) and item for item in value):
            allowed.update(value)
    if CONFIG.gateway_db.is_file():
        try:
            with closing(sqlite3.connect(CONFIG.gateway_db.as_uri() + "?mode=ro", uri=True, timeout=2.0)) as db:
                rows = db.execute("SELECT account_id FROM accounts WHERE role='admin' AND enabled=1").fetchall()
                allowed.update(row[0] for row in rows if isinstance(row[0], str) and row[0])
        except sqlite3.Error:
            pass
    return sorted(allowed)


def retry_from_root(operation_id):
    if sys.platform != "linux" or os.geteuid() != 0 or not OPERATION_ID.fullmatch(operation_id):
        raise SystemExit("Run as Linux root with a valid failed operation ID")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(10)
        client.connect(SOCKET)
        client.sendall(json.dumps({"maintenance": "retry-failed", "operationId": operation_id}).encode() + b"\n")
        with client.makefile("rb") as stream:
            reply = json.loads(stream.readline(64000))
    if reply.get("ok") is not True:
        raise SystemExit(reply.get("message", "Unable to retry the operation"))
    print(json.dumps(reply["result"], ensure_ascii=False))


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--retry-failed":
        return retry_from_root(sys.argv[2])
    if (
        sys.platform != "linux"
        or os.getuid() != 0
        or os.environ.get("LISTEN_PID") != str(os.getpid())
        or os.environ.get("LISTEN_FDS") != "1"
    ):
        raise SystemExit("Requires the dedicated systemd socket")
    os.umask(0o077)
    fd = socket.socket(fileno=3)
    if fd.family != socket.AF_UNIX or fd.getsockname() != SOCKET or not fd.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
        raise SystemExit("Unexpected socket")
    address = os.lstat(SOCKET)
    if not stat.S_ISSOCK(address.st_mode) or (address.st_uid, address.st_gid, stat.S_IMODE(address.st_mode)) != (
        0,
        GATEWAY_GID,
        0o660,
    ):
        raise SystemExit("Untrusted manager socket permissions")
    from orca_apply import apply_isolated_instance
    from t3_reply_rules import disable_reply

    lifecycle = InstanceLifecycle(cfg=CONFIG, disable_t3_reply=disable_reply)
    manager = Manager(
        STATE / "jobs.sqlite3",
        lambda: read_root_config(CATALOG),
        read_creators,
        lambda kind="orca": isolated_orca_review(read_state(kind=kind)),
        apply_isolated_instance,
        lifecycle=lifecycle,
        cfg=CONFIG,
    )
    with socketserver.UnixStreamServer(SOCKET, Handler, bind_and_activate=False) as server:
        server.socket.close()
        server.socket, server.manager = fd, manager

        def run_worker():
            try:
                manager.work()
            except Exception:
                server.shutdown()

        threading.Thread(target=run_worker, daemon=True).start()
        server.serve_forever()
    raise SystemExit("Instance worker stopped")


if __name__ == "__main__":
    main()
