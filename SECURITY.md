# 安全模型与漏洞报告 · Security Policy

[简体中文](#简体中文) | [English](#english)

---

## 简体中文

### 安全模型

Cloud Studio（云端工作室）面向自托管多租户云端 AI 工作区与经认证的 Windows 本机桥接场景，核心安全边界如下：

1. **账号与会话安全 (`server/gateway/`)**：
   - 密码使用 `scrypt`（`N=16384, r=8, p=1`，每用户独立随机盐）存储于 WAL 模式 SQLite 数据库，永不记录或回显明文密码。
   - 会话绑定客户端 `installationId` 并以 SHA-256 哈希存储；访问令牌为短期 HMAC 签名 Bearer Token。
   - 邀请码为一次性使用（`redeem_invite` 原子核销），数据库仅存 SHA-256 哈希。
   - 基于角色的访问控制（`admin` / `member`）保护全部账号 CRUD、邀请码管理及隔离实例编排接口，并始终保留至少一位启用中的管理员。
   - 桌面端记住登录状态经 Windows DPAPI（`DataProtectionScope.CurrentUser`）加密，同时绑定设备安装 ID 与 HTTPS Origin。

2. **实例隔离 (`server/manager/`)**：
   - 隔离工作室（Orca / T3 Code）运行于独立 Linux UID、独立存储卷、独立回环/Unix Socket 及独立凭据下。
   - 生命周期接口（`start`/`stop`/`restart`/`destroy`）严格校验托管实例 ID（`i-<24-hex>-(orca|t3)`），拒绝修改非托管主实例。

3. **PC-Bridge 安全 (`pc-bridge/`)**：
   - Windows 本机守护进程向已授权的 AI 智能体授予当前 Windows 用户权限，**并非沙箱隔离**。
   - 默认授权模式为 **TOTP**（RFC 6238，含时间窗防重放与连续 5 次失败自动锁定）；`hybrid`（本机一键放行+TOTP）与 `off`（显式关闭验证）仅能由本机 Windows 界面控制。
   - 本机敏感凭据（设备令牌、TOTP 密钥）均使用 Windows DPAPI 加密。
   - 高风险操作（`pc_desktop` 截图与键鼠控制）默认关闭，需在本地显式打开开关并受单通道仲裁约束。

### 生产部署加固清单

- 务必在反向代理（Caddy / Nginx）终结 TLS 1.2+，切勿将 `gateway.py`、`manager_service.py` 或 `pc-bridge/relay/server.py` 直接暴露在公网接口。
- 保持 `/etc/cloud-studio/gateway.json`、`/var/lib/cloud-studio/gateway.sqlite3` 及会话密钥文件为最小权限（`chmod 600` / `640`）并归属对应服务用户。
- 切勿将 `config/gateway.json`、`config/manager.json`、`*.sqlite3`、`*.dpapi` 或私钥提交至版本控制（已列入 `.gitignore`）。

### 报告安全漏洞

如发现安全隐患，请通过 GitHub Security Advisories 私密报告，避免在公开 Issue 中披露未修复的利用细节。

---

## English

### Security Model

Cloud Studio (`云端工作室`) is designed for self-hosted, multi-tenant cloud AI workspaces connected to local Windows PCs over authenticated relay tunnels. Key security boundaries:

1. **Account & Session Security (`server/gateway/`)**:
   - Passwords are stored using `scrypt` (`N=16384, r=8, p=1`, random per-user salt) in SQLite with WAL mode; plaintext passwords are never logged or returned.
   - Sessions are bound to a client `installationId` and stored as SHA-256 hashes; access tokens are short-lived HMAC-signed bearer tokens.
   - Invite codes are single-use (`redeem_invite` runs atomically) and stored only as SHA-256 hashes.
   - Role-based access control (`admin` vs `member`) protects all account CRUD, invite management, and isolated instance provisioning/lifecycle endpoints. At least one enabled admin account is always preserved.
   - Desktop remembered sessions are encrypted via Windows DPAPI (`DataProtectionScope.CurrentUser`) bound to both installation ID and HTTPS origin.

2. **Instance Isolation (`server/manager/`)**:
   - Isolated studios (Orca or T3 Code) run under dedicated UIDs, private filesystem volumes, independent loopback/Unix sockets, and separate credentials.
   - Lifecycle operations (`start`, `stop`, `restart`, `destroy`) strictly validate managed instance IDs (`i-<24-hex>-(orca|t3)`) and reject attempts to modify unmanaged primary instances.

3. **PC-Bridge Security (`pc-bridge/`)**:
   - The local Windows backend grants the authorized AI agent the privileges of the current Windows user — it is **not** a sandbox.
   - Default authorization mode is **TOTP** (RFC 6238, anti-replay tracking across recent code windows, automatic lockout after 5 consecutive failures). Optional `hybrid` (local one-click approval + TOTP) and `off` (explicit opt-in) modes are controlled exclusively from the local Windows UI.
   - Sensitive local credentials (device token, TOTP secret) are encrypted with Windows DPAPI.
   - High-risk operations (`pc_desktop` screenshot/mouse/keyboard) are disabled by default and gated by an explicit local toggle plus a single-channel arbiter.

### Hardening Checklist Before Production Deployment

- Terminate TLS 1.2+ on your reverse proxy (Caddy/Nginx) and never expose `gateway.py`, `manager_service.py`, or `pc-bridge/relay/server.py` directly on public interfaces.
- Keep `/etc/cloud-studio/gateway.json`, `/var/lib/cloud-studio/gateway.sqlite3`, and session secret files strictly restricted (`chmod 600` / `640`) to the gateway service user.
- Never commit `config/gateway.json`, `config/manager.json`, `*.sqlite3`, `*.dpapi`, or private keys to version control (all are listed in `.gitignore`).

### Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories rather than opening a public issue.
