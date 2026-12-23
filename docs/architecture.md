# 架构设计（Architecture）

本文描述 `multi-harness` 框架各组件的职责、数据流、任务与账本契约、`council` 事件链模型以及 `profile` / lease / worktree 治理机制。

## 1. 组件职责与数据流

| 组件 | 位置 | 职责 |
|---|---|---|
| `dsh-server-link` | `plugin/dsh-server-link/` | 在交互端注册 17 个 `server_*` 工具；维护常驻 SSH 分帧通道、运行回执、后台作业指纹验证、指标与脱敏 |
| `harness-task` | `scripts/harness-task` | 管理远端任务目录（`brief.md`、`results/`、`logs/`）与追加式 `ledger.jsonl` |
| `council` | `council/council.py` | 记录式三方评议 clerk：manifest 校验、阶段机、blocker 追踪、编号 tally、不可变事件链与恢复 |
| `HARNESS-RULES.md` | 仓库根目录 | 所有受治理 agent 任务的共享工程纪律（通过包装器注入） |
| `skills/` | `skills/*/SKILL.md` | 面向主持端与执行端的操作纪律（远端操作、交互派发、密钥卫生） |
| 通知钩子（可选） | 由使用者配置 | 接收脱敏后的 `status-only` 标题/正文（`--b64 <title_b64> <body_b64>`） |
| Agent 包装器（外置） | 由使用者自备 | 将任意 agent CLI 适配到本框架契约，负责规则注入、沙箱约束、代理探测与参数防覆盖 |

典型执行数据流：

```text
用户需求
  -> 主持端（DSH）拆分阶段，调用 server_harness new 建任务目录
  -> （重大变更）主持端准备 manifest，调用 council.py register / open-vote
  -> 主持端调用 server_codex / server_claude / server_dsh（显式 profile + cwd + task）
       1. 插件校验 profile / cwd / authorize / base 参数
       2. 写入 profile 获取 workspace lease；verify 额外创建一次性 git worktree
       3. prompt 经 base64 写入远端临时文件，作为 argv 传给包装器（避免占用 SSH stdin）
       4. 执行完成后记录 rc、可选失败分类（__DSH_CLASS__）、追加 ledger、清理 worktree/lease
       5. 输出 __DSH_RC__ / __DSH_FINAL__ / __DSH_TAIL__ 标记；若 background + notify 则调用通知钩子
  -> 主持端读取实际 diff / 测试日志 / results/，必要时执行 council ballot & tally
  -> 收尾清理临时目录与后台任务，任务目录长期保留作审计记录
```

## 2. 任务目录契约

根目录默认为 `/root/multi-harness`（可通过 `HARNESS_BASE` 或插件配置 `harnessBase` 覆盖）：

```text
<HARNESS_BASE>/<task-id>/
├── brief.md              # 任务说明（目标、范围、约束、验收标准、派活记录）
├── results/              # 各 harness 输出的结果文档（<harness>-<role>.md）
├── logs/                 # 各次调用的 stdout / stderr 持久化日志（不放 /tmp）
├── ledger.jsonl          # 追加式调度账本
└── worktrees/            # profile=verify 创建的一次性工作区（任务结束自动移除）
```

`<task-id>` 校验正则：`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`。

合成示例见 [../examples/task-example/](../examples/task-example/)。

## 3. Ledger 格式（`ledger.jsonl`）

每行一个 JSON 对象（UTF-8，追加写）：

1. **任务创建事件**（`task_created`）：

```json
{"ts": "2026-01-01T10:00:00+00:00", "event": "task_created", "task": "demo-task-001", "project": "/path/to/example-repo"}
```

2. **派发完成事件**（`dispatch`）：

```json
{"ts": "2026-01-01T10:05:00+00:00", "event": "dispatch", "task": "demo-task-001", "harness": "codex", "role": "review", "exit": 0, "log": "logs/dsh-codex-demo.log", "note": "cwd=/path/to/example-repo out=logs/dsh-codex-demo.out"}
```

若远端脚本追加 ledger 失败，会输出 `__DSH_LEDGER_FAILED__` 标记；插件会在结果中显式提示“ledger 写入失败”，但不会篡改原始命令退出码 `$rc`。

## 4. Council 事件链与 State 派生

`council/council.py` 采用 **事件溯源 + 派生快照 + fail-closed 校验** 模型：

- 数据目录（默认 `/root/multi-harness/council`，可经 `COUNCIL_ROOT` 覆盖）：
  - `state.json`：由事件链确定性重放派生的当前状态快照（schema 2）
  - `proposals/<id>/<ver>/`：固定保存提案正文与 `manifest.sha256` 字节
  - `records/<id>/<ver>/events/event-NNNNNN.json`：不可变哈希链事件（含 `seq`、`prev_sha256`、`digest` 与引用记录摘要）
  - `records/<id>/<ver>/rounds/round-NNNN.json`：每轮 `open-vote` 记录（含 deadline）
  - `records/<id>/<ver>/ballots/`：各席选票记录
  - `records/<id>/<ver>/blockers/`：显式或由 `block` 票自动产生的 blocker 及解决记录
  - `records/<id>/<ver>/tallies/tally-NNNN.json`：编号化的 preview/finalize 计票记录（不覆盖历史）
  - `records/<id>/<ver>/recovery/state-before-<seq>.json`：`recover --apply` 改写 state 前的备份
