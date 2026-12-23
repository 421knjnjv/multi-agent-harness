# 使用手册（Usage）

## 1. 任务目录与账本（`scripts/harness-task`）

```bash
# 可选：自定义任务根目录（默认 /root/multi-harness）
export HARNESS_BASE="/root/multi-harness"

# 新建任务目录（自动创建 brief.md、results/、logs/、ledger.jsonl）
./scripts/harness-task new fix-parser-20260101 /path/to/repo

# 列出所有任务及状态
./scripts/harness-task list

# 查看某个任务的 brief 摘要、文件清单与最近 5 条 ledger
./scripts/harness-task status fix-parser-20260101

# 手动追加一条调度记录
./scripts/harness-task ledger fix-parser-20260101 codex review 0 logs/codex-review.log "static review ok"
```

通过 `server_harness` 工具可在交互端完成同样操作（`action: "new" | "status" | "list" | "ledger"`）。调用 `server_codex` / `server_claude` / `server_dsh` 时传入 `task: "fix-parser-20260101"`，日志会自动落入该任务 `logs/` 并在完成时自动追加 `ledger.jsonl`。

## 2. 执行 Profile 说明

受治理调用必须**显式**指定 `profile`（或兼容的 `layer`/`mode`）与 `cwd`：

| 场景 | 推荐调用 | 说明 |
|---|---|---|
| 方案起草 / 只读评审（GPT 席位） | `server_codex {profile:"review", cwd:"<task-dir>", task:"<id>", prompt:"..."}` | 唯一 GPT 投票路由，只读 |
| 静态分析（可走中转，无票） | `server_codex {profile:"plan", layer:"exec", cwd:"<task-dir>", prompt:"..."}` | 只读分析 |
| 独立验证（一次性 worktree） | `server_codex {profile:"verify", cwd:"<repo>", base:"<repo>", task:"<id>", prompt:"..."}` | 自动创建/移除 worktree |
| 中转实现（持有租约） | `server_codex {profile:"implement", cwd:"<repo>", task:"<id>", prompt:"..."}` | 写入 + `workspace lease` |
| Claude 只读评估 / 评审 | `server_claude {profile:"review", cwd:"<task-dir>", task:"<id>", prompt:"..."}` | `plan` 模式，建议禁用 Bash |
| Claude 隔离验证 | `server_claude {profile:"verify", cwd:"<repo>", base:"<repo>", task:"<id>", prompt:"..."}` | write + 一次性 worktree |
| Claude 常规实现 | `server_claude {profile:"implement", cwd:"<repo>", task:"<id>", prompt:"..."}` | write + `workspace lease` |
| DSH 独立问答 / 评审 | `server_dsh {cwd:"<task-dir>", task:"<id>", prompt:"..."}` | `cwd` 必填，支持 `sessionId` 续跑 |
| 特权操作（谨慎使用） | 任意受治理工具 `{profile:"privileged", authorize:"privileged", cwd:"...", ...}` | 需显式授权标记 |

> 长任务（预估超过 120 秒）请传 `background: true`，记录 `jobId` 后结束本轮；切勿轮询等待。

## 3. Council 三方评议流程

数据目录由 `COUNCIL_ROOT` 控制（默认 `/root/multi-harness/council`）。

### 3.1 准备审查输入清单（manifest）

```bash
TASK_DIR="${HARNESS_BASE:-/root/multi-harness}/fix-parser-20260101"
(cd "$TASK_DIR" && sha256sum brief.md proposal.md > review-inputs.sha256)
```

### 3.2 注册提案（`register`）

```bash
python3 council/council.py register fix-parser-20260101 v1 "$TASK_DIR/proposal.md" \
  --title "Fix parser boundary checks" \
  --manifest "$TASK_DIR/review-inputs.sha256" \
  --manifest-root "$TASK_DIR" \
  --allow-root "${HARNESS_BASE:-/root/multi-harness}"
```

