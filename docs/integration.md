# Agent Harness 接入指南（Integration）

> **声明**：本项目不包含任何 agent 程序本体（如 Codex CLI、Claude Code、DSH），**也不包含调用它们的包装脚本**。框架只定义可配置的调用接口与安全契约，由使用者按自身环境、账号与模型自行编写包装器脚本。

本文完整说明如何把任意非交互式 agent CLI 包装成 `dsh-server-link` 可调用的受治理命令。

## 1. 包装器入口配置

插件通过以下配置项/环境变量调用包装器（默认值均为 PATH 中的命令名）：

| 工具 / 路由 | 默认命令名 | 环境变量 | `config.json` 字段 |
|---|---|---|---|
| `server_codex`（`implement` / `exec`） | `codex-exec` | `AGENT_CODEX_EXEC_CMD` | `codexWrappers.exec` |
| `server_codex`（`review`） | `codex-review` | `AGENT_CODEX_REVIEW_CMD` | `codexWrappers.review` |
| `server_codex`（`verify` / `test`） | `codex-test` | `AGENT_CODEX_TEST_CMD` | `codexWrappers.test` |
| `server_claude` | `claude-harness` | `AGENT_CLAUDE_CMD` | `claudeWrapper` |
| `server_dsh` | `dsh` | `AGENT_DSH_CMD` | `dshCmd` |

## 2. 接口契约

### 2.1 Profile 与权限语义

所有受治理调用必须显式声明 `profile`（或兼容的 `layer` / `mode`）和 `cwd`：

| Profile | 写入权限 | 验证语义 | 隔离要求 | 包装器建议行为 |
|---|---|---|---|---|
| `review` | 只读 | `static` | 无 | 强制只读沙箱/禁用写工具与 Bash；共享规则缺失仅告警 |
| `plan` | 只读 | `static` | 无 | 同上 |
| `verify` | 可写 | `executed` | 一次性 `git worktree`（框架自动创建/移除） | 强制 `workspace-write`；共享规则缺失直接 exit 78 |
| `implement` | 可写 | `executed` | `workspace lease`（框架自动获取/释放） | 强制 `workspace-write`；共享规则缺失直接 exit 78 |
| `privileged` | 可写（全权限） | `executed` | 需 `authorize:"privileged"` | 仅在环境变量 `CODEX_PRIVILEGED_AUTH=1` 时放行全权限模式 |

### 2.2 参数调用格式

插件在远端生成脚本后按以下方式调用你的包装器：

- **Codex 类包装器**：
  - `review` / `test`：`<wrapper> exec --skip-git-repo-check -C '<cwd>' -o "$o" -- "$(cat "$p")" > "$l" 2>&1`
  - `exec`：`<wrapper> exec --sandbox <sandbox> --skip-git-repo-check -C '<cwd>' -o "$o" -- "$(cat "$p")" > "$l" 2>&1`
  - `privileged` 会在命令前加 `CODEX_PRIVILEGED_AUTH=1`
- **Claude 类包装器**：
  - `<wrapper> <plan|write> --session-id '<uuid>' -- "$(cat "$p")" > "$o" 2> "$l"`（续跑时为 `--resume '<uuid>'`）
  - 最终回答写 stdout（重定向到 `$o`），诊断写 stderr（重定向到 `$l`）
- **DSH headless**：
  - `<dshCmd> --profile headless [--session-id '<id>'] [--json] -- "$(cat "$p")" > "$o" 2> "$l"`

**为什么不走 stdin 传 prompt？** 因为 SSH 的 stdin 已被框架用于传输整段执行脚本（避免多层引号转义与 argv 长度限制）。因此插件会先把 prompt 用 base64 写入远端临时文件 `"$p"`，再以 argv `"$(cat "$p")"` 传给包装器，退出时由 `trap 'rm -f "$p"' EXIT` 清理。

### 2.3 必填 `cwd` 与 Task 日志落盘

- `cwd` 必须显式传入；远端脚本先 `cd <cwd>`，失败直接退出 2。
- 传了 `task` 时，日志文件（`.out` / `.log`）落在 `<HARNESS_BASE>/<task>/logs/`；未传时落在 `/tmp/`。
- 执行完成后框架自动调用 `<HARNESS_TASK_CMD> ledger <task> <harness> <role> "$rc" "$l" "cwd=$cwd out=$o ..."` 追加账本。

### 2.4 Stdout 标记协议

外层框架脚本会在包装器退出后输出以下标记，`formatAgent` 据此解析权威结果：

