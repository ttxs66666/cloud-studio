# Cloud Studio · 云端工作室

**简体中文** | [English](README.en.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Status: Work in Progress](https://img.shields.io/badge/Status-Active%20WIP-orange.svg)](#当前状态与尚未完成的功能)
[![UI Language: Simplified Chinese](https://img.shields.io/badge/UI%20Language-%E7%AE%80%E4%BD%93%E4%B8%AD%E6%96%87-blue.svg)](#语言说明)

> 自托管多租户 AI 云端工作室平台：统一 SQLite 账号与一次性邀请码管理、隔离式 **Orca** / **T3 Code** 工作室编排与生命周期控制、Protocol v2 双通道 **PC-Bridge** 本地电脑工具桥与云端 MCP 工具集，以及原生 Windows 桌面客户端。
>
> **Language Notice for English Readers**: Cloud Studio is currently a **Chinese-first project** — the Windows desktop UI and in-app labels are in **Simplified Chinese** only (English UI / i18n is not implemented yet). Full English documentation is available in **[README.en.md](README.en.md)** and bilingual guides under [`docs/`](docs/).

---

## 语言说明

- **本项目以简体中文为主**：Windows 桌面端界面（`desktop/src/CloudStudio/ui/`）、管理中心文案与交互提示目前均为**简体中文**。
- **双语文档支持**：为了方便中英文用户与开发者查阅，仓库根目录提供 [中文说明（README.md）](README.md) 与 [English README（README.en.md）](README.en.md)，[`docs/`](docs/)、[`desktop/README.md`](desktop/README.md)、[`pc-bridge/README.md`](pc-bridge/README.md) 和 [`SECURITY.md`](SECURITY.md) 均采用中英双语编写。

---

## 当前状态与尚未完成的功能

本仓库为从自用云端工作室整理而来的早期开源版本（`v3.0.0`），核心网关、账号/邀请码体系、隔离实例编排、PC-Bridge 与 Windows 桌面端代码均已开源，但**以下功能目前尚未完成**，请在使用或部署前充分了解：

| 项目 | 当前状态 | 说明 |
| --- | :---: | --- |
| **桌面端 SSH 一键部署空白服务器** | 未完成 | 桌面端登录页目前支持填写并切换任意**已部署**的 Cloud Studio HTTPS 网关地址；但全新 Linux 服务器的首次装机、配置文件填写、TLS 反代（Caddy/Nginx）配置仍需通过 SSH 命令行手动完成，尚未提供图形化一键装机向导。 |
| **首启图形化初始化首位管理员** | 未完成 | 当前首位 `admin` 账号需在服务器上通过 `server/gateway/cli.py add-account` 创建；登录后再通过桌面端「管理中心 → 账号管理」图形化派生子账号与邀请码。无 CLI 首启一次性 Token 网页/桌面初始化引导尚未实现。 |
| **桌面端多语言 / 英文 UI（i18n）** | 未完成 | 桌面端界面目前仅支持简体中文，尚无英文界面切换。 |
| **macOS / Linux 桌面端与本机桥接** | 未完成 | 当前桌面端（`.NET Framework 4.8` + `WebView2`）与 `pc-bridge/local-backend`（依赖 Windows DPAPI 与 Win32 GUI）仅支持 Windows 10/11 x64。 |
| **预编译安装包与自动更新** | 未完成 | 尚未发布签名 MSI/MSIX 安装包、GitHub Releases 预编译二进制或应用内自动更新器，目前需本地运行 `desktop/build/build.ps1` 构建。 |
| **内置 AI 引擎与宿主机防火墙模板** | 未内置 | `server/manager/` 仅负责隔离编排与生命周期管理，**不包含** Orca 或 T3 Code 本身程序文件，也不附带宿主机级 nftables 代理出站防火墙配置，部署者需自行准备基础运行环境与模板路径。 |
| **移动端 App / 响应式 Web 端** | 未完成 | 本仓库目前不包含独立移动端客户端。 |

> **验证边界说明**：本开源整理版已通过服务端网关、管理器、PC-Bridge 中继、Cloud MCP 的离线单元测试，以及 Windows 桌面端 C# 离线自测与前端 UI 契约/脱敏检查；**尚未在全新空白 Linux 云服务器上完成全自动端到端 `install.sh` + Caddy + 多租户联调回归**，欢迎实测反馈与提交 Issue / PR。

---

## 已完成的核心能力

### 1. 账号与权限体系 (`server/gateway/`)
- **动态 SQLite 账号库 (`account_store.py`)**：支持在线新增、编辑、停用/启用、删除账号，`scrypt` 加盐密码哈希，WAL 事务持久化。
- **角色分级与安全护栏 (`account_routes.py`)**：区分 `admin`（管理员）与 `member`（成员），自动保护最后一位有效管理员账号不被误删或降级。
- **一次性邀请码注册**：管理员可在桌面端或 CLI 生成带有效期与绑定工作室的一次性邀请码，协作者在登录页直接注册并自动登录；邀请码仅存储 SHA-256 哈希，原子核销防重放。
- **会话吊销与自助改密**：支持成员在「设置 → 账号安全」自助修改密码（自动踢出其他设备旧会话），支持管理员一键重置随机密码或强制下线指定账号。
- **运维 CLI (`server/gateway/cli.py`)**：支持命令行初始化首位管理员、创建/列出/停用账号、签发邀请码及生成 `scrypt` 哈希。

### 2. 隔离工作室编排与生命周期管理 (`server/manager/`)
- **双引擎模板**：支持编排完全隔离的 **Orca** 与 **T3 Code** 工作室（独立 Linux UID、独立存储卷、独立 Unix Socket 与反代配置、独立初始账号）。
- **创建前资源预检 (`preflight.py`)**：自动校验可用磁盘、可用内存、模板完整性、端口池与网关状态，支持幂等 `requestId` 重试。
- **全生命周期控制 (`lifecycle.py`)**：支持对托管隔离工作室执行 **`start` / `stop` / `restart` / `destroy`**；严格校验托管标识 `i-<24-hex>-(orca|t3)`，拒绝误操作非托管主实例。
- **零硬编码配置 (`config.py`)**：全部路径、端口范围、UID 池、公网域名均由 `/etc/cloud-studio/manager.json` 驱动。

### 3. 连接电脑工具链 (`pc-bridge/`)
- **双通道二进制中继 (`pc-bridge/relay/`)**：支持 Protocol v2 控制流 + 独立二进制大文件流（含直连/中继路由模式），兼容 v1 协议。
- **云端 MCP 工具集 (`pc-bridge/cloud-mcp/`)**：为云端 AI 助手提供 13 个本机协作工具（文件读写/编辑/搜索、命令执行、桌面截图与键鼠操作、工作区上传/下载），上传/下载内置 **`>10 MB` 自动直连分流**与 SHA-256 校验。
- **Windows 本机守护进程 (`pc-bridge/local-backend/`)**：支持三种授权模式（`totp` 手机验证器防重放、`hybrid` 本机快捷放行+验证码、`off` 显式免验证）、DPAPI 凭据加密、多工作室桌面操作仲裁，采用 PyInstaller `--onedir` 打包方案以减少安全软件误报。

### 4. 原生 Windows 桌面客户端 (`desktop/`)
- **动态服务器接入**：`.NET Framework 4.8` + `WebView2` + Vue 3，社区版无需硬编码服务器地址，登录页可直接填写并切换任意已部署的 Cloud Studio HTTPS 网关。
- **登录与邀请码注册一体化**：支持「账号登录 / 邀请码注册」切换及 Windows DPAPI 加密记住登录。
- **管理中心 (`管理中心`)**：一站式查看工作室/AI 成员/接入电脑，支持 Orca + T3 模板选择、一键创建、卡片级启停/重启/销毁，以及完整的账号/邀请码/审计管理面板。

---

## 仓库结构

```text
cloud-studio/
├── server/
│   ├── gateway/          # 多租户认证网关、SQLite 账号库、API 路由、CLI 与单元测试
│   ├── manager/          # 隔离工作室一键创建（Orca + T3）、生命周期管理与资源清单
│   └── scripts/          # Linux 服务端安装脚本 (install.sh)
├── pc-bridge/
│   ├── relay/            # Protocol v2 双通道 WebSocket 中继服务与测试
│   ├── cloud-mcp/        # 云端 AI 使用的 13 个本机控制 MCP 工具与测试
│   └── local-backend/    # Windows 本机守护进程 (NDJSON + TOTP/Hybrid/Off + DPAPI)
├── desktop/
│   ├── src/CloudStudio/  # Windows 桌面端 (.NET 4.8 + WebView2 + Vue 3 简体中文 UI)
│   └── build/            # 构建脚本 (build.ps1)、公开配置示例与 UI 契约测试 (test-ui.mjs)
├── config/
│   ├── *.example.json    # 网关、管理器、实例目录、Caddy 反代配置模板
│   └── systemd/          # Linux systemd 服务与定时器单元模板
├── docs/                 # 双语架构、账号管理、一键创建、PC-Bridge 与部署指南
├── README.md             # 简体中文主文档
├── README.en.md          # English README
├── LICENSE               # MIT License
└── SECURITY.md           # 双语安全模型与生产加固清单
```

---

## 快速开始

### 1. 部署 Linux 服务端（当前为手动 CLI 流程）

```bash
git clone https://github.com/ttxs66666/cloud-studio.git
cd cloud-studio
sudo bash server/scripts/install.sh
```

随后按提示编辑 `/etc/cloud-studio/gateway.json` 与 `/etc/cloud-studio/manager.json`，使用 `server/gateway/cli.py add-account` 创建首位管理员，配置 Caddy/Nginx HTTPS 反代并启动 systemd 服务。详见 [docs/deployment.md](docs/deployment.md)。

### 2. 构建 Windows 桌面端

```powershell
# 社区版（用户登录时自行填写已部署的服务器地址）+ 自动执行离线 C# 自测
powershell -ExecutionPolicy Bypass -File .\desktop\build\build.ps1

# 或同时打包 pc-bridge 本机守护进程 (--onedir)
powershell -ExecutionPolicy Bypass -File .\desktop\build\build.ps1 -BundleBackend
```

详见 [desktop/README.md](desktop/README.md)。

### 3. 运行自动化测试

```bash
# 服务端账号管理与网关测试
python3 -m unittest discover -s server/gateway/tests -v

# 服务端一键创建与生命周期测试
python3 -m unittest discover -s server/manager/tests -v

# PC-Bridge Protocol v2 中继测试
python3 -m unittest discover -s pc-bridge/relay/tests -v

# Cloud MCP 工具套件测试（需安装 mcp 包）
python3 -m unittest discover -s pc-bridge/cloud-mcp/tests -v

# 桌面端 UI 静态检查、脱敏检查与 Mock 契约测试
node desktop/build/test-ui.mjs
```

---

## 文档导航（均提供中英双语）

- [English README](README.en.md)
- [系统架构与信任边界 · Architecture Overview](docs/architecture.md)
- [账号管理与邀请码机制 · Account Management & Invites](docs/account-management.md)
- [隔离工作室编排与生命周期 · Studio Provisioning & Lifecycle](docs/instance-provisioning.md)
- [PC-Bridge 本机桥接与云端 MCP · PC-Bridge & Cloud MCP](docs/pc-bridge-and-mcp.md)
- [Linux 生产部署指南 · Deployment Guide](docs/deployment.md)
- [Windows 桌面客户端说明 · Desktop Client](desktop/README.md)
- [PC-Bridge 组件说明 · PC-Bridge Components](pc-bridge/README.md)
- [安全模型与加固清单 · Security Policy](SECURITY.md)

## License

Released under the [MIT License](LICENSE).
