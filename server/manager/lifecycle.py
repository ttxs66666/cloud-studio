"""Safe lifecycle controller (start, stop, restart, destroy) for managed isolated studios.

Strict safety boundary:
- ONLY operates on provisioned slugs matching `i-[a-f0-9]{24}` that have a verified
  record under `PRIVATE_ROOT/<slug>/record.json`.
- Refuses to touch primary/unmanaged instances (such as `primary`, `personal`, or any
  non-provisioned systemd unit).
- On `destroy`, stops & disables tenant units, removes gateway publication marker
  (`enabled.d/<slug>.json`), removes the catalog row, cleans up T3 HTTPS listener &
  reply rules if applicable, unmounts and optionally removes the loopback volume &
  state directory, and marks the provisioning job destroyed to free quota & name.
"""
from __future__ import annotations

from contextlib import suppress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

from config import CONFIG, ManagerConfig

SLUG_RE = re.compile(r"^i-[a-f0-9]{24}$")
INSTANCE_ID_RE = re.compile(r"^(i-[a-f0-9]{24})-(orca|t3)$")
ENV = {
    "PATH": "/usr/sbin:/usr/bin",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "SYSTEMD_COLORS": "0",
    "SYSTEMD_PAGER": "cat",
}


class LifecycleError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def parse_managed_instance(instance_id: str) -> tuple[str, str]:
    """Validate and split `i-<24hex>-(orca|t3)` -> `(slug, kind)`."""
    if not isinstance(instance_id, str):
        raise LifecycleError("invalid_instance_id", "无效的实例编号。", 400)
    match = INSTANCE_ID_RE.fullmatch(instance_id.strip())
    if not match:
        raise LifecycleError(
            "unmanaged_instance",
            "仅支持启停或销毁通过一键创建生成的隔离工作室，主工作室受保护不可操作。",
            403,
        )
    return match.group(1), match.group(2)


def default_run(argv: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=timeout,
        env=ENV,
        cwd="/",
    )