- 所有写入操作均在 clerk 锁保护下执行。
- `load_state` 会校验事件链并比对重放结果；若 `state.json` 损坏或漂移，则 fail-closed 并提示先执行 `recover --dry-run`。
- 只有通过 `recover --apply --authorize "<reason>"` 显式授权，才会备份旧状态、重写 `state.json` 并追加 `recover` 事件。
- 旧 schema 1 历史记录仅支持只读查看（`status` / `recover --dry-run`），拒绝任何 mutation。

## 5. 执行 Profile、Workspace Lease 与 Disposable Worktree

### Profile 定义（`lib/profiles.js`）

| Profile | 可写 | 验证类型 | 隔离方式 | 需额外授权 |
|---|---|---|---|---|
| `review` | 否 | `static` | 无 | 否 |
| `plan` | 否 | `static` | 无 | 否 |
| `verify` | 是 | `executed` | 一次性 `git worktree`（必填 `base`） | 否 |
| `implement` | 是 | `executed` | Canonical `workspace lease` | 否 |
| `privileged` | 是 | `executed` | `danger-full-access` + `workspace lease` | 是（`authorize:"privileged"`） |

### Workspace Lease（`lib/workspace.js`）

- 对工作区路径执行 `realpath -m` 得到 canonical path，取 SHA-256 前 32 位作为锁名。
- 锁目录路径：`<HARNESS_BASE>/.locks/workspaces/<sha>.lock`。
- 使用 `mkdir` 原子创建锁目录，并写入 `owner.json`（含 `runId`、`task`、`agent`、`profile`、`workspace`）。
- 同一 `runId` 可幂等重入；其他 `runId` 收到 `__DSH_LEASE__busy`（退出码 5）并拒绝启动。
- **传输断开不会自动释放锁**；只有远端脚本真实结束且 `owner.json` 中的 `runId` 匹配时才释放锁。

### Disposable Worktree（`profile=verify`）

- 在 `<HARNESS_BASE>/<task>/worktrees/<runId>`（无 `task` 时为 `<HARNESS_BASE>/.worktrees/<runId>`）执行 `git worktree add --detach <dir> HEAD`。
- 随后在 worktree 上获取 lease；执行结束时先移除 worktree 并 `prune`，再释放 lease。
- 若清理失败，会输出 `__DSH_WORKTREE__remove-failed` 或 `__DSH_LEASE__release-failed`，由 `formatAgent` 显式上报人工排查。

## 6. 常驻分帧 SSH 通道与幂等语义

`plugin/dsh-server-link/channel.js` 与 `channel-helper.sh` 实现了一套基于常驻 SSH 的长度分帧协议，用于规避频繁握手与 `ControlMaster` 在受限容器（如禁止 `link(2)`）下不可用的问题：

```text
本地 -> 远端:  PING
远端 -> 本地:  PONG

本地 -> 远端:  RUN <id> <base64_script>
远端 -> 本地:  PID <id> <pid> <startTicks> <bootId>
               DONE <id> <rc> <outB64Len> <errB64Len> <T|F>
               <outB64>
               <errB64>
```

关键可靠性保障：

- **串行队列 + generation 归属**：旧子进程的迟到事件不会结算新请求。
- **帧 id 校验**：外来请求帧连同 body 一并跳过丢弃。
- **Accept 后不重放**：仅在 `RUN` 尚未写出时允许回退一次性 SSH；一旦接受，断连或超时只返回 `unknown` 或 `detached`（附带 `pid` / `startTicks` / `bootId`）。
- **PID 归属验证**：`server_job kill/kill9` 必须在 `/proc/sys/kernel/random/boot_id` 与 `/proc/<pid>/stat` 第 22 字段（`starttime`）均匹配时才发信号，防止 PID 复用或重启后误杀。

## 7. 轻量指标与脱敏

- 插件每次工具调用向 `${DSH_SERVER_LINK_DIR}/metrics.jsonl` 追加一条 JSONL 记录：`ts`、`tool`、`durationMs`、`outcome`（`ok`/`error`/`unknown`）、`retryNeeded`、`runId`/`jobId`，agent 工具额外记录 `promptBytes`、`outputBytes`、`tokenEstimate`（`Math.ceil((promptBytes + outputBytes) / 4)` 估算值）。
- 不记录 prompt 原文、回答正文或凭证。
- `lib/redact.js` 在本地与远端（`REDACT_SED`）使用同口径规则对私钥块、`sk-`/`gh*_`/`AKIA`/`xox*-`、`Bearer` 与常见 `api_key/token/secret/password` 赋值进行脱敏。
