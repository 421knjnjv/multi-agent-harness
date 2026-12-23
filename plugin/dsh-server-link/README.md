# dsh-server-link

把远端执行服务器变成 DSH 的固定 SSH 通道，不再每个会话重新交接 host / key / 路径。

> 本插件不包含任何 agent CLI 本体或包装脚本；`server_codex` / `server_claude` / `server_dsh` 调用的命令均可通过环境变量或 `config.json` 配置。接入契约见仓库根目录 `docs/integration.md`。

默认配置目录：`${DSH_SERVER_LINK_DIR:-$HOME/.dsh/server-link}`（700）

- 配置文件：`config.json`（示例见仓库 `examples/server-link.config.example.json`）
- 私钥：`id_ed25519`（600；首次运行可从 `$HOME/.ssh/id_ed25519` 复制，或通过 `SSH_KEY` 指定）
- 后台任务记录：`jobs.json`
- 运行回执：`runs.json`（runId、状态、pid 启动指纹）
- 指标：`metrics.jsonl`（tool/durationMs/outcome/retryNeeded/tokenEstimate）
- 超长输出落盘：`out/`
- 能力合同：`capabilities.json`（工具表、profile、默认包装器名、代理与通知约定）

打包前校验：`npm run check-capabilities`（同时挂在 `npm test` 与 `prepack`）。

<!-- CAPABILITIES:BEGIN -->
> 本块由 `capabilities.json` 生成，不要手改；`npm run check-capabilities` / `prepack` 会校验。

- 插件版本：`0.10.0`
- 工具（17）：`server_status`、`server_ensure`、`server_exec`、`server_job`、`server_build`、`server_codex`、`server_dsh`、`server_claude`、`server_harness`、`server_put`、`server_get`、`server_read`、`server_write`、`server_edit`、`server_log`、`server_notify`、`server_config`
- 执行 profile：`review`、`plan`、`verify`、`implement`、`privileged`
- Codex `exec`：`codex-exec` · model=`configured-exec-model` · seat=无票 · context=128000
- Codex `review`：`codex-review` · model=`configured-review-model` · seat=`gpt` · context=128000
- Codex `test`：`codex-test` · model=`configured-verify-model` · seat=无票 · context=128000
- Claude：`claude-harness` · model=`configured-claude-model` · seat=`claude`
- 代理：未默认启用（经 `PROXY_URL` 配置）（fallbackEnabled=false）
- 通知默认：`status-only`（hookEnv=`HARNESS_NOTIFY_CMD`，redaction=true）
- 指标：`${DSH_SERVER_LINK_DIR:-$HOME/.dsh/server-link}/metrics.jsonl` · 字段 `durationMs`、`outcome`、`retryNeeded`、`tokenEstimate` · token=bytes/4 approximation for agent tools
<!-- CAPABILITIES:END -->

## 工具（v0.10.0，共 17 个）

### 基础

- `server_status`：本机 ssh、密钥、远端主机/工具链/项目路径/后台任务数、可选代理（`PROXY_URL` / `config.proxyUrl`）健康探测与最近 24h 指标汇总
- `server_ensure`：检查/安装 openssh-client，补齐密钥副本
- `server_config`：查看当前配置（不输出密钥内容）

### 执行

- `server_exec`：在远端执行命令；脚本经 stdin 送达，不需要转义
  - `background: true`：后台运行，立刻返回 `jobId` / `pid`
  - `cwd`：执行前 `cd` 到远端目录；`timeoutMs` 默认 120000（background 下不生效）
  - `timeoutMs` 是前台等待上限：到点不杀，命令自动转入后台并返回 `jobId`
  - 每次执行返回 `run: run-...`，回执落在 `runs.json`；请求一旦被接受，断连/超时只报 `unknown` 或 `detached`，**不自动重放**
- `server_build`：在 `remoteProject` 执行构建（默认 Gradle 或自定义 `buildCmd`）；前后自动获取/释放 `workspace lease`
- `server_log`：查看远端日志尾部

### 执行 profile

受治理的 agent 调用必须显式传 `profile`（`server_codex` / `server_claude`）或兼容的 `layer` / `mode`，并且必须显式传 `cwd`；省略路由直接报错。

| profile | 权限 | 验证类型 | 说明 |
|---|---|---|---|
| `review` | 只读 | static | 评审席位路由（如 `server_codex profile=review`） |
| `plan` | 只读 | static | 静态分析；Codex 可走 relay（无票），Claude 固定 plan 模式（禁用 Bash） |
| `verify` | workspace-write，一次性 git worktree | executed | 需 `base`；自动创建/移除 worktree |
| `implement` | workspace-write，workspace lease | executed | Codex 走 relay，Claude 走 write |
| `privileged` | danger-full-access | executed | 需 `authorize:"privileged"`，单独授权 |

### Agent（可配置的远端 agent 入口）

- `server_codex`：调用可配置的 Codex 包装器（默认命令名 `codex-exec` / `codex-review` / `codex-test`，可通过 `AGENT_CODEX_*_CMD` 或 `config.codexWrappers` 配置）
- `server_dsh`：调用服务器侧 DSH CLI（默认 `dsh --profile headless`，可通过 `AGENT_DSH_CMD` 或 `config.dshCmd` 配置）
- `server_claude`：调用可配置的 Claude Code 包装器（默认 `claude-harness`，可通过 `AGENT_CLAUDE_CMD` 或 `config.claudeWrapper` 配置）
- 三个 agent 工具均支持 `task` 参数：日志落到 `<HARNESS_BASE>/<task>/logs/`，结束时自动追加 `ledger.jsonl`

### 多 harness 协同与通知

- `server_harness`：调用 `HARNESS_TASK_CMD`（默认 `harness-task`，对应仓库 `scripts/harness-task`）管理任务目录与账本
- `server_notify`：调用可配置的通知钩子（`HARNESS_NOTIFY_CMD` / `config.notifyCommand`），默认 `status-only` + `redact` 脱敏，未配置时跳过并给出提示。通用 webhook 示例见仓库 `examples/notify-hook.example.sh`

### 文件与后台任务

- `server_read` / `server_write` / `server_edit`：原子写（保留原权限、支持软链解析）、带行号读取、字面替换编辑
- `server_put` / `server_get`：上传/下载文件或目录（`scp -r`），自动建父目录并校验落地
- `server_job`：管理后台任务（`status` / `logs` / `kill` / `kill9` / `list` / `reconcile`），基于 `bootId + startTicks` 校验进程归属

## 长连通道与安全语义

- `channel.js` + `channel-helper.sh`：常驻 SSH + 长度分帧协议（二进制安全、串行队列、generation 归属、帧 id 匹配、输出截断标记）。
- 只有尚未写出 `RUN` 的失败允许回退一次性 SSH；一旦接受，断连/超时只报 `unknown`/`detached`，绝不自动重放。
- 代理（`PROXY_URL`）默认留空不启用；若配置后探测失败，不会静默回退到其他代理，也不会自动改用中转层。
- 通知默认 `status-only` 且经 `lib/redact.js` / `REDACT_SED` 脱敏，不附带 agent 回答正文或凭证。

## 运行测试

```bash
cd plugin/dsh-server-link
npm test
```

> 注：完整测试与能力合同校验会加载 `index.js`，需要 Node.js 20+ 和宿主提供的 `@deepseek-ai/dsh-tools`。