class InstanceLifecycle:
    """Executes start / stop / restart / destroy on managed isolated studios."""

    def __init__(
        self,
        *,
        cfg: ManagerConfig = CONFIG,
        run_cmd=None,
        store=None,
        disable_t3_reply=None,
    ):
        self.cfg = cfg
        self.run_cmd = run_cmd or default_run
        self.store = store
        self.disable_t3_reply = disable_t3_reply

    def _systemctl(self, *args: str, check: bool = True, timeout: int = 30) -> str:
        res = self.run_cmd(["/usr/bin/systemctl", "--no-pager", "--no-ask-password", *args], timeout=timeout)
        if check and res.returncode != 0:
            raise LifecycleError("systemctl_failed", f"系统服务操作失败：systemctl {' '.join(args)}", 502)
        return (res.stdout or "").strip()

    def _load_record(self, slug: str, expected_kind: str) -> tuple[Path, dict]:
        record_dir = self.cfg.private_root / slug
        record_file = record_dir / "record.json"
        if not record_file.is_file():
            raise LifecycleError("instance_not_found", "找不到该隔离工作室的管理记录。", 404)
        try:
            record = json.loads(record_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LifecycleError("invalid_record", "实例管理记录损坏，无法继续操作。", 500) from exc
        if record.get("slug") != slug or record.get("kind", "orca") != expected_kind:
            raise LifecycleError("record_mismatch", "实例类型与管理记录不匹配。", 409)
        return record_dir, record

    def service_state(self, slug: str) -> str:
        if not SLUG_RE.fullmatch(slug):
            return "unknown"
        res = self.run_cmd(
            ["/usr/bin/systemctl", "--no-pager", "--no-ask-password", "is-active", f"orca-tenant-{slug}.service"],
            timeout=5,
        )
        out = (res.stdout or "").strip()
        return out if out in ("active", "activating", "inactive", "deactivating", "failed") else "inactive"

    def _t3_units(self, slug: str) -> tuple[str, ...]:
        stem = f"orca-t3-https-{slug}"
        return (f"{stem}-cert.path", f"{stem}-cert.service", f"{stem}.service")

    def _tenant_units(self, slug: str, state_dir: Path) -> tuple[str, ...]:
        stem = f"orca-tenant-{slug}"
        escaped = str(state_dir).lstrip("/").replace("-", r"\x2d").replace("/", "-") + ".mount"
        return (f"{stem}.service", f"{stem}.socket", f"{stem}-egress.service", f"{stem}-egress.socket", escaped)

    def start(self, instance_id: str) -> dict:
        slug, kind = parse_managed_instance(instance_id)
        _, _ = self._load_record(slug, kind)
        stem = f"orca-tenant-{slug}"
        state_dir = self.cfg.managed_state_root / stem
        mount_unit = str(state_dir).lstrip("/").replace("-", r"\x2d").replace("/", "-") + ".mount"
        self._systemctl("start", mount_unit, check=False, timeout=45)
        self._systemctl("start", f"{stem}.socket", check=False)
        self._systemctl("start", f"{stem}-egress.socket", check=False)
        self._systemctl("start", f"{stem}.service", timeout=55)
        if kind == "t3":
            self._systemctl("start", f"orca-t3-https-{slug}.service", check=False)
        return {
            "instanceId": instance_id,
            "slug": slug,
            "kind": kind,
            "action": "start",
            "serviceState": self.service_state(slug),
        }

    def stop(self, instance_id: str) -> dict:
        slug, kind = parse_managed_instance(instance_id)
        _, _ = self._load_record(slug, kind)
        stem = f"orca-tenant-{slug}"
        if kind == "t3":
            self._systemctl("stop", f"orca-t3-https-{slug}.service", check=False)
        self._systemctl("stop", f"{stem}.service", timeout=45)
        self._systemctl("stop", f"{stem}-egress.service", check=False)
        return {
            "instanceId": instance_id,
            "slug": slug,
            "kind": kind,
            "action": "stop",
            "serviceState": self.service_state(slug),
        }

    def restart(self, instance_id: str) -> dict:
        slug, kind = parse_managed_instance(instance_id)
        _, _ = self._load_record(slug, kind)
        stem = f"orca-tenant-{slug}"
        self._systemctl("restart", f"{stem}.service", timeout=55)
        if kind == "t3":
            self._systemctl("restart", f"orca-t3-https-{slug}.service", check=False)
        return {
            "instanceId": instance_id,
            "slug": slug,
            "kind": kind,
            "action": "restart",
            "serviceState": self.service_state(slug),
        }

    def destroy(self, instance_id: str, *, keep_volume: bool = False) -> dict:
        slug, kind = parse_managed_instance(instance_id)
        record_dir, record = self._load_record(slug, kind)
        stem = f"orca-tenant-{slug}"
        state_dir = self.cfg.managed_state_root / stem

        # 1. Remove gateway publication marker first so no new sessions can enter.
        marker = self.cfg.enabled_dir / f"{slug}.json"
        with suppress(FileNotFoundError):
            marker.unlink()

        # 2. Remove row from catalog.json atomically if present.
        self._remove_from_catalog(slug)

        # 3. Stop & disable systemd units (T3 HTTPS + tenant service + sockets + mount).
        units_to_remove: list[str] = []
        if kind == "t3":
            units_to_remove.extend(self._t3_units(slug))
            if self.disable_t3_reply and isinstance(record.get("public_port"), int):
                with suppress(Exception):
                    self.disable_t3_reply(slug, record["public_port"])
        units_to_remove.extend(self._tenant_units(slug, state_dir))

        for unit in units_to_remove:
            self._systemctl("stop", unit, check=False, timeout=45)
            self._systemctl("disable", unit, check=False, timeout=20)
            unit_file = self.cfg.systemd_units_dir / unit
            with suppress(FileNotFoundError):
                unit_file.unlink()

        self._systemctl("daemon-reload", check=False)

        # 4. Clean up runtime/config directories and optionally delete loopback volume.
        for path in (Path("/opt") / stem, Path("/etc") / stem, Path("/run") / stem):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)

        if not keep_volume:
            if state_dir.is_dir():
                shutil.rmtree(state_dir, ignore_errors=True)
            shutil.rmtree(record_dir, ignore_errors=True)
            # Remove dedicated Linux system account if running as root on Linux.
            if sys.platform == "linux" and os.geteuid() == 0:
                self.run_cmd(["/usr/sbin/userdel", f"orca-{slug}"], timeout=15)
                self.run_cmd(["/usr/sbin/groupdel", f"orca-{slug}"], timeout=15)
        else:
            # Keep volume.ext4 under private_root/<slug>/archived-record.json so it won't block new creations.
            archived = record_dir / "destroyed-record.json"
            with suppress(OSError):
                (record_dir / "record.json").replace(archived)

        # 5. Mark job destroyed in provision store so name & quota slot are released.
        if self.store is not None:
            self.store.mark_destroyed(slug, name=record.get("name", ""))

        return {
            "instanceId": instance_id,
            "slug": slug,
            "kind": kind,
            "action": "destroy",
            "destroyed": True,
            "volumeKept": bool(keep_volume),
        }

    def _remove_from_catalog(self, slug: str) -> None:
        catalog = self.cfg.catalog_file
        if not catalog.is_file():
            return
        try:
            doc = json.loads(catalog.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(doc, dict) or not isinstance(doc.get("instances"), list):
            return
        before = len(doc["instances"])
        doc["instances"] = [row for row in doc["instances"] if row.get("tenant") != slug]
        if isinstance(doc.get("agents"), list):
            doc["agents"] = [row for row in doc["agents"] if row.get("tenant") != slug]
        if len(doc["instances"]) == before:
            return
        mode = stat.S_IMODE(catalog.lstat().st_mode)
        tmp = catalog.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        with suppress(OSError):
            os.chmod(tmp, mode)
        tmp.replace(catalog)
