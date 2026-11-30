# Linux 生产部署指南 · Deployment Guide (Ubuntu / Debian Linux)

[简体中文](#简体中文) | [English](#english)

---

## 简体中文

> **当前部署方式说明**：桌面端暂未提供「SSH 一键部署空白服务器」或「首次启动网页/桌面初始化管理员」向导，因此全新 Linux 服务器的首次部署需按以下步骤通过 SSH 命令行完成。部署完成后，即可在 Windows 桌面端登录页直接输入你的 HTTPS 地址接入，并在「管理中心 → 账号管理」中图形化派生子账号与邀请码。

### 前置要求

- Ubuntu 22.04+ 或 Debian 12+（带 `systemd`）
- Python 3.11+（含 `python3-venv`）
- 支持 TLS 1.2+ 的反向代理（推荐 Caddy 2，配置模板见 `config/caddy.example.json`）
- 已在本地回环端口运行的 Orca 和/或 T3 Code 主服务（如需启用一键创建隔离工作室，还需准备对应的隔离运行模板）

### 分步部署

1. **安装代码、虚拟环境与 systemd 单元**：
   ```bash
   sudo bash server/scripts/install.sh
   ```

2. **配置 `/etc/cloud-studio/gateway.json`**：
   - 将 `authOrigin` 与 `instances.primary.origin` 修改为你的实际 HTTPS 地址（例如 `https://studio.example.com`）。
   - 将所有 `REPLACE_WITH_...` 内部密钥占位符替换为 48 位随机密钥（`openssl rand -hex 24`）。
   - 确认权限：`chown root:cloud-studio-gw /etc/cloud-studio/gateway.json && chmod 0640 /etc/cloud-studio/gateway.json`。

3. **配置 `/etc/cloud-studio/manager.json` 与 `/etc/cloud-studio/catalog.json`**：
   - 按宿主机实际情况设置 `publicOrigin` / `publicHost`、`uplinkInterface`、`tlsCertPrefix` 以及模板路径。
   - 保持 `/etc/cloud-studio/manager.json` 属主为 `root:root` 且权限为 `0600`。

4. **通过 CLI 创建首位管理员账号**：
   ```bash
   sudo -u cloud-studio-gw /opt/cloud-studio/.venv/bin/python /opt/cloud-studio/server/gateway/cli.py \
     --db /var/lib/cloud-studio/gateway.sqlite3 add-account \
     --username admin --display-name "管理员" --instance primary --role admin --protected
   ```

5. **启动服务**：
   ```bash
   sudo systemctl enable --now \
     cloud-studio-gateway.service \
     cloud-studio-manager.socket \
     cloud-studio-pc-relay.service \
     cloud-studio-inventory.timer
   ```

6. **配置 Caddy / Nginx 反向代理**：
   将 `/_tenant/*` 与 `/_access/*` 转发至 `127.0.0.1:18468`（`cloud-studio-gateway`），`/pc-relay/*` 转发至 `127.0.0.1:18788`（`cloud-studio-pc-relay`），并按需配置主工作室页面路由（参见 `config/caddy.example.json`）。

7. **使用 `CloudStudio.exe` 接入**：
   启动 Windows 桌面端，在登录页服务器地址栏输入 `https://studio.example.com`，使用刚创建的管理员账号登录。进入 **管理中心 → 账号管理** 即可为其他成员直接开号或签发一次性邀请码。

---

## English

> **Deployment Mode Notice**: A GUI "one-click SSH blank-server installer" and first-boot GUI admin bootstrap wizard are **not yet implemented**. Initial server setup is currently performed over SSH CLI as outlined below. Once deployed, connect from `CloudStudio.exe` using your HTTPS URL and manage sub-accounts and invite codes graphically in the Admin Console.

### Prerequisites

- Ubuntu 22.04+ or Debian 12+ with `systemd`
- Python 3.11+ (`python3-venv`)
- Reverse proxy with TLS 1.2+ (Caddy 2 recommended; see `config/caddy.example.json`)
- An existing primary Orca and/or T3 Code runtime on loopback ports, plus optional isolated templates if enabling one-click provisioning

### Step-by-Step Setup

1. **Install code, virtualenv, and systemd units**:
   ```bash
   sudo bash server/scripts/install.sh
   ```

2. **Configure `/etc/cloud-studio/gateway.json`**:
   - Set `authOrigin` and `instances.primary.origin` to your HTTPS URL (e.g. `https://studio.example.com`).
   - Replace all `REPLACE_WITH_...` internal credentials with 48-character random secrets (`openssl rand -hex 24`).
   - Verify permissions: `chown root:cloud-studio-gw /etc/cloud-studio/gateway.json && chmod 0640 /etc/cloud-studio/gateway.json`.

3. **Configure `/etc/cloud-studio/manager.json` & `/etc/cloud-studio/catalog.json`**:
   - Set `publicOrigin` / `publicHost`, `uplinkInterface`, `tlsCertPrefix`, and template paths matching your host.
   - Keep `/etc/cloud-studio/manager.json` owned by `root:root` mode `0600`.

4. **Create the first Administrator account via CLI**:
   ```bash
   sudo -u cloud-studio-gw /opt/cloud-studio/.venv/bin/python /opt/cloud-studio/server/gateway/cli.py \
     --db /var/lib/cloud-studio/gateway.sqlite3 add-account \
     --username admin --display-name "Administrator" --instance primary --role admin --protected
   ```

5. **Start services**:
   ```bash
   sudo systemctl enable --now \
     cloud-studio-gateway.service \
     cloud-studio-manager.socket \
     cloud-studio-pc-relay.service \
     cloud-studio-inventory.timer
   ```

6. **Configure Caddy / Nginx**:
   Route `/_tenant/*` and `/_access/*` to `127.0.0.1:18468` (`cloud-studio-gateway`), `/pc-relay/*` to `127.0.0.1:18788` (`cloud-studio-pc-relay`), and your studio UI routes accordingly (see `config/caddy.example.json`).

7. **Connect with `CloudStudio.exe`**:
   Launch the Windows desktop app, enter `https://studio.example.com` in the server bar on the login page, and sign in with your admin account. From **管理中心 → 账号管理** (Admin Console → Accounts) you can immediately create sub-accounts or issue one-time invite codes for collaborators.