| 标记 | 含义 |
|---|---|
| `__DSH_RC__<n>` | 包装器权威退出码；缺失时插件报告 `exit=unknown` |
| `__DSH_CLASS__<cls>` | 可选失败分类：`ok` / `proxy_unavailable` / `quota` / `auth` / `unknown` |
| `__DSH_FINAL__` | 最终回答（`$o` 内容）起始标记 |
| `__DSH_TAIL__` | 诊断日志尾（`$l` 最后 15 行）起始标记 |
| `__DSH_LEDGER_FAILED__` | 追加 ledger 失败时输出，提示账本可能缺失 |
| `__DSH_LEASE__*` / `__DSH_WORKTREE__*` | 租约与 worktree 创建/释放/清理状态 |

> **关键约定**：包装器本身**不要**吞掉子进程退出码，也不要伪造 `__DSH_RC__`；只要把最终回答写到 `-o` 指定文件（或 stdout）并把诊断日志写到 stderr/log 即可。

### 2.5 退出码约定

| 退出码 | 语义 |
|---:|---|
| 0 | 正常完成 |
| 1 | agent CLI 自身报错或代理不可用等运行时错误 |
| 2 | 参数非法、子命令不被允许、或检测到被拒绝的覆盖参数 |
| 77 | 沙箱预检快速失败（工作目录在去权限能力后不可读/不可写，不自动 `chown`、不放宽沙箱） |
| 78 | 共享规则文件（`HARNESS-RULES.md`）缺失或编码失败（写入路径 fail-closed） |

### 2.6 Background + 完成通知

当调用方传 `background: true` 时：

1. 框架通过 `setsid nohup bash -c ... > <logFile> 2>&1 < /dev/null &` 启动，记录 `bootId + startTicks`；
2. 立刻返回 `jobId`、`pid` 与日志路径，交互端结束本轮而不轮询；
3. 脚本末尾捕获 `rc=$?`，在 `notify: true` 且配置了 `HARNESS_NOTIFY_CMD` / `config.notifyCommand` 时，使用 `REDACT_SED` 脱敏并调用 `<notifyCommand> --b64 "$t" "$b"`；
4. 下一轮查看日志时，最终回答位于 `__DSH_FINAL__` 与 `__DSH_TAIL__` 之间。

### 2.7 共享规则注入与参数防覆盖

建议在包装器中强制执行以下两条防线：

1. **共享工程规则注入**：读取 `HARNESS_RULES_FILE`（默认 `<HARNESS_BASE>/HARNESS-RULES.md`），写入路径缺失时直接 `exit 78`，只读路径缺失时打印告警到 stderr：
   - 对支持系统提示词参数的 CLI：通过 `--append-system-prompt "$(cat "$RULES_FILE")"` 注入。
   - 对支持配置文件覆盖的 CLI：用 Python JSON 编码后通过 `-c "developer_instructions=$RULES_TOML"` 注入。
   - 对支持用户全局指令文件的 CLI：将用户级指令文件软链到 `HARNESS-RULES.md`。
2. **拒绝覆盖参数**：拦截调用方试图传入的模型/沙箱/权限/系统规则覆盖参数（如 `--sandbox`、`--model`、`--dangerously-*`、`--permission-mode`、`--append-system-prompt`、`--yolo`、`-c model=...` 等），直接 `exit 2`。

### 2.8 可选：Workspace Lease / 一次性 Worktree

`dsh-server-link` 插件已经内置了 workspace lease 与 disposable worktree 管理（见 `plugin/dsh-server-link/lib/workspace.js`）。如果你不通过插件而是在 shell 脚本中直接调用包装器，建议也在外部包裹同样的原子目录锁（`mkdir <locks>/<sha256>.lock`）或 `git worktree add --detach`。

## 3. 包装器参考示例（仅文档片段）

以下片段用于说明实现思路，**请根据你自己的 CLI 版本与参数格式调整后再部署到受控目录（如 `/usr/local/bin` 或个人 `~/bin`）**。

### 3.1 公共防线片段（Bash）

```bash
RULES_FILE="${HARNESS_RULES_FILE:-/root/multi-harness/HARNESS-RULES.md}"
RULES_JSON=""

load_rules() {
  local required="${1:-required}"
  if [ -r "$RULES_FILE" ] && [ -s "$RULES_FILE" ]; then
    RULES_JSON="$(python3 -I -c 'import json,sys; print(json.dumps(sys.stdin.read(), ensure_ascii=False))' < "$RULES_FILE")" || exit 78
    return 0
  fi
  if [ "$required" = "required" ]; then
    echo "缺少共享规则: $RULES_FILE" >&2
    exit 78
  fi
  echo "警告: 共享规则不可读，继续但不加载规则: $RULES_FILE" >&2
}

probe_proxy_if_set() {
  local url="${PROXY_URL:-}"
  [ -n "$url" ] || return 0
  export HTTPS_PROXY="$url" HTTP_PROXY="$url" ALL_PROXY="$url"
  for _ in 1 2 3; do
    if curl -s -o /dev/null -m 10 -x "$url" "${PROXY_PROBE_URL:-https://example.com/}"; then
      return 0
    fi
    sleep 1
  done
  echo "代理不可用（重试 3 次），中止" >&2
  exit 1
}

reject_common_overrides() {
  for a in "$@"; do
    case "$a" in
      --) break ;;
      -m|--model|--model=*|-s|--sandbox|--sandbox=*|--yolo|--full-auto|\
      --dangerously-skip-permissions|--dangerously-bypass-approvals-and-sandbox|\
      --permission-mode|--permission-mode=*|--append-system-prompt|--append-system-prompt=*)
        echo "拒绝覆盖参数: $a" >&2
        exit 2
        ;;
    esac
  done
}
```

