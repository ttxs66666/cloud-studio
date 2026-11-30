# Windows 桌面客户端 · Cloud Studio Desktop Client (Windows)

[简体中文](#简体中文) | [English](#english)

---

## 简体中文

**Cloud Studio（云端工作室）** 的原生 Windows 桌面端（`.NET Framework 4.8` + `WebView2` + Vue 3）。

> **语言与平台提示**：
> - 桌面端界面文案目前为**简体中文**，英文界面（`i18n`）尚未实现。
> - 当前仅支持 **Windows 10 / 11（x64）**，暂未提供 macOS / Linux 版本、预编译安装包或 SSH 一键装机向导。

### 主要功能

- **动态服务器接入**：社区版无需硬编码服务器地址，登录页可直接填写并切换任意已部署的 Cloud Studio HTTPS 网关（也可在构建时通过 `-Config public-auth.json` 预绑定）。
- **账号登录、一次性邀请码注册与自助改密**：
  - 登录页支持 **账号登录** 与 **邀请码注册** 切换。
  - 记住登录的会话使用 Windows DPAPI（`CurrentUser`）本地加密，并与设备安装 ID 和服务器 Origin 绑定。
  - 支持在 **设置 → 账号安全** 中自助修改密码（自动吊销其他设备的旧会话）。
- **管理中心 (`管理中心`)**：
  - 统一展示 **工作室**、**AI 成员**、**电脑** 与 **账号管理**。
  - **隔离工作室创建**：支持 **Orca** 与 **T3 Code** 模板选择、创建前资源预检及幂等创建。
  - **卡片级生命周期控制**：支持对受管隔离工作室直接执行启动、停止、重启或销毁。
  - **动态账号与邀请码管理**：支持新增/停用/启用/删除子账号、切换角色（`admin`/`member`）、重置密码（仅展示一次）、强制下线会话、签发/撤销一次性邀请码及查看审计日志。
- **内嵌本机桥接 (`pc-bridge/local-backend`)**：
  - 原地运行 `--onedir` 打包的本机守护进程，支持 `totp`、`hybrid` 与 `off` 三种授权模式。

### 构建环境

- Windows 10 / 11 (x64)
- [.NET 8 SDK](https://dotnet.microsoft.com/)（通过引用程序集编译 `net48` 目标）
- Microsoft Edge WebView2 Runtime（Windows 11 默认预装）
- 可选：Python 3.11+ 与 PyInstaller（仅在传入 `-BundleBackend` 时需要）

### 构建与离线测试

```powershell
# 1. 构建社区版可执行文件（用户登录时自行填写服务器地址）并自动运行离线 C# 自测
.\desktop\build\build.ps1

# 2. 预绑定服务器地址并同步打包 pc-bridge 本机守护进程 (--onedir)
.\desktop\build\build.ps1 -Config .\desktop\build\public-auth.example.json -BundleBackend

# 3. 运行前端静态语法、脱敏与 Mock 契约检查
node .\desktop\build\test-ui.mjs
```

### 浏览器离线界面预览

使用任意本地静态服务器打开 `desktop/src/CloudStudio/ui/index.html`（附加查询参数切换演示场景）：
- `?scene=admin` — 管理员双工作室视图（含账号管理、Orca+T3 创建与生命周期控制）
- `?scene=login` — 登录页 + 服务器地址栏 + 一次性邀请码注册
- `?scene=authorized` — 单工作室已连接视图（含 PC-Bridge 授权与状态遥测）

---

## English

Windows native shell (`.NET Framework 4.8` + `WebView2` + Vue 3 UI) for **Cloud Studio (`云端工作室`)**.

> **Language & Platform Notice**:
> - The desktop client UI is currently in **Simplified Chinese only**; English UI localization (`i18n`) is not implemented yet.
> - Supports **Windows 10 / 11 (x64)** only; macOS/Linux builds, pre-built installers, and a GUI SSH blank-server provisioning wizard are not implemented yet.

### Highlights

- **Dynamic Server Connection**: Community builds require no hardcoded server address — enter any deployed Cloud Studio HTTPS gateway URL right on the login screen (or pre-bind via `-Config public-auth.json`).
- **Account Login, One-Time Invite Registration & Self-Service Password Change**:
  - Switch between **账号登录** (Sign In) and **邀请码注册** (Invite Registration) on the login page.
  - Remembered sessions are encrypted locally with Windows DPAPI (`CurrentUser`), bound to installation ID and server origin.
  - Change your own password in **设置 → 账号安全** (automatically revokes other devices' sessions).
- **Admin Console (`管理中心`)**:
  - Unified view of **Studios (工作室)**, **AI Agents (AI 成员)**, **Connected PCs (电脑)**, and **Account Management (账号管理)**.
  - **Isolated Studio Creation**: supports both **Orca** and **T3 Code** templates with preflight resource checks and idempotent creation requests.
  - **Lifecycle Controls**: start, stop, restart, or permanently destroy managed isolated studios directly from their cards.
  - **Dynamic Account CRUD & Invites**: create/enable/disable/delete accounts, switch roles (`admin` / `member`), reset passwords (one-time reveal), force-revoke sessions, issue/revoke one-time invite codes, and inspect recent audit logs.
- **Integrated Local-PC Bridge (`pc-bridge/local-backend`)**:
  - Runs the `--onedir` local-backend bundle in-place with `totp`, `hybrid`, and `off` authorization modes.

### Prerequisites

- Windows 10 / 11 (x64)
- [.NET 8 SDK](https://dotnet.microsoft.com/) (builds `net48` targets via reference assemblies)
- Microsoft Edge WebView2 Runtime (pre-installed on Windows 11)
- Optional: Python 3.11+ & PyInstaller (only when passing `-BundleBackend`)

### Build & Self-Test

```powershell
# 1. Build community executable (users input their own server URL) and run offline C# self-tests
.\desktop\build\build.ps1

# 2. Build with embedded server URL + bundled pc-bridge local-backend (--onedir)
.\desktop\build\build.ps1 -Config .\desktop\build\public-auth.example.json -BundleBackend

# 3. Run UI static + contract + mock runtime checks
node .\desktop\build\test-ui.mjs
```

### Browser Design Preview

Serve `desktop/src/CloudStudio/ui/index.html` with any local static server and append a scene query parameter:
- `?scene=admin` — Admin dual-studio view with Account Management, Orca+T3 Creation, and Lifecycle Controls
- `?scene=login` — Login + Server URL selector + One-Time Invite Registration
- `?scene=authorized` — Single-studio connected view with PC-bridge authorization & telemetry
