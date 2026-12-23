# 常见报错与排查

## 让 agent 从首次失败处查起

1. 让具备代码和终端能力的 agent 记录失败命令、执行端（交互端或远端）、工作目录、运行编号和退出码。只分享脱敏后的错误上下文，保留原始日志供授权人员核对。
2. 先查前台回执的 `exit=` 和日志尾。后台任务用 `server_job` 的 `op:"status"`、`op:"logs"` 配合 `jobId` 查询。遇到 `exit=unknown`，先确认任务是否仍在运行，避免重复写入。
3. 在同一环境用最小、安全的步骤复现，对照[配置参考](configuration.md)和[包装器契约](integration.md)逐项修正。每次只改一个相关配置，重跑失败检查和相关测试，最后用 `git diff` 和 `git status --short` 核对变更，列出未验证项。

## 插件加载与测试

在完整 DSH 宿主环境的仓库根目录运行。需要 Node.js 20+，可分开执行以定位失败阶段。

```bash
(cd plugin/dsh-server-link && node --test test/*.test.js)
(cd plugin/dsh-server-link && node scripts/check-capabilities.js)
```

- **`ERR_MODULE_NOT_FOUND: Cannot find package '@deepseek-ai/dsh-tools'`**。插件测试中的 `test/plugin.test.js` 和能力检查都导入 `index.js`，它依赖宿主模块。若堆栈指向该入口，检查当前插件目录能否解析宿主提供的包。切回完整宿主环境后运行 `(cd plugin/dsh-server-link && npm test)`，测试通过后才会继续校验能力契约。
- **`node --test` 挂起或报 `EPERM`**。先单跑能力检查确认是否缺模块，再看测试停在哪一步、被拒绝的系统调用和路径。若沙箱限制子进程或文件访问，改在允许这些操作的完整宿主环境复测。仅凭挂起或权限错误无法判定缺依赖。

## SSH 通道与代理

先在交互端调用 `server_status`，核对实际加载的配置文件及远端检查结果。`config.json` 中显式字段优先于宿主环境变量。

| 现象 | 原因与确认 | 处理 |
|---|---|---|
| SSH 报 `Connection timed out` 或 `Connection refused` | 目标不可达或服务未监听。核对 `host`、`port`，从同一交互端用相同参数运行 `ssh -v` 查看连接阶段 | 修正目标，检查解析、网络放行和远端 SSH 服务 |
| `key ... (MISSING)` 或 `Permission denied (publickey)` | 文件缺失或远端不接受该身份。插件使用 `BatchMode=yes`，检查 `user`、`key` 和远端授权公钥是否匹配 | 配置可供宿主非交互使用的正确凭据，重新检查连接 |
| `Host key verification failed` | 插件采用 `StrictHostKeyChecking=accept-new`，已记录的主机指纹变化时仍会拒绝连接 | 核对目标，通过可信渠道确认新指纹后再更新对应的 `known_hosts` 条目 |
| `proxy ... unconfigured` | 代理地址为空或无法解析，未发起探测 | 无需代理可忽略。需要时修正 `proxyUrl`，或移除该字段并设置 `PROXY_URL` |
| `unavailable`、`tcp=false` | 远端 3 秒 TCP 检查失败 | 从远端核对代理主机、端口、监听状态和网络，检查 Bash 与 `timeout` 是否可用 |
| `error`、`tcp=true` | TCP 成功，但经代理的 curl 请求未得到 HTTP 200。检查 `http`，`000` 可能表示未收到响应 | 检查远端 curl、代理访问策略和宿主的 `PROXY_PROBE_URL`，确认目标可在 8 秒内返回 200 |
| `unknown`、`tcp=null` | 未解析到 TCP 探测结果 | 先检查 SSH 和远端脚本输出，恢复通道后重查 |

插件不会自动切换代理。`ok` 只表示探测目标可用，仍需单独确认 agent 账号状态。

## Agent CLI 与上游 API

以下是上游可能返回的错误片段。插件通过包装器日志带出 CLI 原始报错，前台取日志末尾 15 行，显示时还可能截断。用完整日志核对首个错误及包装器退出码。HTTP 状态码与进程退出码含义不同，框架不代付调用费用。

