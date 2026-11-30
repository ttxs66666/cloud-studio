# PC-Bridge 本机桥接与云端 MCP 工具 · PC-Bridge & Cloud MCP Tools

[简体中文](#简体中文) | [English](#english)

---

## 简体中文

`pc-bridge/` 用于将云端工作室中运行的 AI 智能体安全连接到用户的 Windows 本机电脑，无需在本地电脑配置端口映射或开放入站防火墙端口。

> **平台说明**：当前 `pc-bridge/local-backend/` 仅支持 Windows 10/11（依赖 DPAPI 与 Win32 桌面操作）；macOS / Linux 本机后端尚未实现。

### 核心组件

1. **中继服务端 (`pc-bridge/relay/`)**：
   - 仅需从 Windows 发起出站 WebSocket 隧道连接至服务端。
   - **Protocol v2 双通道**：将轻量级 JSON-RPC 控制调用与分块二进制文件传输流解耦，避免大文件上传/下载阻塞交互式工具调用；支持 12 分钟 Make-Before-Break 无感续期与快速重连。
   - 支持可配置路由模式（`direct` / `relay`），同时向后兼容 Protocol v1 客户端。
2. **云端 MCP 服务端 (`pc-bridge/cloud-mcp/`)**：
   - 向云端 AI 智能体（如 Claude Code、Codex 等）暴露 13 个精选本机工具：
     - 连接管理：`pc_list_devices`、`pc_connect`、`pc_end_control`
     - 文件与搜索：`pc_list_directory`、`pc_glob`、`pc_grep`、`pc_read`、`pc_edit`、`pc_write`
     - 命令执行：`pc_shell`
     - 桌面控制（默认关闭，需本机显式开启）：`pc_desktop`
     - 工作区大文件传输：`pc_send_to_pc`、`pc_fetch_from_pc`
   - **`>10 MB` 自动直连分流**：`workspace_transfer.py` 在传输大于 `CLOUD_STUDIO_LARGE_FILE_DIRECT_BYTES`（默认 `10 MiB`）的文件时，自动切换至二进制直连数据流并执行 SHA-256 校验。
3. **Windows 本机守护进程 (`pc-bridge/local-backend/`)**：
   - 由 `CloudStudio.exe` 作为受管子进程启动（通过 stdin/stdout NDJSON 通信）。
   - 三种授权模式：
     - `totp`（默认）：6 位 RFC 6238 动态验证码，支持防重放及连续 5 次失败锁定。
     - `hybrid`：桌面端本机一键快捷放行 + 远程 TOTP 兜底。
     - `off`：需用户显式开启，并支持随时暂停/恢复。
   - 采用 PyInstaller `--onedir` 打包（`build_backend.ps1`），避免运行时临时解压 `.dll`/`.pyd` 触发安全软件拦截。

另请参阅 [pc-bridge/README.md](../pc-bridge/README.md) 与 [pc-bridge/cloud-mcp/AGENT-USAGE.md](../pc-bridge/cloud-mcp/AGENT-USAGE.md)。

---

## English

`pc-bridge/` connects cloud AI agents running inside Cloud Studio to a user's local Windows PC securely, without requiring port forwarding or inbound firewall rules on the user's PC.

> **Platform Scope**: `pc-bridge/local-backend/` currently supports Windows 10/11 only (uses Windows DPAPI and Win32 GUI APIs). macOS and Linux local backends are not yet implemented.

### Components

1. **Relay Server (`pc-bridge/relay/`)**:
   - Outbound-only WebSocket tunnel from Windows to the server.
   - **Protocol v2 Dual-Lane**: multiplexes lightweight JSON-RPC control calls separately from binary chunked file-transfer streams, preventing large uploads/downloads from stalling interactive tool calls, with 12-minute Make-Before-Break renewal.
   - Configurable route modes (`direct` / `relay`), preserving backward compatibility with Protocol v1 clients.
2. **Cloud MCP Server (`pc-bridge/cloud-mcp/`)**:
   - Exposes 13 curated `local-pc` MCP tools to cloud AI agents (Claude Code, Codex, etc.):
     - Session control: `pc_list_devices`, `pc_connect`, `pc_end_control`
     - Filesystem & search: `pc_list_directory`, `pc_glob`, `pc_grep`, `pc_read`, `pc_edit`, `pc_write`
     - Shell execution: `pc_shell`
     - Desktop GUI (disabled by default; requires explicit local opt-in): `pc_desktop`
     - Workspace transfer: `pc_send_to_pc`, `pc_fetch_from_pc`
   - **Automatic `>10 MB` Direct-Lane Transfer**: `workspace_transfer.py` automatically switches uploads and downloads larger than `CLOUD_STUDIO_LARGE_FILE_DIRECT_BYTES` (default `10 MiB`) onto the direct binary streaming lane with SHA-256 verification when available.
3. **Windows Local Backend (`pc-bridge/local-backend/`)**:
   - Managed child process launched by `CloudStudio.exe` (communicates over stdin/stdout NDJSON).
   - Three authorization modes:
     - `totp` (default): 6-digit RFC 6238 authenticator code with anti-replay tracking and 5-attempt lockout.
     - `hybrid`: one-click local approval toggle in the desktop UI + remote TOTP fallback.
     - `off`: explicit user opt-in with pause/resume control.
   - Packaged with PyInstaller `--onedir` (`build_backend.ps1`) so executables run in-place without triggering endpoint self-extraction heuristics.

See also [pc-bridge/README.md](../pc-bridge/README.md) and [pc-bridge/cloud-mcp/AGENT-USAGE.md](../pc-bridge/cloud-mcp/AGENT-USAGE.md).
