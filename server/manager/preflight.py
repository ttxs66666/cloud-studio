"""Read-only host checks for the Cloud Studio isolated Orca and T3 templates."""
import json
from pathlib import Path
import shutil
import subprocess

from config import CONFIG, GIB

VOLUME_BYTES = CONFIG.volume_bytes
MIN_FREE_BYTES = CONFIG.min_free_bytes
MEMORY_LIMIT_BYTES = CONFIG.memory_limit_bytes


def t3_port_capacity(root=Path("/")):
    """Count configured, unreserved ports from a read-only socket snapshot."""
    from orca_apply import PRIVATE_ROOT
    from t3_ingress import GATEWAY_CONFIG, unreserved_ports

    candidates = set(unreserved_ports(root / PRIVATE_ROOT.relative_to("/"),
                                      config_path=root / GATEWAY_CONFIG.relative_to("/")))
    if not candidates:
        return 0
    for family in ("tcp", "tcp6"):
        try:
            lines = (root / "proc/net" / family).read_text(encoding="ascii").splitlines()
        except FileNotFoundError:
            if family == "tcp6":
                continue
            raise
        for line in lines[1:]:
            local_address = line.split()[1]
            candidates.discard(int(local_address.rsplit(":", 1)[1], 16))
    return len(candidates)


def read_state(root=Path("/"), unit_state=None, *, kind="orca"):
    if unit_state is None:
        def unit_state(unit):
            result = subprocess.run(["systemctl", "is-active", unit], capture_output=True,
                                    timeout=4, check=False, text=True)
            return result.returncode == 0 and result.stdout.strip() == "active"

    tmpl_rel = CONFIG.orca_template_root.as_posix().lstrip("/")
    files = (f"{tmpl_rel}/host/launch_tenant.py", f"{tmpl_rel}/runtime/tenant_init.py",
             f"{tmpl_rel}/runtime/instance.json", f"{tmpl_rel}/programs/claude")
    if kind == "t3":
        from t3_runtime import t3_assets_available
    units = (CONFIG.egress_guard_unit, CONFIG.egress_socket_unit, CONFIG.gateway_unit)
    meminfo = (root / "proc/meminfo").read_text(encoding="ascii").splitlines()
    memory = next(int(line.split()[1]) * 1024 for line in meminfo if line.startswith("MemAvailable:"))
    return {
        "diskFreeBytes": shutil.disk_usage(root / "var/lib").free,
        "memoryAvailableBytes": memory,
        "templateFilesPresent": (t3_assets_available(root) if kind == "t3"
                                 else all((root / name).is_file() for name in files)),
        "exitGuardActive": unit_state(units[0]),
        "isolatedEgressSocketActive": unit_state(units[1]),
        "accountGatewayActive": unit_state(units[2]),
    }


def isolated_orca_review(host):
    """These checks qualify the host only; the new instance still needs an isolated launch and acceptance."""
    checks = {
        "diskHeadroom": host["diskFreeBytes"] >= MIN_FREE_BYTES,
        "memoryHeadroom": host["memoryAvailableBytes"] >= MEMORY_LIMIT_BYTES,
        "templateFiles": host["templateFilesPresent"],
        "exitGuard": host["exitGuardActive"],
        "egressSocket": host["isolatedEgressSocketActive"],
        "accountGateway": host["accountGatewayActive"],
    }
    return {
        "existingTemplateChecks": checks,
        "volumeBytes": VOLUME_BYTES,
        "memoryLimitBytes": MEMORY_LIMIT_BYTES,
        "diskFreeBytes": host["diskFreeBytes"],
        "memoryAvailableBytes": host["memoryAvailableBytes"],
    }


if __name__ == "__main__":
    print(json.dumps(isolated_orca_review(read_state())))
