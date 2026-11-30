# Cloud Studio PC Bridge (`pc-bridge/`)

[简体中文](#简体中文) | [English](#english)

---

## 简体中文

Cloud Studio PC Bridge 将云端 AI 工作室（Orca / T3 Code）与用户的 Windows 本机电脑安全连接起来，使云端智能体在获得本机授权后可以直接操作文件、执行命令、传输大文件及进行桌面 GUI 协助。

> **当前平台支持**：`local-backend/` 当前仅支持 Windows 10/11；macOS / Linux 本机后端尚未实现。

### 三个核心组件

| 目录 | 运行位置 | 职责 |
| --- | --- | --- |
| [`relay/`](./relay) | Linux 云端服务器 | Protocol v2 双通道二进制 WebSocket 中继服务端（`server.py`）与客户端传输层（`client_transport.py`）。支持控制/数据分离、12 分钟 Make-Before-Break 无感续期、断线快速重连、直连/可选中转路由切换，以及 v1 向后兼容。 |
| [`cloud-mcp/`](./cloud-mcp) | Linux 云端（由 AI 智能体通过 stdio 调用） | 精选 13 个 `local-pc` MCP 工具（`pc_list_devices`, `pc_connect`, `pc_end_control`, `pc_list_directory`, `pc_glob`, `pc_grep`, `pc_read`, `pc_edit`, `pc_write`, `pc_shell`, `pc_send_to_pc`, `pc_fetch_from_pc`, `pc_desktop`），内置 `>10MB` 大文件流式直连切换与 SHA-256 校验。 |
| [`local-backend/`](./local-backend) | Windows 本机（内嵌于桌面端或独立运行） | NDJSON 协议的本机执行守护进程，支持 3 种授权模式（`totp` 验证器 / `hybrid` 快捷授权 / `off` 仅需连接）、Windows DPAPI 凭据加密、TOTP 防重放、桌面控制仲裁器及单进程互斥锁。 |

### 运行单元测试

```bash
python3 -m unittest discover -s pc-bridge/relay/tests -v
python3 -m unittest discover -s pc-bridge/cloud-mcp/tests -v
```

### 打包 Windows 本机后端（PyInstaller `--onedir`）

```powershell
.\pc-bridge\local-backend\build_backend.ps1 -Python path\to\python.exe
```

> 说明：默认采用 `--onedir` 目录式打包（而非 `--onefile` 自解压单文件），可减少安全软件拦截运行时临时释放 `.dll`/`.pyd` 文件的概率。

---

## English

Cloud Studio PC Bridge securely connects cloud AI studios (Orca / T3 Code) to a user's local Windows PC, allowing cloud agents — only after explicit local authorization — to read/edit files, run shell commands, transfer large files, and assist with desktop GUI tasks.

> **Platform Scope**: `local-backend/` currently supports Windows 10/11 only; macOS and Linux local backends are not implemented yet.

### Three Core Components

| Directory | Runtime Location | Responsibility |
| --- | --- | --- |
| [`relay/`](./relay) | Linux cloud server | Protocol v2 dual-lane binary WebSocket relay server (`server.py`) and client transport (`client_transport.py`), with control/data separation, 12-minute Make-Before-Break renewal, fast reconnect, `direct`/`relay` routing, and v1 backward compatibility. |
| [`cloud-mcp/`](./cloud-mcp) | Linux cloud (invoked over stdio by AI agents) | 13 curated `local-pc` MCP tools (`pc_list_devices`, `pc_connect`, `pc_end_control`, `pc_list_directory`, `pc_glob`, `pc_grep`, `pc_read`, `pc_edit`, `pc_write`, `pc_shell`, `pc_send_to_pc`, `pc_fetch_from_pc`, `pc_desktop`) with `>10 MB` automatic direct streaming and SHA-256 verification. |
| [`local-backend/`](./local-backend) | Windows PC (embedded in desktop client or standalone) | NDJSON local execution daemon supporting three authorization modes (`totp` / `hybrid` / `off`), Windows DPAPI credential encryption, TOTP anti-replay, desktop GUI arbitration, and single-instance locking. |

### Run Unit Tests

```bash
python3 -m unittest discover -s pc-bridge/relay/tests -v
python3 -m unittest discover -s pc-bridge/cloud-mcp/tests -v
```

### Package Windows Local Backend (PyInstaller `--onedir`)

```powershell
.\pc-bridge\local-backend\build_backend.ps1 -Python path\to\python.exe
```

> Note: `--onedir` packaging is used by default (instead of self-extracting `--onefile`) to avoid endpoint security false positives on temporary `.dll`/`.pyd` extraction.
