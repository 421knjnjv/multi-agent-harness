# 三方评议（council）· Batch A–D

`council` 是 multi-harness 的记录与表决 clerk：负责维护提案版本、不可变审查输入清单（manifest）、投票轮次、选票、blocker、tally 结果以及可重放事件链。
当前为**只记录模式**：clerk 记录并校验提案、基线、票、blocker 和 tally，不派工、不自动执行。

## 席位

| 席位 | 调用入口 | 票 |
|---|---|---:|
| `gpt` | `server_codex profile=review`（只读评审席；模型与包装器由使用者配置） | 1 |
| `dsh` | 本机 DSH / `server_dsh`（`cwd` 必填） | 1 |
| `claude` | `server_claude`（`profile=plan/review/implement`，`cwd` 必填） | 1 |
| `relay` | Codex 中转（`server_codex profile=implement` / 旧 `layer=exec`） | 0 |

- 账号评审席不可用时保留草案，不允许中转版代签。
- 同一工作区同一时刻只允许一个写入者；实现前必须保留审查输入。
- 当前 `identity_assurance` 为 `declared`（声明式身份），必须由主持席（DSH）人工核对席位归属。

## Batch A 规则

- 注册必须带不可变审查输入清单：`--manifest`、`--manifest-root`，可选 `--allow-root`。
- 清单每个文件在注册、投票、tally 时重新校验；清单字节与 SHA-256 固定保存在提案目录。
- 清单不得包含 `council/state.json`、clerk 锁或清单外路径；路径不得含 `..`，必须位于允许根目录内。
- `register` 后必须 `open-vote` 才能投票；`ballot` 要求显式 round、proposal digest、baseline digest、evidence。
- 截止时间（UTC）严格之前才接受 ballot；等于或晚于 deadline 的 ballot 视为迟到并拒绝。
- `block` 票会自动创建关联 blocker；也可以显式 `blocker add`；未关闭 blocker 不能通过。
- `tally --preview` 不改变投票阶段/结论，但会追加 preview 事件并刷新 state 事件游标；`tally --finalize` 才冻结或进入 `question`/`escalated`。
- 每次 tally 都有编号（`tally-0001.json` 起），不覆盖历史；tally 记录包含被评估 ballot 的 SHA-256。
- `open-vote` 写入不可变 `records/<id>/<ver>/rounds/round-NNNN.json`；finalize 校验时会用 round 记录和当前 ballot/blocker 文件重新对账。
- frozen 后拒绝 ballot、open-vote、blocker 变更。
- 失败 finalize：跨修订累计 `failed_rounds < 3` → `question`；`>= 3` → `escalated`。
- 任一 `request_changes` 票会使 `state.changes_requested=true`；在注册修订版本前 `open-vote` 被拒。
- 旧版本未关闭 blocker 继续阻止新版本通过；旧版本票失效，当前版本 round 从 0 开始。
- 计票会按事件链校验 ballot/blocker 记录的 SHA-256；损坏的 state、提案元数据、manifest、blocker resolution 或 tally 记录均 fail-closed。
- 拒绝错误 stderr 带 `error`/`exit_code`/`reason_code`；tally 结果顶层带 `passed` 与 `reason_code`。
- 所有 mutation 走 clerk 锁；历史提案、ballot、tally 采用不可变记录。

## Batch D：事件历史、恢复与迁移

- 每个 proposal/version 的 mutation 追加不可变事件链 `records/<id>/<ver>/events/event-NNNNNN.json`（schema 1；`seq`/`prev_sha256`/`digest`；含 snapshot/register/open-vote/ballot/blocker-add/blocker-resolve/tally/recover）。
- `state.json` 是事件重放的派生快照；`load_state` 会校验事件链并比较重放结果，不一致时 fail-closed，并提示先运行 `recover --dry-run`。
- 事件引用记录（round/ballot/blocker/tally）带路径与 SHA-256；`verify`/`recover` 会校验引用记录的摘要、缺漏与多余记录。
- 数据根目录默认 `/root/multi-harness/council`，可通过环境变量 `COUNCIL_ROOT` 覆盖。

常用命令：

```bash
python3 council/council.py status --json
python3 council/council.py verify <id> v1
python3 council/council.py recover --dry-run
python3 council/council.py recover --apply --authorize "<reason>"
python3 council/council.py migrate --dry-run
python3 council/council.py migrate --apply --authorize "<reason>"
```

- `recover --dry-run` 返回 `action`：`none` / `rewrite_state` / `migration_required` / `legacy-schema-1-read-only` / `unrecoverable`（另有 `ambiguous`）。
- `recover --apply` 必须带非空 `--authorize`：改写 state 前把原 state 备份到 `records/<id>/<ver>/recovery/state-before-<seq>.json`，并追加 `recover` 事件。
- `migrate` 只处理 schema 2 无事件链旧数据；schema 1 历史只读（`--apply` 拒绝，exit 3）。

## 工作流

```bash
# 1. 准备审查输入清单（排除 state/lock；包含脚本和文档）
cd "${HARNESS_BASE:-/root/multi-harness}/<task>"
sha256sum <files...> > review-inputs.sha256

# 2. 注册提案：保存正文和清单字节
python3 council/council.py register <id> v1 <proposal.md> \
  --title "<title>" \
  --manifest review-inputs.sha256 \
  --manifest-root "${HARNESS_BASE:-/root/multi-harness}/<task>" \
  --allow-root "${HARNESS_BASE:-/root/multi-harness}"

# 3. 打开投票（时区必须写明）
python3 council/council.py open-vote <id> v1 \
  --deadline 2026-12-31T12:00:00+08:00

# 4. 每席提交 ballot（三个席位各一次；必须带摘要和证据）
python3 council/council.py ballot <id> v1 gpt agree \
  --round 1 \
  --proposal-sha256 <proposal-sha256> \
  --baseline-sha256 <manifest-sha256> \
  --evidence "${HARNESS_BASE:-/root/multi-harness}/<task>/results/gpt-review.md" \
  --reason "..."

# 5. blocker（可选；block 票会自动建一个）
python3 council/council.py blocker add <id> v1 \
  --owner dsh --condition "..."

python3 council/council.py blocker resolve <id> v1 B-0001 \
  --resolved-by dsh --evidence <resolution-file>

# 6. 先预览，再 finalize
python3 council/council.py tally <id> v1 --preview
python3 council/council.py tally <id> v1 --finalize

# 7. 查询/校验
python3 council/council.py status
python3 council/council.py verify <id> v1
```

## 退出码

| 退出码 | 含义 |
|---:|---|
| 0 | 命令成功；tally 通过 |
| 2 | 有效的 tally 但未通过（缺票、负票、blocker 等） |
| 3 | 非法输入/非法阶段/重复 ballot/冻结后写入 |
| 4 | 完整性错误（manifest、proposal、证据、状态损坏） |
| 5 | clerk 锁超时 |
| 6 | 身份或证据策略不满足（当前仅支持 declared） |

## 测试

三套测试均在临时 `COUNCIL_ROOT` 中运行，不会修改生产状态：

```bash
python3 council/test_council.py
python3 council/test_batch_a_review.py
python3 council/test_batch_d.py
```

## 限制

- 当前没有独立签名或独立 OS 身份，seat 归属仍需主持席人工核对。
- 损坏/incomplete 状态 fail-closed；恢复必须显式 `recover --apply --authorize`，不做自动静默修复。
- `council.py` 只记录与校验，不派工、不写生产目录、不修改插件或代理。