| 日志片段 | 原因与确认 | 处理 |
|---|---|---|
| `402 insufficient_balance` | 账户余额或可用额度不足。核对 CLI 实际使用的账户及其计费状态 | 充值、补足额度或切换到获授权且有余额的账号 |
| `429` / `RESOURCE_EXHAUSTED` | 请求过快或配额耗尽。查看响应中的限制类型、重试提示及剩余配额 | 降低并发，按提示等待或等配额恢复，必要时申请额度或换用有授权的可用账号 |
| `401` / `login required` | 登录失效或远端非交互环境未加载凭据。核对包装器的执行身份和登录状态 | 在对应环境恢复授权，再做最小调用验证 |

部分 Codex 调用会根据失败日志给出 `quota`、`auth` 等提示。`429` 可匹配 `quota`，单独的 `402 insufficient_balance` 或 `RESOURCE_EXHAUSTED` 可能显示为 `unknown`。

## 沙箱、工作区租约与 verify

| 现象 | 原因与确认 | 处理 |
|---|---|---|
| `git init`、写 `.git` 或仓库外报告时报 `Read-only file system` / `EPERM` | 对照沙箱可写目录和报错路径。工作树可写时 Git 元数据仍可能只读，不能据此认定仓库损坏 | 仅在授权目录编辑普通文件，由有权限的执行者在沙箱外提交、写外部报告 |
| `工作区租约获取失败（不会启动写入者）：被占用：<owner>` | 同一规范化目录已有写入租约。用持有者的 `runId` 查回执和作业状态 | 等原任务释放租约，或使用独立 worktree 并指定新的 `cwd`。不要直接删锁 |
| `profile=verify 需要 base（git 仓库路径）` | 调用缺少一次性 worktree 的源仓库 | 检查请求，显式传入 `cwd` 和远端仓库绝对路径 `base` |
| `创建一次性 worktree 失败：base-missing` 或 `not-git` | 远端目录不存在，或 Git 无法识别仓库。在远端用 `git -C "<base>" rev-parse --git-dir` 检查 | 确认已安装 Git，改用可访问的现有仓库路径 |
| `创建一次性 worktree 失败：add-failed` | `git worktree add --detach` 失败。检查源仓库的 `HEAD` 能否解析为提交、元数据和目标目录是否可写 | 选用已有有效提交的源仓库，或改在有相应写权限的环境运行 |

## Council 退出码与恢复

以下仅适用于 `council/council.py`。先看标准错误中的 `error`、`reason_code`、`exit_code`，计票则查看结果中的 `passed` 和 `reason_code`。

| 退出码与现象 | 原因与确认 | 处理 |
|---|---|---|
| 0，命令成功 | tally 通过，其他命令按各自输出判断 | 恢复预检还需看 `action` |
| 2，tally 的 `passed=false` | 计票有效但未通过，检查缺票、负票或 blocker | 按当前阶段补票、处理异议或进入下一轮 |
| 3，`INVALID_REQUEST` 或 `INVALID_RECORD_SCHEMA` 等 | 参数、阶段不合法，重复投票、冻结后写入或旧 schema 限制 | 核对版本、阶段和请求。旧数据先做恢复预检 |
| 4，`state.json does not match event history` 等 | 快照与事件不符，或提案、清单、证据等完整性校验失败 | 暂停写入，核对校验结果和恢复预检，保留原始记录 |
| 5，`council mutation lock timeout` | 等待 clerk 写锁超时 | 检查并发写操作，等待持锁进程结束后重试 |
| 6，`EVIDENCE_MISMATCH` 或身份策略拒绝 | 核对证据路径、文件类型与身份声明，当前仅支持 `declared` | 提供符合策略的证据文件和身份声明 |

先确认 `COUNCIL_ROOT` 指向目标数据目录，再从仓库根目录运行。第二条只报告恢复方案，不改写状态。

```bash
python3 council/council.py verify
python3 council/council.py recover --dry-run
```

- `none` 无需改写。`rewrite_state` 表示可从事件重建快照，核对提案、版本和重建结果，获得授权后才执行 `python3 council/council.py recover --apply --authorize "<授权原因>"`。两个模式互斥，授权原因不能为空。
- `migration_required` 按 [Council 迁移说明](../council/README.md)处理。若为 `legacy-schema-1-read-only`，仅保留作历史证据，不支持原地恢复。
- `ambiguous` 或 `unrecoverable` 表示历史有歧义或无法重建。查看 `details`，核对原始记录与备份，停止自动修复。
