# 账号管理与邀请码机制 · Account Management & Invites

[简体中文](#简体中文) | [English](#english)

---

## 简体中文

Cloud Studio 使用动态 SQLite 账号库（`server/gateway/account_store.py` 与 `account_routes.py`）取代静态 JSON 密码配置，同时保留对 `gateway.json` 中静态初始化条目的兼容支持。

> **当前状态提示**：首位管理员账号目前仍需在服务器上通过 CLI（`server/gateway/cli.py add-account`）初始化；创建完成后，管理员即可在桌面端「管理中心 → 账号管理」中图形化创建子账号、签发一次性邀请码、重置密码与吊销会话。首启图形化初始化向导尚未实现。

### 角色与权限

| 能力 | `admin`（管理员） | `member`（成员） |
| --- | :---: | :---: |
| 登录并访问已分配的工作室 | 支持 | 支持 |
| 修改个人昵称与头像（`/_access/account-profile`） | 支持 | 支持 |
| 自助修改密码（`POST /_access/account-password`） | 支持 | 支持 |
| 查看工作室 / AI 成员 / 接入设备清单 | 支持 | 可选 |
| 管理账号、角色、会话与邀请码（`/_access/accounts*`） | 支持 | 拒绝（`403`） |
| 创建 / 启动 / 停止 / 重启 / 销毁隔离工作室 | 支持 | 拒绝（`403`） |

### HTTP API 摘要

所有管理接口均需携带由 `POST /_tenant/login` 或 `POST /_tenant/session` 签发的有效 `Bearer` 访问令牌：

- `POST /_tenant/login` — 使用 `username`、`password`、`installationId` 登录。
- `POST /_tenant/register` — 核销一次性邀请码（`inviteCode`、`username`、`displayName`、`password`、`installationId`）并立即返回登录会话。
- `POST /_tenant/session` — 刷新访问令牌并校验会话吊销状态。
- `POST /_tenant/logout` — 吊销当前会话。
- `POST /_access/account-password` — 自助修改密码（校验 `currentPassword` 并自动吊销同账号其他设备的旧会话）。
- `GET /_access/accounts` —（管理员）列出账号、邀请码、可用实例及近期审计日志。
- `POST /_access/accounts` —（管理员）直接创建子账号。
- `PATCH /_access/accounts/{accountId}` —（管理员）更新 `displayName`、`role`、`instanceId` 或 `enabled`。
- `POST /_access/accounts/{accountId}/reset-password` —（管理员）指定或自动生成新密码并吊销全部活跃会话。
- `POST /_access/accounts/{accountId}/revoke-sessions` —（管理员）强制下线指定账号的全部设备。
- `DELETE /_access/accounts/{accountId}` —（管理员）永久删除未受保护的账号（禁止删除自己或最后一位启用中的管理员）。
- `POST /_access/accounts/invites` —（管理员）签发一次性邀请码（`instanceId`、`role`、`ttlHours`、`note`）；明文邀请码仅在创建时返回一次，数据库只存 SHA-256 哈希。
- `DELETE /_access/accounts/invites/{inviteId}` —（管理员）撤销尚未使用的邀请码。

### 运维 CLI 示例

```bash
python3 server/gateway/cli.py --db /var/lib/cloud-studio/gateway.sqlite3 add-account \
  --username admin --display-name "管理员" --instance primary --role admin --protected

python3 server/gateway/cli.py --db /var/lib/cloud-studio/gateway.sqlite3 create-invite \
  --instance primary --role member --ttl-hours 48 --note "New collaborator"

python3 server/gateway/cli.py --db /var/lib/cloud-studio/gateway.sqlite3 list-accounts
```

---

## English

Cloud Studio replaces static JSON password files with a dynamic SQLite-backed account system (`server/gateway/account_store.py` & `account_routes.py`), while retaining optional bootstrap compatibility with static `accounts` entries in `gateway.json`.

> **Current Limitation**: Bootstrapping the very first `admin` account currently requires running `server/gateway/cli.py add-account` on the Linux server. Once an admin exists, sub-account creation, invite-code generation, password resets, and session revocation are all available graphically in the desktop Admin Console (`管理中心 → 账号管理`). A GUI first-run bootstrap wizard is not implemented yet.

### Roles & Capabilities

| Capability | `admin` | `member` |
| --- | :---: | :---: |
| Sign in & access assigned studio(s) | Yes | Yes |
| Edit display name & avatar (`/_access/account-profile`) | Yes | Yes |
| Self-service password change (`POST /_access/account-password`) | Yes | Yes |
| View studio / agent / device inventory | Yes | Optional |
| Manage accounts, roles, sessions & invites (`/_access/accounts*`) | Yes | No (`403`) |
| Create / start / stop / restart / destroy isolated studios | Yes | No (`403`) |

### HTTP API Summary

All management routes require an authenticated `Bearer` access token minted by `POST /_tenant/login` or `POST /_tenant/session`:

- `POST /_tenant/login` — Sign in with `username`, `password`, `installationId`.
- `POST /_tenant/register` — Redeem a one-time invite code (`inviteCode`, `username`, `displayName`, `password`, `installationId`) and return a live session immediately.
- `POST /_tenant/session` — Refresh access token and verify session revocation state.
- `POST /_tenant/logout` — Revoke current session.
- `POST /_access/account-password` — Change own password (verifies `currentPassword`, revokes other sessions of the same account).
- `GET /_access/accounts` — (Admin) List accounts, invites, available instances, and recent audit entries.
- `POST /_access/accounts` — (Admin) Create an account directly.
- `PATCH /_access/accounts/{accountId}` — (Admin) Update `displayName`, `role`, `instanceId`, or `enabled`.
- `POST /_access/accounts/{accountId}/reset-password` — (Admin) Set or auto-generate a new password and revoke all active sessions.
- `POST /_access/accounts/{accountId}/revoke-sessions` — (Admin) Force sign-out all devices for an account.
- `DELETE /_access/accounts/{accountId}` — (Admin) Permanently delete an unprotected account (cannot delete self or the last enabled admin).
- `POST /_access/accounts/invites` — (Admin) Create a single-use invite code (`instanceId`, `role`, `ttlHours`, `note`). The raw invite code is returned once and stored only as SHA-256.
- `DELETE /_access/accounts/invites/{inviteId}` — (Admin) Revoke an unused invite code.

### CLI Administration

```bash
python3 server/gateway/cli.py --db /var/lib/cloud-studio/gateway.sqlite3 add-account \
  --username admin --display-name "Administrator" --instance primary --role admin --protected

python3 server/gateway/cli.py --db /var/lib/cloud-studio/gateway.sqlite3 create-invite \
  --instance primary --role member --ttl-hours 48 --note "New collaborator"

python3 server/gateway/cli.py --db /var/lib/cloud-studio/gateway.sqlite3 list-accounts
```
