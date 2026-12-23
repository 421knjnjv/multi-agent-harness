---
name: server-ops
description: 用于服务器会话、SSH 远端操作和临时构建的操作纪律。约定工作目录、工具入口、命令合批、断连对账、后台任务、通知钩子、收尾清理和浏览器串行规则；含三方评议（council）席位口径。调用 server_* 或操作远端文件前使用。
---

# 服务器操作纪律

## 0. 先选工作方式和项目

- **持续在服务器工作**：如果新建会话已有可用的远程执行环境，开工前用只读检查确认 `hostname`、`pwd` 和项目身份。如果当前会话未切换执行位置，用 `server_*` 工具访问远端，并在每次调用中明确远端目录或绝对路径。
- **临时构建**：用 `server_config` 核对连接目标与 `remoteProject`，用 `server_exec` 显式传入项目的绝对 `cwd`，执行构建任务。构建后报告项目、退出码、关键日志和产物绝对路径。

| 项目 | 服务器源码路径（示例） | 构建任务（示例） |
|---|---|---|
| `<project-a>` | `/path/to/project-a` | `:app:assembleRelease` |
| `<project-b>` | `/path/to/project-b` | `build` |

调用 `server_build` 前先核对 `remoteProject` 与 `buildTask` 的当前配置。长任务记录 `jobId`，断连后先查原任务与产物状态。

## 1. 区分本地与远端路径

本地工作目录与服务器目录可能同名但位于不同主机。写文件前先确认目的地：

- 本机会话的本地文件 → 本地 `read` / `write` / `edit`
- 从本机会话访问远端文件 → `server_read` / `server_write` / `server_edit` / `server_put`
- 远端路径尽量使用绝对路径

## 2. 注意相对路径基准

| 入口 | 相对路径基准 |
|---|---|
| `server_read` / `server_write` / `server_edit` / `server_put` / `server_get` | 配置项 `remoteProject` |
| `server_exec` | 默认远端用户家目录；脚本里显式 `cd` 或传 `cwd` |

混淆这两者是最常见的返工来源。

## 3. 删改前先确认目标

远端安全守卫只是启发式，不能完全依赖。删除或批量修改前：

- 先 `ls` 确认目标路径与内容；
- 尽量使用精确的绝对路径，或先移动到 `/tmp/trash/`；
- 禁止通配清理 `/tmp/*`；只删除本次任务创建的临时文件。

## 4. 合批减少往返

单次 SSH 执行存在固定网络往返成本。**同一次回复里要跑多条互不依赖的只读检查时，合并为一个脚本一次执行**：

- 好：`set -e; ls -l A; sed -n '1,80p' B; grep -n foo C`
- 差：连续调用多次，每次只跑一条无依赖命令

控制单次输出体积，避免大文件挤爆上下文；探查大文件时用 `head -c 4000` 或按行读取。

## 5. 断连与超时：区分是否已被接受

`server_exec` 返回 `run: run-...`。**请求一旦被接受（accepted），断连或超时只报 `unknown` 或 `detached`，不会自动重跑**。

- 看到 `unknown`：不要原样重发，先用 `server_job {op:"reconcile"}` 按 `bootId + startTicks` 对账，必要时查看 `ps` / 日志。
- 只有明确是「连接建立前」的失败（无 `runId`，或 `exit=255` 且 stderr 为连接握手错误）才重试一次。
- `exit=1` / `exit=2` 是远端命令自身问题，应先查 stderr，不要盲目重试。
- **超时不等于失败**：`server_exec` 到点转入后台并返回 `jobId` + `run`。按 `jobId` 用 `server_job` 查/停，不要重发导致双份负载。
- `kill` / `kill9` 仅在进程启动指纹验证通过后发信号；`mismatch`（pid 复用/主机重启）或 `unverified`（缺指纹旧记录）会直接拒绝。
- 若配置了代理（`PROXY_URL`），`server_status` 会做有界健康探测；代理失败会分类为 `proxy_unavailable / auth / quota / unknown`，**不会静默回退到其他代理，也不会自动改用中转层**。

## 6. 服务器侧 agent 与 council 席位

本机 DSH 是交互终端与 council 主持/记录席。远端 agent 通过 `server-link` 工具调用，能力契约以 `plugin/dsh-server-link/capabilities.json` 为准：

| 入口 | 席位/票 | 用途 |
|---|---|---|
| `server_codex profile=review` | GPT（1 票） | 起草方案、回应质询、集成评审；唯一 GPT 投票路由 |
| `server_codex profile=plan` | 默认 GPT；`layer=exec` 时无票 | 只读静态分析 |
| `server_codex profile=verify`（需 `base`） | 无票 | workspace-write + 一次性 git worktree |
| `server_codex profile=implement` | 无票 | 中转写入 + workspace lease |
| `server_claude profile=plan/review` | Claude（1 票） | 只读静态分析，plan 模式禁用 Bash |
| `server_claude profile=verify`（需 `base`） | Claude | write + 一次性 git worktree |
| `server_claude profile=implement` | Claude | write + workspace lease |
| `server_dsh` | DSH（1 票） | 服务器侧独立问答/评审；`cwd` 必填，不参与 profile/lease |