### 3.2 只读评审包装器示例（如 `codex-review`）

```bash
set -u
# 载入上面定义的 load_rules / probe_proxy_if_set / reject_common_overrides

probe_proxy_if_set
load_rules warn

case "${1:-}" in
  exec|e)
    shift
    reject_common_overrides "$@"
    exec your-agent-cli \
      -c "model=\"${AGENT_CODEX_REVIEW_MODEL:-your-review-model}\"" \
      -c "developer_instructions=$RULES_JSON" \
      exec --sandbox read-only "$@"
    ;;
  *)
    echo "仅允许受治理的 exec/e 子命令" >&2
    exit 2
    ;;
esac
```

### 3.3 写入执行包装器示例（含去能力沙箱预检，如 `codex-exec`）

```bash
set -u
# 载入上面定义的 load_rules / reject_common_overrides

load_rules required

# 可选：在无 DAC_OVERRIDE 等能力下预检工作目录可读/可写（退出码 77）
preflight_workdir() {
  local workdir="$1" need_write="$2"
  command -v setpriv >/dev/null 2>&1 || return 0
  setpriv --bounding-set=-all --inh-caps=-all --ambient-caps=-all -- sh -c '
    d="$1"; nw="$2"
    cd "$d" 2>/dev/null || exit 3
    [ -r . ] && [ -x . ] || exit 4
    [ "$nw" = "1" ] && { [ -w . ] || exit 5; }
    exit 0
  ' _ "$workdir" "$need_write" 2>/dev/null
  local rc=$?
  if [ "$rc" -ge 3 ] && [ "$rc" -le 5 ]; then
    echo "快速失败: 工作目录在受限沙箱下不可用: $workdir (rc=$rc)" >&2
    exit 77
  fi
}

# 解析目标 sandbox/workdir 后调用 preflight_workdir，再 exec 目标 CLI：
# 仅在 CODEX_PRIVILEGED_AUTH=1 时允许 danger-full-access；否则限制在 read-only / workspace-write。
exec your-agent-cli \
  -c "model=\"${AGENT_CODEX_EXEC_MODEL:-your-exec-model}\"" \
  -c "developer_instructions=$RULES_JSON" \
  "$@"
```

### 3.4 规划/写入双模式包装器示例（如 `claude-harness`）

```bash
set -euo pipefail
# 载入上面定义的 load_rules / reject_common_overrides

mode="${1:-}"
[ "$#" -gt 0 ] && shift

MODEL_ID="${AGENT_CLAUDE_MODEL:-your-claude-model}"

case "$mode" in
  plan)
    load_rules warn
    reject_common_overrides "$@"
    exec your-claude-cli --print --model "$MODEL_ID" \
      --permission-mode plan --permission-prompts none \
      --disallowedTools Bash \
      --append-system-prompt "$(cat "$RULES_FILE")" "$@"
    ;;
  write)
    load_rules required
    reject_common_overrides "$@"
    # 若在 root 下运行且 CLI 要求显式标记，按 CLI 文档设置对应环境变量
    exec your-claude-cli --print --model "$MODEL_ID" \
      --permission-mode bypassPermissions --permission-prompts none \
      --append-system-prompt "$(cat "$RULES_FILE")" "$@"
    ;;
  *)
    echo "用法: claude-harness <plan|write> [args...]" >&2
    exit 2
    ;;
esac
```

### 3.5 接入自检清单

在把自备包装器投入日常任务前，建议做一次最小验证：

1. **拒绝覆盖参数**：传 `--model foo` 或 `--sandbox danger-full-access` 应返回退出码 `2`。
2. **规则缺失 fail-closed**：写入模式下将 `HARNESS_RULES_FILE` 指向不存在路径，应返回退出码 `78`。
3. **沙箱预检**：将工作目录设为只读目录并要求写入，应快速返回退出码 `77`。
4. **退出码透传**：确保包装器不会用 `|| true` 吞掉子进程非零退出码。
5. **输出位置**：确保最终回答落在 `-o` 文件（Codex 类）或 stdout（Claude/DSH 类），诊断日志落在 stderr/log。
6. **代理无静默回退**：若设置 `PROXY_URL` 且代理不可达，应明确报错退出 `1`，不自动切换其他代理或中转。