命令会返回 `proposal_sha256` 与 `baseline_sha256`（manifest 摘要），请分别将返回值赋给 shell 变量 `PROPOSAL_SHA256` 和 `BASELINE_SHA256`，投票时必须显式传入这两个摘要。

### 3.3 开启投票轮次（`open-vote`）

```bash
python3 council/council.py open-vote fix-parser-20260101 v1 \
  --deadline 2026-12-31T18:00:00+08:00
```

`--deadline` 必须包含显式时区。

### 3.4 三席提交选票（`ballot`）

票型支持 `agree` / `request_changes` / `block` / `abstain`：

```bash
python3 council/council.py ballot fix-parser-20260101 v1 gpt agree \
  --round 1 \
  --proposal-sha256 "${PROPOSAL_SHA256:?}" \
  --baseline-sha256 "${BASELINE_SHA256:?}" \
  --evidence "$TASK_DIR/results/codex-review.md" \
  --reason "边界条件覆盖完整，无越界改动"

python3 council/council.py ballot fix-parser-20260101 v1 claude agree \
  --round 1 \
  --proposal-sha256 "${PROPOSAL_SHA256:?}" \
  --baseline-sha256 "${BASELINE_SHA256:?}" \
  --evidence "$TASK_DIR/results/claude-review.md" \
  --reason "实现成本低，可验证"

python3 council/council.py ballot fix-parser-20260101 v1 dsh agree \
  --round 1 \
  --proposal-sha256 "${PROPOSAL_SHA256:?}" \
  --baseline-sha256 "${BASELINE_SHA256:?}" \
  --evidence "$TASK_DIR/results/dsh-review.md" \
  --reason "核验清单与风险关闭条件清晰"
```

### 3.5 Blocker 管理（可选）

`block` 票会自动创建 blocker；也可手工添加和关闭：

```bash
# 添加 blocker
python3 council/council.py blocker add fix-parser-20260101 v1 \
  --owner dsh --condition "补充超长输入边界测试"

# 关闭 blocker
python3 council/council.py blocker resolve fix-parser-20260101 v1 B-0001 \
  --resolved-by dsh --evidence "$TASK_DIR/results/blocker-resolution.md"
```

### 3.6 计票（`tally`）

```bash
# 预览（不改变投票阶段）
python3 council/council.py tally fix-parser-20260101 v1 --preview

# 正式结算（通过则 frozen；未通过且累计失败 < 3 进入 question，>= 3 进入 escalated）
python3 council/council.py tally fix-parser-20260101 v1 --finalize
```

### 3.7 校验、恢复与迁移（`verify` / `recover` / `migrate`）

```bash
# 查看状态（JSON）
python3 council/council.py status --json

# 校验事件链与全部引用记录摘要
python3 council/council.py verify fix-parser-20260101 v1

# 恢复前先只读诊断（不修改文件、不建锁）
python3 council/council.py recover --dry-run

# 确认可从事件链恢复后，显式授权执行（自动备份原 state.json）
python3 council/council.py recover --apply --authorize "state snapshot drift after crash"

# 检查 schema 2 无事件链旧数据迁移
python3 council/council.py migrate --dry-run
```

退出码速查：`0` 成功/通过；`2` tally 未通过；`3` 非法输入/阶段；`4` 完整性错误/不可恢复；`5` 锁超时；`6` 身份/证据策略不满足。

## 4. 后台任务与断连对账（`server_job`）

```text
server_job {op:"list"}                       # 列出任务并探测存活与归属
server_job {op:"status", jobId:"<id>"}       # 查看状态与最近 20 行日志
server_job {op:"logs", jobId:"<id>", lines:200}
server_job {op:"reconcile"}                  # 对账状态为 unknown 的运行回执
server_job {op:"kill", jobId:"<id>"}         # 校验 bootId + startTicks 后发送 SIGTERM
server_job {op:"kill9", jobId:"<id>"}        # 校验归属后发送 SIGKILL
```

`mismatch`（PID 复用或主机重启）和 `unverified`（缺启动指纹）状态下，`kill` / `kill9` 会直接拒绝发送信号。
