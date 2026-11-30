# 系统架构与信任边界 · Architecture Overview

[简体中文](#简体中文) | [English](#english)

---

## 简体中文

Cloud Studio（云端工作室）将用户认证、多工作室隔离编排与本地 Windows 电脑桥接清晰划分为四个子系统：

```mermaid
flowchart LR
    Desktop["Windows 桌面客户端\n(CloudStudio.exe · WebView2 + Vue 3)"]
    LocalPC["Windows 本机后端\n(pc-bridge/local-backend)"]
    Proxy["TLS 反向代理\n(Caddy / Nginx)"]
    Gateway["认证与路由网关\n(server/gateway · SQLite)"]
    Manager["隔离实例管理器\n(server/manager · Unix Socket)"]
    Relay["PC-Bridge 中继 v2\n(pc-bridge/relay)"]
    Studios["隔离工作室 (Orca / T3 Code)\n+ Cloud MCP Server"]

    Desktop -- "HTTPS /_tenant/* & /_access/*" --> Proxy --> Gateway
    LocalPC -- "WSS Protocol v2 (控制流 + 数据流)" --> Proxy --> Relay
    Gateway -- "Unix Socket (admin.sock)" --> Manager
    Manager -- "systemd + 独立存储卷" --> Studios
    Studios -- "Cloud MCP (13 个工具)" --> Relay
```

### 核心信任边界

1. **客户端构建零内置凭据**：社区版构建不含任何私密服务器地址或内置密钥。记住登录的会话加密存储在 Windows DPAPI（`CurrentUser`）中，短期 Bearer 访问令牌仅存于 C# 原生进程内存（不暴露给 WebView2 JS）。
2. **网关作为固定路由边界**：`server/gateway/gateway.py` 校验所有上游地址（仅允许回环 HTTP 或固定 Unix Socket），执行 RBAC 鉴权（`admin` / `member`），拒绝路径穿越或任意代理目标。
3. **特权管理器隔离于本地 Unix Socket 之后**：`server/manager/manager_service.py` 仅在 `/run/cloud-studio-manager/admin.sock` 上向 `cloud-studio-gw` 用户组开放调用，负责资源预检、创建隔离 Orca/T3 工作室，并将 `start`/`stop`/`restart`/`destroy` 严格限制在托管工作室 ID（`i-<24-hex>-(orca|t3)`）范围内。
4. **显式本机授权**：云端 AI 智能体无法访问用户的 Windows 电脑，除非本机守护进程已主动建立出站连接并在本地授予权限（`totp`、`hybrid` 或显式开启的 `off`）。

---

## English

Cloud Studio (`云端工作室`) separates user authentication, multi-studio orchestration, and local-PC bridging into four subsystems:

- **Windows Desktop Client (`desktop/`)**: Native `.NET 4.8` + `WebView2` + Vue 3 shell (Simplified Chinese UI) talking to the HTTPS gateway via `/_tenant/*` and `/_access/*`.
- **Auth & Routing Gateway (`server/gateway/`)**: SQLite-backed dynamic account store, session/invite management, RBAC enforcement, and fixed-upstream proxying.
- **Isolated Instance Manager (`server/manager/`)**: Privileged `root` service listening only on `/run/cloud-studio-manager/admin.sock` (group-accessible to `cloud-studio-gw`), performing preflight checks and managing isolated Orca/T3 studios.
- **PC-Bridge & Cloud MCP (`pc-bridge/`)**: Outbound-only Protocol v2 WebSocket relay connecting cloud AI agents (13 curated MCP tools) to an explicitly authorized Windows local backend.

### Key Trust Boundaries

1. **Zero secrets in client builds**: Community builds contain no embedded credentials or private origins. Sessions live in Windows DPAPI (`CurrentUser`), while short-lived bearer access tokens stay in native C# memory (never exposed to WebView2 JS).
2. **Gateway as fixed-route boundary**: `server/gateway/gateway.py` validates every upstream (loopback HTTP or fixed Unix socket), enforces RBAC (`admin` vs `member`), and rejects path traversal or arbitrary proxy targets.
3. **Privileged manager behind Unix socket**: `server/manager/manager_service.py` gates `start`/`stop`/`restart`/`destroy` strictly to managed studio IDs (`i-<24-hex>-(orca|t3)`), refusing mutations against unmanaged primary studios.
4. **Explicit local-PC authorization**: Cloud AI agents cannot execute commands or read files on a user's Windows PC until the local backend connects outbound and grants authorization (`totp`, `hybrid`, or explicit `off`).
