# 配置参考（Configuration）

`multi-harness` 支持通过**环境变量**或插件配置文件 **`config.json`**（默认 `${DSH_SERVER_LINK_DIR:-$HOME/.dsh/server-link}/config.json`）进行配置。`config.json` 中的显式值优先于环境变量默认值。

自定义任务根目录时，请把交互端的 `harnessBase` 和远端非交互 shell 的 `HARNESS_BASE` 设为同一路径。远端 `harness-task` 独立读取环境变量。Council 数据目录另用 `COUNCIL_ROOT` 指定。

## 1. 框架与任务环境变量

| 环境变量 | 含义 | 默认值 | 示例 |
|---|---|---|---|
| `HARNESS_BASE` | 任务目录、租约与 worktree 根目录 | `/root/multi-harness` | `/srv/multi-harness` |
| `HARNESS_TASK_CMD` | 任务与账本 CLI 命令或路径 | `harness-task` | `/usr/local/bin/harness-task` |
| `HARNESS_RULES_FILE` | 包装器读取的共享规则文件（契约约定） | `<HARNESS_BASE>/HARNESS-RULES.md` | `/srv/multi-harness/HARNESS-RULES.md` |
| `COUNCIL_ROOT` | `council/council.py` 状态与记录根目录 | `/root/multi-harness/council` | `/tmp/council-test` |
| `HARNESS_NOTIFY_CMD` | 通知钩子命令或路径（契约：`--b64 <t> <b>`） | `""`（未启用） | `/usr/local/bin/harness-notify` |
| `NOTIFY_WEBHOOK_URL` | `examples/notify-hook.example.sh` 使用的 webhook URL | 无 | `https://hooks.example.com/notify` |
| `NOTIFY_WEBHOOK_TOKEN` | 可选 Bearer token（仅放受控环境） | `""` | `<your-webhook-token>` |

## 2. 插件路径与 SSH 环境变量

| 环境变量 | 含义 | 默认值 | 示例 |
|---|---|---|---|
| `DSH_SERVER_LINK_DIR` | 插件配置、密钥、回执、任务记录与指标目录 | `$HOME/.dsh/server-link` | `/home/user/.config/server-link` |
| `SSH_HOST` | 远端服务器主机名或 IP | `example.com` | `build.example.com` |
| `SSH_USER` | 远端 SSH 登录用户 | `deploy` | `ops` |
| `SSH_PORT` | 远端 SSH 端口 | `22` | `2222` |
| `SSH_KEY` | SSH 私钥绝对路径 | `<DSH_SERVER_LINK_DIR>/id_ed25519` | `/home/user/.ssh/id_ed25519` |
| `REMOTE_PROJECT` | 远端默认项目目录（文件工具相对路径基准） | `/path/to/project` | `/srv/app` |

## 3. 构建与可选代理环境变量

| 环境变量 | 含义 | 默认值 | 示例 |
|---|---|---|---|
| `GRADLE_BIN` | Gradle 可执行文件 | `gradle` | `/opt/gradle/bin/gradle` |
| `ANDROID_SDK_ROOT` | Android SDK 路径（可选） | `""` | `/opt/android-sdk` |
| `BUILD_TASK` | 默认构建任务名 | `:app:assembleRelease` | `:app:assembleDebug` |
| `BUILD_CMD` | 自定义构建命令（支持 `__TASK__` 占位） | `""` | `make __TASK__` |
| `BUILD_ARTIFACT_GLOB` | 构建产物通配路径（相对项目根） | `app/build/outputs/apk/release/*.apk` | `dist/*.tar.gz` |
| `PROXY_URL` | 可选 HTTP/HTTPS 代理（不自动回退） | `""`（未启用） | `http://127.0.0.1:10808` |
| `PROXY_PROBE_URL` | 代理健康探测目标 URL | `https://example.com/` | `https://example.com/health` |

## 4. Agent 包装器与路由环境变量

