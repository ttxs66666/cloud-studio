# 隔离工作室编排与生命周期 · Studio Provisioning & Lifecycle

[简体中文](#简体中文) | [English](#english)

---

## 简体中文

`server/manager/` 负责为 **Orca** 与 **T3 Code** 两种引擎编排隔离工作区，并仅通过本地 Unix Socket（`admin.sock`）向 Cloud Studio 网关提供调用。

> **前置说明**：本仓库不包含 Orca 或 T3 Code 本身的可执行程序与镜像模板；启用一键创建前，需在宿主机上准备好基础运行时模板并在 `/etc/cloud-studio/manager.json` 中正确配置对应路径。

### 支持的模板类型（`kind`）

- **`orca`**：隔离式 Orca 工作室，通过独立路径路由复用主 HTTPS 入口，底层分配独立 `access.sock` 与 `relay.sock`、独立 Linux UID 及独立存储卷。
- **`t3`**：隔离式 T3 Code 工作室，从 `t3PortStart..t3PortEnd` 端口池分配独立 HTTPS 端口，底层配置独立 `orca.sock`、`access.sock`、`relay.sock`、独立 Caddy 入口片段及独立数据卷。

### 创建流程

1. **`preview` (`{ name, kind }`)**：只读预检磁盘余量、可用内存、模板完整性、出站防护与网关服务状态、UID 池以及（针对 `t3`）端口池可用性，不修改宿主机状态。
2. **`create` (`{ name, kind, requestId, password }`)**：按 `requestId` 保证幂等。持久化任务状态（`pending_confirmation` → `queued` → `running` → `succeeded` | `failed`），创建独立用户/存储卷/systemd 单元，向网关注册新工作室与初始账号并刷新目录。
3. **`status` (`{ operationId }`) / `recent` (`{}`)**：安全轮询任务进度，不回显密码或敏感宿主机内部路径。

### 托管生命周期控制

仅由管理器创建的托管工作室（`managed: true` 且 ID 严格匹配 `i-<24-hex>-(orca|t3)`）允许执行生命周期操作：

- **`start`**：启动该工作室对应的 systemd 服务及入口单元。
- **`stop`**：优雅停止运行中的服务，同时保留存储卷与账号数据。
- **`restart`**：重启该工作室服务。
- **`destroy`**：停止并禁用对应 systemd 单元，清理单元文件与反代配置，从目录与网关注销，移除存储卷（除非传入 `keepVolume: true`），并将创建记录标记为 `destroyed` 以便复用显示名。

若对非托管主实例（例如 `primary-orca`）发起生命周期修改，管理器将直接返回 `403` 拒绝。

---

## English

`server/manager/` automates isolated workspace provisioning for both **Orca** and **T3 Code** engines, exposed exclusively over a local Unix socket (`admin.sock`) to the Cloud Studio gateway.

> **Prerequisite**: This repository does not bundle Orca or T3 Code runtime binaries or templates. Prepare your host runtimes and configure their paths in `/etc/cloud-studio/manager.json` before enabling one-click isolated provisioning.

### Supported Templates (`kind`)

- **`orca`**: Isolated Orca studio sharing the primary HTTPS origin via a per-instance shell route, backed by dedicated `access.sock` and `relay.sock` sockets, a dedicated Linux UID, and an isolated storage volume.
- **`t3`**: Isolated T3 Code studio allocated an approved HTTPS port from `t3PortStart..t3PortEnd`, backed by dedicated `orca.sock`, `access.sock`, and `relay.sock` sockets, its own Caddy ingress config, and an isolated data volume.

### Provisioning Flow

1. **`preview` (`{ name, kind }`)**: Checks disk headroom, available memory, template files, egress guard, egress socket, gateway unit health, UID pool availability, and (for `t3`) port pool availability without mutating host state.
2. **`create` (`{ name, kind, requestId, password }`)**: Idempotent by `requestId`. Persists a job record (`pending_confirmation` -> `queued` -> `running` -> `succeeded` | `failed`), provisions isolated user/volume/systemd units, registers the new studio and initial account with the gateway, and refreshes the catalog.
3. **`status` (`{ operationId }`) / `recent` (`{}`)**: Polls job progress safely without exposing passwords or internal host paths.

### Managed Lifecycle Actions

Only studios created by the manager (`managed: true`, ID matching `i-<24-hex>-(orca|t3)`) accept lifecycle actions:

- **`start`**: Starts the studio's systemd service and ingress unit (if applicable).
- **`stop`**: Stops the running service cleanly while keeping the storage volume and account intact.
- **`restart`**: Restarts the studio service.
- **`destroy`**: Stops and disables the systemd units, removes unit files and ingress configuration, unregisters the instance from the catalog/gateway, removes the storage volume (unless `keepVolume: true`), and marks the creation job `destroyed` so the display name can be reused.

Unmanaged primary studios (e.g. `primary-orca`) are strictly rejected with `403` if passed to lifecycle endpoints.