核心约束：

- 受治理 agent 调用必须**显式**传 `profile`（或兼容 `layer` / `mode`）和 `cwd`；省略直接报错。
- 写入 profile 启动前自动获取 canonical workspace 租约（lease）；同工作区已有其他 owner 时拒绝启动。
- `verify` 需要 `base`（git 仓库路径），自动创建和清理一次性 worktree。
- `profile=privileged` 必须同时传 `authorize:"privileged"`。
- 包装器应拒绝 `--sandbox` / `--model` / `-c` 等路由覆盖参数；共享规则（`HARNESS-RULES.md`）在写入路径缺失时应 fail-closed（exit 78）。
- prompt 通过 base64 落到远端临时文件再作为 argv 传给 CLI；不要使用 `codex exec -` 或 `echo ... | dsh`（SSH stdin 已被脚本通道占用）。
- 避免拿高成本 agent 当 `echo` 探活；日常健康检查用 `server_status` / `server_config`。

### council（三方评议）

- 数据目录默认 `${HARNESS_BASE:-/root/multi-harness}/council/`（可通过 `COUNCIL_ROOT` 覆盖）。
- 只有三席对同一提案版本和基线明确同意且无未关闭 blocker 才通过；缺票、弃权、阻止、超时、旧版本、正文/基线变化均不通过。
- 常用命令：
  - `python3 council/council.py status --json`
  - `python3 council/council.py register <id> v1 <file> --title <title> --manifest <manifest.sha256> --manifest-root <task-dir>`
  - `python3 council/council.py open-vote <id> v1 --deadline <ISO8601>`
  - `python3 council/council.py ballot <id> v1 <gpt|dsh|claude> <vote> --round 1 --proposal-sha256 <sha> --baseline-sha256 <manifest-sha> --evidence <file> --reason "..."`
  - `python3 council/council.py blocker add|resolve ...`
  - `python3 council/council.py tally <id> v1 --preview|--finalize`
  - `python3 council/council.py verify <id> v1`
  - `python3 council/council.py recover --dry-run`
  - `python3 council/council.py migrate --dry-run`
- `state.json` 是事件链的派生快照；两者不一致时先 `recover --dry-run`，不要手改 state 或删事件。
- 退出码：0 成功/通过；2 tally 未通过；3 非法输入/阶段/旧 schema；4 完整性或不可恢复；5 锁超时；6 身份/证据策略。
- 任何 harness 的结论都要经过实际 `git diff` / 构建日志 / 测试结果核验后再采信。

## 7. 长任务与通知：下发即结束

**硬要求：禁止在本端挂监听。** 不写 `while`/`sleep` 轮询 `server_job`，不守 `tail -f`，不反复拉日志。

流程：

1. 长任务用 `background: true` 下发（如 `server_codex` / `server_dsh` / `server_claude` / `server_build`）；
2. 若已配置通知钩子（`HARNESS_NOTIFY_CMD` / `config.notifyCommand`），任务结束时自动脱敏并发送 `status-only` 通知；
3. 记录 `jobId`、日志路径、产物路径后，**本轮结束**；
4. 收到完成通知后再起一轮：看日志、取产物、做清理。

通知要求：

- 标题说明结果（完成/失败/中断）；正文包含退出码、产物路径/大小/sha256 摘要与日志路径；
- 保持 `status-only`：不包含 agent 回答全文、prompt 或凭证，并经过脱敏管道。

## 8. 收尾清理残留

每次任务结束前按顺序检查并给出回执：

1. **清点**：检查相关临时进程、监听端口和 `/tmp` 占用（`ps`、`ss -lntp`、`du -sh /tmp/* | sort -rh | head`）。
2. **判定**：`ppid=1`、cwd 在 `/tmp`、启动时间落在本次任务内且不在服务白名单内 → 残留。
3. **清理**：先 `kill -TERM <pid>` 等 3 秒再 `kill -KILL <pid>`；精确删除 `/tmp/<本次任务目录>`（禁止通配 `/tmp/*`）。
4. **复检**：确认无残留临时进程，且 `server_job op:"list"` 无非预期的运行中任务；对比前后磁盘/内存情况。

维护一份明确的生产服务白名单（如 SSH、反向代理、容器运行时、业务 systemd 服务等），凡 `systemctl is-active <unit>` 为 active 的服务不得误杀。

## 9. 浏览器与高资源任务：串行、自限时、日志持久化

- **同一时刻只允许一个高资源浏览器任务**（如 headless chromium 冒烟/截图），避免多实例耗尽内存和 CPU 导致 SSH 无响应。
- **必须自限时**：为浏览器或重型命令加上 `timeout -k 5 120 ...`，并在 `finally` 或结束钩子里清理子进程。
- **关键日志不要只放 `/tmp`**：`/tmp` 可能是 tmpfs，重启即丢；需要排查事故的日志应写入持久化目录（如任务目录 `logs/`）。
- 过载现象区分：TCP 建连快但 SSH 长时间不返回 banner 往往是系统过载而非失联；此时避免高频重连探测，以免进一步耗尽 sshd 槽位。
