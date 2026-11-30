"""Centralized, zero-hardcode configuration loader for the Cloud Studio instance manager."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

GIB = 1024 ** 3


@dataclass(frozen=True)
class ManagerConfig:
    public_origin: str = "https://studio.example.com"
    public_host: str = "studio.example.com"
    state_dir: Path = Path("/var/lib/cloud-studio-manager")
    private_root: Path = Path("/var/lib/cloud-studio-isolated")
    managed_state_root: Path = Path("/var/lib")
    catalog_file: Path = Path("/etc/cloud-studio/catalog.json")
    creators_file: Path = Path("/etc/cloud-studio/creators.json")
    enabled_dir: Path = Path("/etc/cloud-studio/enabled.d")
    gateway_config: Path = Path("/etc/cloud-studio/gateway.json")
    gateway_db: Path = Path("/var/lib/cloud-studio/gateway.sqlite3")
    socket_path: str = "/run/cloud-studio-manager/admin.sock"
    systemd_units_dir: Path = Path("/etc/systemd/system")
    orca_template_root: Path = Path("/opt/cloud-studio-template")
    orca_manifest_file: Path = Path("/etc/cloud-studio/template-manifest.json")
    t3_release_dir: Path = Path("/opt/t3code/current")
    t3_integration_dir: Path = Path("/opt/cloud-studio/t3-integration")
    caddy_binary: str = "/usr/bin/caddy"
    caddy_user: str = "caddy"
    caddy_uid: int = 994
    tls_cert_prefix: str = "/etc/cloud-studio/certs/studio"
    uplink_interface: str = "eth0"
    gateway_upstream: str = "127.0.0.1:18468"
    gateway_uid: int = 1102
    gateway_gid: int = 1102
    ingress_gid: int = 981
    egress_uid: int = 20041
    uid_pool_start: int = 30000
    uid_pool_end: int = 31000
    volume_bytes: int = 8 * GIB
    spare_bytes: int = 12 * GIB
    memory_limit_bytes: int = 2 * GIB
    tenant_limit: int = 8
    t3_port_start: int = 28443
    t3_port_end: int = 28451
    egress_guard_unit: str = "cloud-studio-egress-guard.service"
    egress_socket_unit: str = "cloud-studio-tenant-egress.socket"
    gateway_unit: str = "cloud-studio-gateway.service"
    t3_settings_file: Path = Path("/var/lib/cloud-studio/t3/userdata/settings.json")
    orca_data_dir: Path = Path("/var/lib/cloud-studio/orca/data")

    @property
    def uid_pool(self) -> range:
        return range(self.uid_pool_start, self.uid_pool_end)

    @property
    def t3_public_ports(self) -> range:
        return range(self.t3_port_start, self.t3_port_end)

    @property
    def min_free_bytes(self) -> int:
        return self.volume_bytes + self.spare_bytes


def load_config(path: str | Path | None = None) -> ManagerConfig:
    """Load manager.json from explicit path, env var, or default fallback."""
    candidates = []
    if path is not None:
        candidates.append(Path(path))
    env_path = os.environ.get("CLOUD_STUDIO_MANAGER_CONFIG")
    if env_path:
        candidates.append(Path(env_path))
    candidates.append(Path("/etc/cloud-studio/manager.json"))

    raw = {}
    for candidate in candidates:
        if candidate.is_file():
            raw = json.loads(candidate.read_text(encoding="utf-8"))
            break

    origin = str(raw.get("publicOrigin", ManagerConfig.public_origin)).rstrip("/")
    parsed_host = urlsplit(origin).hostname or ManagerConfig.public_host
    public_host = str(raw.get("publicHost", parsed_host))

    def _p(key: str, default: Path) -> Path:
        val = raw.get(key)
        return Path(val) if isinstance(val, str) and val.strip() else default

    def _i(key: str, default: int) -> int:
        val = raw.get(key)
        return int(val) if isinstance(val, int) and not isinstance(val, bool) else default

    def _s(key: str, default: str) -> str:
        val = raw.get(key)
        return val.strip() if isinstance(val, str) and val.strip() else default

    return ManagerConfig(
        public_origin=origin,
        public_host=public_host,
        state_dir=_p("stateDir", ManagerConfig.state_dir),
        private_root=_p("privateRoot", ManagerConfig.private_root),
        managed_state_root=_p("managedStateRoot", ManagerConfig.managed_state_root),
        catalog_file=_p("catalogFile", ManagerConfig.catalog_file),
        creators_file=_p("creatorsFile", ManagerConfig.creators_file),
        enabled_dir=_p("enabledDir", ManagerConfig.enabled_dir),
        gateway_config=_p("gatewayConfig", ManagerConfig.gateway_config),
        gateway_db=_p("gatewayDb", ManagerConfig.gateway_db),
        socket_path=_s("socketPath", ManagerConfig.socket_path),
        systemd_units_dir=_p("systemdUnitsDir", ManagerConfig.systemd_units_dir),
        orca_template_root=_p("orcaTemplateRoot", ManagerConfig.orca_template_root),
        orca_manifest_file=_p("orcaManifestFile", ManagerConfig.orca_manifest_file),
        t3_release_dir=_p("t3ReleaseDir", ManagerConfig.t3_release_dir),
        t3_integration_dir=_p("t3IntegrationDir", ManagerConfig.t3_integration_dir),
        caddy_binary=_s("caddyBinary", ManagerConfig.caddy_binary),
        caddy_user=_s("caddyUser", ManagerConfig.caddy_user),
        caddy_uid=_i("caddyUid", ManagerConfig.caddy_uid),
        tls_cert_prefix=_s("tlsCertPrefix", ManagerConfig.tls_cert_prefix),
        uplink_interface=_s("uplinkInterface", ManagerConfig.uplink_interface),
        gateway_upstream=_s("gatewayUpstream", ManagerConfig.gateway_upstream),
        gateway_uid=_i("gatewayUid", ManagerConfig.gateway_uid),
        gateway_gid=_i("gatewayGid", ManagerConfig.gateway_gid),
        ingress_gid=_i("ingressGid", ManagerConfig.ingress_gid),
        egress_uid=_i("egressUid", ManagerConfig.egress_uid),
        uid_pool_start=_i("uidPoolStart", ManagerConfig.uid_pool_start),
        uid_pool_end=_i("uidPoolEnd", ManagerConfig.uid_pool_end),
        volume_bytes=_i("volumeBytes", ManagerConfig.volume_bytes),
        spare_bytes=_i("spareBytes", ManagerConfig.spare_bytes),
        memory_limit_bytes=_i("memoryLimitBytes", ManagerConfig.memory_limit_bytes),
        tenant_limit=_i("tenantLimit", ManagerConfig.tenant_limit),
        t3_port_start=_i("t3PortStart", ManagerConfig.t3_port_start),
        t3_port_end=_i("t3PortEnd", ManagerConfig.t3_port_end),
        egress_guard_unit=_s("egressGuardUnit", ManagerConfig.egress_guard_unit),
        egress_socket_unit=_s("egressSocketUnit", ManagerConfig.egress_socket_unit),
        gateway_unit=_s("gatewayUnit", ManagerConfig.gateway_unit),
        t3_settings_file=_p("t3SettingsFile", ManagerConfig.t3_settings_file),
        orca_data_dir=_p("orcaDataDir", ManagerConfig.orca_data_dir),
    )


CONFIG = load_config()