| 环境变量 | 含义 | 默认值 | 示例 |
|---|---|---|---|
| `AGENT_CODEX_EXEC_CMD` | Codex `exec` 层包装器命令 | `codex-exec` | `/usr/local/bin/codex-exec` |
| `AGENT_CODEX_EXEC_MODEL` | `exec` 层展示/记录用模型名 | `configured-exec-model` | `your-exec-model` |
| `AGENT_CODEX_EXEC_PROVIDER` | `exec` 层 provider 标识 | `relay` | `custom-relay` |
| `AGENT_CODEX_EXEC_CONTEXT` | `exec` 层上下文窗口（token） | `128000` | `200000` |
| `AGENT_CODEX_REVIEW_CMD` | Codex `review` 层包装器命令 | `codex-review` | `/usr/local/bin/codex-review` |
| `AGENT_CODEX_REVIEW_MODEL` | `review` 层展示/记录用模型名 | `configured-review-model` | `your-review-model` |
| `AGENT_CODEX_REVIEW_PROVIDER` | `review` 层 provider 标识 | `account` | `openai` |
| `AGENT_CODEX_REVIEW_CONTEXT` | `review` 层上下文窗口（token） | `128000` | `200000` |
| `AGENT_CODEX_TEST_CMD` | Codex `test`/`verify` 层包装器命令 | `codex-test` | `/usr/local/bin/codex-test` |
| `AGENT_CODEX_TEST_MODEL` | `test` 层展示/记录用模型名 | `configured-verify-model` | `your-verify-model` |
| `AGENT_CODEX_TEST_PROVIDER` | `test` 层 provider 标识 | `account` | `openai` |
| `AGENT_CODEX_TEST_CONTEXT` | `test` 层上下文窗口（token） | `128000` | `200000` |
| `AGENT_CLAUDE_CMD` | Claude Code 包装器命令 | `claude-harness` | `/usr/local/bin/claude-harness` |
| `AGENT_CLAUDE_MODEL` | Claude 展示/记录用模型名 | `configured-claude-model` | `your-claude-model` |
| `AGENT_CLAUDE_PROVIDER` | Claude provider 标识 | `claude-provider` | `anthropic` |
| `AGENT_DSH_CMD` | 远端 DSH headless CLI 命令 | `dsh` | `/usr/local/bin/dsh` |

## 5. `config.json` 字段对照

示例文件见 [../examples/server-link.config.example.json](../examples/server-link.config.example.json)。

| 字段 | 类型 | 对应环境变量 | 说明 |
|---|---|---|---|
| `host` | string | `SSH_HOST` | 远端主机 |
| `user` | string | `SSH_USER` | SSH 用户名 |
| `port` | number | `SSH_PORT` | SSH 端口 |
| `key` | string | `SSH_KEY` | 私钥文件路径 |
| `remoteProject` | string | `REMOTE_PROJECT` | 远端默认项目根目录 |
| `gradle` / `sdk` | string | `GRADLE_BIN` / `ANDROID_SDK_ROOT` | Gradle/SDK 路径 |
| `buildTask` / `buildCmd` / `buildArtifactGlob` | string | `BUILD_*` | 构建任务、命令模板与产物 glob |
| `harnessBase` / `harnessTaskCmd` | string | `HARNESS_BASE` / `HARNESS_TASK_CMD` | 任务目录根与 CLI 命令 |
| `dshCmd` | string | `AGENT_DSH_CMD` | 远端 DSH 命令 |
| `proxyUrl` | string | `PROXY_URL` | 可选代理 URL（空字符串表示不启用） |
| `notifyCommand` | string | `HARNESS_NOTIFY_CMD` | 可选通知钩子命令（空字符串表示不启用） |
| `codexWrappers` | object | `AGENT_CODEX_*_CMD` | `{ exec, review, test }` 包装器命令 |
| `codexModels` | object | `AGENT_CODEX_*_MODEL` | `{ exec, review, test }` 模型展示名 |
| `codexProviders` | object | `AGENT_CODEX_*_PROVIDER` | `{ exec, review, test }` provider 标识 |
| `claudeWrapper` / `claudeModel` / `claudeProvider` | string | `AGENT_CLAUDE_*` | Claude 包装器、模型与 provider |

## 6. 远端通道内部变量

| 环境变量 | 含义 | 默认值 |
|---|---|---|
| `DSH_CH_MAX_OUTPUT` | `channel-helper.sh` 单流最大采集字节数（超出标记 `T`） | `4194304` (4 MiB) |
| `CODEX_PRIVILEGED_AUTH` | 仅由 `profile=privileged` + `authorize:"privileged"` 注入为 `1` | 未设置 |
