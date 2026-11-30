# Cloud Studio (云端工作室)

[简体中文](README.md) | **English**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Status: Work in Progress](https://img.shields.io/badge/Status-Active%20WIP-orange.svg)](#current-status--unfinished-features)
[![UI Language: Simplified Chinese](https://img.shields.io/badge/UI%20Language-Simplified%20Chinese-blue.svg)](#language-notice)

> Self-hosted multi-tenant AI workspace platform featuring dynamic SQLite account & invite-code management, isolated **Orca** & **T3 Code** studio orchestration with lifecycle controls, a Protocol v2 dual-lane **PC-Bridge** + Cloud MCP local-PC toolset, and a native Windows desktop shell.

---

## Language Notice

- **Chinese-First Project**: Cloud Studio (`云端工作室`) is currently developed primarily in **Simplified Chinese (`简体中文`)**. The Windows desktop client UI (`desktop/src/CloudStudio/ui/`), admin console labels, and in-app status messages are currently in Simplified Chinese only. English UI localization (`i18n`) has not been implemented yet.
- **Bilingual Documentation**: Both [Chinese (`README.md`)](README.md) and [English (`README.en.md`)](README.en.md) top-level guides are maintained, and all guides under [`docs/`](docs/), [`desktop/README.md`](desktop/README.md), [`pc-bridge/README.md`](pc-bridge/README.md), and [`SECURITY.md`](SECURITY.md) are provided bilingually so English-speaking users and contributors can inspect, deploy, and contribute.

---

## Current Status & Unfinished Features

This repository is an early open-source release (`v3.0.0`) extracted from a private self-hosted AI studio setup. Core gateway authentication, sub-account & invite-code management, isolated studio lifecycle orchestration, PC-Bridge, and the Windows desktop client are already implemented, while the following items are **not yet completed**:

| Item | Status | Details |
| --- | :---: | --- |
| **GUI One-Click SSH Deployment for Blank Servers** | Not implemented | The desktop login screen supports connecting to and switching between any *already-deployed* Cloud Studio HTTPS gateway URL. However, initial setup on a fresh Linux VPS (running `install.sh`, editing `gateway.json`/`manager.json`, setting up Caddy/Nginx TLS) is still manual via SSH CLI — there is no GUI SSH provisioning wizard yet. |
| **First-Run GUI Admin Bootstrap Wizard** | Not implemented | Creating the very first `admin` account currently requires running `server/gateway/cli.py add-account` on the server via CLI. Once logged in, admins can manage sub-accounts and invite codes graphically in the desktop console (`管理中心 → 账号管理`). A first-boot setup-token web/desktop bootstrap flow is not implemented yet. |
| **English Desktop UI / Localization (`i18n`)** | Not implemented | Desktop client UI strings are currently Simplified Chinese only. |
| **macOS & Linux Desktop / Local PC-Bridge Clients** | Not implemented | The current desktop shell (`.NET Framework 4.8` + `WebView2`) and `pc-bridge/local-backend` (Windows DPAPI + Win32 GUI automation) target Windows 10/11 (x64) only. |
| **Pre-Built Release Installers & Auto-Updater** | Not implemented | No signed MSI/MSIX installers, pre-built GitHub Release binaries, or in-app auto-updater exist yet; build locally via `desktop/build/build.ps1`. |
| **Bundled AI Runtimes & Host Firewall Templates** | External prerequisite | `server/manager/` orchestrates isolated **Orca** and **T3 Code** instances, but this repository does **not** bundle Orca/T3 Code binaries or host-level nftables egress-proxy firewall rules. Operators must supply their own base runtimes and template paths. |
| **Mobile App / Responsive Web Client** | Not implemented | Not included in this repository. |

> **Verification Boundary**: This open-source release passes offline unit tests for `server/gateway`, `server/manager`, `pc-bridge/relay`, and `pc-bridge/cloud-mcp`, plus Windows C# offline self-tests (`CloudStudio.exe --self-test`) and UI static/mock/hygiene checks (`test-ui.mjs`). **Automated end-to-end smoke testing of `install.sh` + Caddy + multi-tenant provisioning on a brand-new blank Linux VM is still pending** — community testing and PRs are welcome.

---

## Implemented Capabilities

### 1. Dynamic Accounts & Role-Based Access (`server/gateway/`)
- **SQLite Account Store (`account_store.py`)**: Online create/edit/enable/disable/delete accounts with salted `scrypt` password hashes and SQLite WAL persistence.
- **Roles & Safeguards (`account_routes.py`)**: Separates `admin` and `member` roles and prevents deleting or demoting the last enabled administrator.
- **Single-Use Invite Codes**: Admins can generate expiring, studio-bound one-time invite codes from the desktop console or CLI; collaborators register directly on the login screen. Invite codes are stored only as SHA-256 hashes and redeemed atomically.
- **Session Revocation & Self-Service Password Change**: Members can change their own password (revoking other devices' sessions); admins can reset passwords or force-revoke all sessions for any user.
- **Admin CLI (`server/gateway/cli.py`)**: Bootstrap the first admin account, manage accounts, issue invite codes, and generate `scrypt` password hashes.

### 2. Isolated Studio Provisioning & Lifecycle (`server/manager/`)
- **Dual Engine Templates**: Orchestrates isolated **Orca** and **T3 Code** studios (dedicated Linux UID, isolated storage volume, dedicated Unix sockets & reverse-proxy rules, and isolated initial credentials).
- **Preflight Resource Checks (`preflight.py`)**: Validates free disk, memory, template integrity, port pool, and gateway health before creation; supports idempotent `requestId` retries.
- **Managed Lifecycle (`lifecycle.py`)**: Supports **`start` / `stop` / `restart` / `destroy`** strictly scoped to managed studio IDs (`i-<24-hex>-(orca|t3)`), refusing mutations against unmanaged primary studios.
- **Configuration-Driven (`config.py`)**: Host paths, port ranges, UID pool, and public origin are configured in `/etc/cloud-studio/manager.json` with zero hardcoded private endpoints.

### 3. Local-PC Bridge & Cloud MCP (`pc-bridge/`)
- **Dual-Lane Binary Relay (`pc-bridge/relay/`)**: Protocol v2 separates lightweight JSON-RPC control traffic from chunked binary file-transfer streams (with `direct`/`relay` routing modes) while staying backward-compatible with Protocol v1.
- **Cloud MCP Toolset (`pc-bridge/cloud-mcp/`)**: Exposes 13 curated local-PC tools to cloud AI agents (filesystem read/write/edit/search, shell execution, gated desktop GUI actions, and workspace upload/download with automatic **`>10 MB` direct-lane streaming** and SHA-256 verification).
- **Windows Local Backend (`pc-bridge/local-backend/`)**: Supports three local authorization modes (`totp` RFC 6238 anti-replay, `hybrid` local one-click + TOTP fallback, `off` explicit opt-in), Windows DPAPI credential storage, multi-studio desktop arbitration, and PyInstaller `--onedir` packaging.

### 4. Native Windows Desktop Client (`desktop/`)
- **Dynamic Server Connection**: `.NET Framework 4.8` + `WebView2` + Vue 3 (Simplified Chinese UI). Community builds contain no hardcoded server origin — enter and switch between any deployed Cloud Studio HTTPS gateway directly on the login screen.
- **Unified Login & Invite Registration**: Switch between password login and one-time invite registration, with Windows DPAPI-encrypted session persistence.
- **Admin Console (`管理中心`)**: View studios, AI agents, and connected PCs; provision isolated Orca/T3 studios; run start/stop/restart/destroy controls; and manage sub-accounts, invite codes, and audit logs.

---

## Repository Layout

```text
cloud-studio/
├── server/
│   ├── gateway/          # Multi-tenant auth gateway, SQLite account store, routes, CLI & tests
│   ├── manager/          # Isolated Orca & T3 studio provisioning, lifecycle & inventory collector
│   └── scripts/          # Linux server installer script (install.sh)
├── pc-bridge/
│   ├── relay/            # Protocol v2 dual-lane WebSocket relay server & tests
│   ├── cloud-mcp/        # 13 local-PC MCP tools for cloud AI agents & tests
│   └── local-backend/    # Windows local daemon (NDJSON + TOTP/Hybrid/Off + DPAPI)
├── desktop/
│   ├── src/CloudStudio/  # Windows desktop client (.NET 4.8 + WebView2 + Vue 3 Chinese UI)
│   └── build/            # Build script (build.ps1), public config example & UI test (test-ui.mjs)
├── config/
│   ├── *.example.json    # Gateway, manager, catalog & Caddy reverse-proxy templates
│   └── systemd/          # Linux systemd service & timer unit templates
├── docs/                 # Bilingual architecture, account, provisioning, PC-Bridge & deploy guides
├── README.md             # Primary README (Simplified Chinese)
├── README.en.md          # English README
├── LICENSE               # MIT License
└── SECURITY.md           # Bilingual security model & hardening checklist
```

---

## Quick Start

### 1. Deploy the Linux Server (CLI-based)

```bash
git clone https://github.com/ttxs66666/cloud-studio.git
cd cloud-studio
sudo bash server/scripts/install.sh
```

Next, edit `/etc/cloud-studio/gateway.json` and `/etc/cloud-studio/manager.json`, create the first admin account via `server/gateway/cli.py add-account`, configure TLS reverse proxy (Caddy/Nginx), and start the systemd units. See [docs/deployment.md](docs/deployment.md).

### 2. Build the Windows Desktop Client

```powershell
# Community build (enter your own server URL at login) + offline C# self-tests
powershell -ExecutionPolicy Bypass -File .\desktop\build\build.ps1

# Or bundle pc-bridge/local-backend (--onedir) alongside the desktop client
powershell -ExecutionPolicy Bypass -File .\desktop\build\build.ps1 -BundleBackend
```

See [desktop/README.md](desktop/README.md).

### 3. Run Automated Tests

```bash
# Gateway & account management unit tests
python3 -m unittest discover -s server/gateway/tests -v

# Isolated instance provisioning & lifecycle unit tests
python3 -m unittest discover -s server/manager/tests -v

# PC-Bridge Protocol v2 relay tests
python3 -m unittest discover -s pc-bridge/relay/tests -v

# Cloud MCP toolset tests (requires the `mcp` Python package)
python3 -m unittest discover -s pc-bridge/cloud-mcp/tests -v

# Desktop UI static checks, privacy hygiene & mock contract tests
node desktop/build/test-ui.mjs
```

---

## Documentation (Bilingual CN / EN)

- [简体中文主文档 (README.md)](README.md)
- [Architecture Overview · 系统架构与信任边界](docs/architecture.md)
- [Account Management & Invites · 账号管理与邀请码机制](docs/account-management.md)
- [Studio Provisioning & Lifecycle · 隔离工作室编排与生命周期](docs/instance-provisioning.md)
- [PC-Bridge & Cloud MCP · 本机桥接与云端 MCP](docs/pc-bridge-and-mcp.md)
- [Deployment Guide · Linux 生产部署指南](docs/deployment.md)
- [Desktop Client · Windows 桌面客户端说明](desktop/README.md)
- [PC-Bridge Components · PC-Bridge 组件说明](pc-bridge/README.md)
- [Security Policy · 安全模型与加固清单](SECURITY.md)

## License

Released under the [MIT License](LICENSE).
