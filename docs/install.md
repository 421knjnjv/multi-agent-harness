# 安装与初始化（Install）

> **推荐使用自备的 agent harness**（如 DSH、Codex CLI、Claude Code），在授权范围内读写代码、操作终端，完成安装、配置、调试与维护。**不推荐手动部署**，容易遗漏配置、偏离文档步骤，增加排查难度。出错时请让 agent 按[常见报错与排查](troubleshooting.md)核对日志和运行环境。

本文说明如何在交互端与远端执行服务器上部署 `multi-harness` 框架。

## 1. 环境要求

- **交互端（运行 DSH 插件）**：
  - Node.js 20+（推荐 22/24 LTS）
  - OpenSSH 客户端（`ssh`、`scp`）
  - DSH 宿主环境（提供 `@deepseek-ai/dsh-tools`）
- **远端执行服务器**：
  - Linux + Bash 4/5
  - Python 3.9+（运行 `council/council.py` 与 `scripts/harness-task` 账本写入）
  - `git`（`profile=verify` 一次性 worktree 需要）
  - `coreutils`（`base64`、`sha256sum`、`realpath`、`mktemp`、`timeout`）
  - 可选：`util-linux`（`setpriv` 沙箱预检）、`curl`（可选代理探测与 webhook 通知）
  - 使用者自备的 agent CLI 及包装脚本（见 [integration.md](integration.md)）

## 2. 部署框架文件到远端服务器

将本仓库复制到服务器受控目录（例如 `/opt/multi-harness-framework`）：

```bash
# 在远端执行
mkdir -p "${HARNESS_BASE:-/root/multi-harness}/council"
cp HARNESS-RULES.md "${HARNESS_BASE:-/root/multi-harness}/HARNESS-RULES.md"

# 安装任务 CLI 到 PATH（示例）
install -m 0755 scripts/harness-task /usr/local/bin/harness-task

# 确认可运行
harness-task list
python3 council/council.py status --json
```

> 建议把共享规则文件也软链为远端 DSH 的全局指令文件（若你的 DSH 安装启用了 user-global `AGENTS.md`）。

## 3. 安装 `dsh-server-link` 插件（交互端）

插件加载、完整测试及能力合同校验均需要宿主提供 `@deepseek-ai/dsh-tools`。可通过本地目录或打包方式安装到你的 DSH 插件目录：

```bash
# 校验能力合同与单元测试
(cd plugin/dsh-server-link && npm test)
```

将 `plugin/dsh-server-link/` 挂载或安装到你的 DSH 插件加载路径，启用其中的 `cordis.patch.yml`。

## 4. SSH 密钥与配置文件

1. 准备专用 SSH 密钥（权限必须为 `600`）：

```bash
mkdir -p "${DSH_SERVER_LINK_DIR:-$HOME/.dsh/server-link}"
chmod 700 "${DSH_SERVER_LINK_DIR:-$HOME/.dsh/server-link}"
ssh-keygen -t ed25519 -f "${DSH_SERVER_LINK_DIR:-$HOME/.dsh/server-link}/id_ed25519" -C "multi-harness-link"
chmod 600 "${DSH_SERVER_LINK_DIR:-$HOME/.dsh/server-link}/id_ed25519"
ssh-copy-id -i "${DSH_SERVER_LINK_DIR:-$HOME/.dsh/server-link}/id_ed25519.pub" -p 22 deploy@example.com
```

2. 复制示例配置并按需编辑：

```bash
cp examples/server-link.config.example.json "${DSH_SERVER_LINK_DIR:-$HOME/.dsh/server-link}/config.json"
chmod 600 "${DSH_SERVER_LINK_DIR:-$HOME/.dsh/server-link}/config.json"
```

3. 首次调用 `server_status` 确认 SSH 连通性、远端项目路径、代理状态与指标文件均正常。

## 5. 可选：配置代理

仅当你的账号型 agent 需要通过 HTTP/HTTPS 代理访问上游服务时配置：

- 在 `config.json` 中设置 `"proxyUrl": "<代理 URL>"`，或删除该字段并设置插件宿主环境变量 `PROXY_URL`。显式空字符串也会覆盖环境变量。
- `server_status` 会对配置的代理执行有界探测（3s TCP + 8s HTTP）。
- 留空表示不启用代理；框架不会静默回退到其他未配置的代理端口。

## 6. 可选：配置通知钩子

1. 复制示例脚本到受控位置并赋权：

```bash
install -m 0700 examples/notify-hook.example.sh /usr/local/bin/harness-notify
```

2. 在远端环境（例如 `~/.profile` 或包装环境脚本）设置：

```bash
export NOTIFY_WEBHOOK_URL="https://hooks.example.com/notify"
export NOTIFY_WEBHOOK_TOKEN="replace-with-your-token"
```

3. 在插件 `config.json` 中设置 `"notifyCommand": "/usr/local/bin/harness-notify"`，或设置环境变量 `HARNESS_NOTIFY_CMD`。

> 切勿把真实 webhook token 写入版本库或打印到日志中；请参阅 [../skills/secret-hygiene/SKILL.md](../skills/secret-hygiene/SKILL.md)。

## 7. 常驻与 systemd 说明（可选）

框架本身（`harness-task`、`council.py`、`dsh-server-link` 插件）不需要额外的常驻守护进程：

- `dsh-server-link` 由 DSH 宿主按插件生命周期管理，卸载时自动关闭常驻 SSH 通道。
- `harness-task` 与 `council.py` 均为按需执行的 CLI。
- 后台任务通过 `setsid nohup` 启动，并由 `bootId + startTicks` 校验进程身份。
- 如果你在服务器上额外运行了本地代理或自建 webhook 转发器，建议通过 systemd 服务托管，并加入 `server-ops` 中的服务白名单，避免收尾清理时误杀。
