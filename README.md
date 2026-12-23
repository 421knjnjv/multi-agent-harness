# multi-harness

由交互端 DSH 主持、通过 SSH 通道协调服务器上多个 agent harness（如 Codex CLI、Claude Code、DSH headless 等）的轻量级多 agent 协同框架。

> **推荐用 agent 安装和调试。** 请自备能读写代码、操作终端的 agent harness（如 DSH、Codex CLI、Claude Code），让它协助安装、配置、调试和维护。**不推荐手动部署**，容易漏配，环境与文档不一致时也更难排查。遇到问题请看[常见报错与排查](docs/troubleshooting.md)。

> **重要说明**：本仓库仅包含协同框架代码、操作纪律文档与接入规范，**不包含任何 agent 程序本体或它们的调用包装脚本**，也不包含任何个人生产数据、密钥、日志或通知终端地址。接入方式与包装器契约见 [docs/integration.md](docs/integration.md)。

## 核心能力

- **任务目录与追加式账本（`scripts/harness-task`）**：为每个任务创建持久化目录（`brief.md`、`results/`、`logs/`、`ledger.jsonl`），统一记录调度、退出码与日志路径。
- **远端通道与治理插件（`plugin/dsh-server-link/`）**：17 个 `server_*` 工具，提供常驻分帧 SSH 通道、后台作业与启动指纹对账（`bootId + startTicks`）、运行回执（`runs.json`）、本地轻量指标（`metrics.jsonl`）及可配置 agent 入口。
- **显式执行 profile 与工作区租约（lease / worktree）**：受治理调用必须显式声明 `profile`（`review` / `plan` / `verify` / `implement` / `privileged`）与 `cwd`；写入 profile 强制获取目录锁租约，`verify` 自动创建与销毁一次性 `git worktree`。
- **三方评议 clerk（`council/`）**：支持不可变审查输入清单（SHA-256 manifest）、提案版本、阶段/deadline/round、blocker 追踪、编号 tally、不可变事件链与确定性状态重放恢复（`verify` / `recover` / `migrate`）。
- **长任务下发与可插拔通知**：长任务以 `background: true` 下发，结束时自动脱敏并以 `status-only` 调用用户配置的通知钩子（`HARNESS_NOTIFY_CMD` / `config.notifyCommand`）。
- **共享工程纪律与操作规范（`HARNESS-RULES.md`、`skills/`）**：统一约束最小改动、测试纪律、真实验证、权限边界、只读隔离与密钥卫生。

## 架构概览

```text
+-------------------------------------------------------------------+
|  交互端（主持席 / DSH）                                            |
|  - plugin/dsh-server-link (17 个 server_* 工具)                    |
|  - 常驻分帧 SSH 通道 (channel.js) + 运行回执 (runs.json)           |
|  - 本地指标 (metrics.jsonl) + 输出脱敏 (redact.js)                 |
+-------------------------------+-----------------------------------+
                                | SSH (stdin 脚本 / base64 prompt)
                                v
+-------------------------------------------------------------------+
|  远端执行服务器                                                    |
|                                                                   |
|  [框架组件]                                                        |
|  - scripts/harness-task   -> <HARNESS_BASE>/<task>/{brief,logs,   |
|                              results,ledger.jsonl}                |
|  - council/council.py     -> <COUNCIL_ROOT>/{state.json,records/} |
|  - workspace lease / wt   -> <HARNESS_BASE>/{.locks,.worktrees}/  |
|  - 通知钩子 (可选)         -> HARNESS_NOTIFY_CMD --b64 <t> <b>     |
|                                                                   |
|  [使用者自备 Agent CLI 与包装器，见 docs/integration.md]           |
|  - codex-review / codex-test / codex-exec  -> Codex CLI           |
|  - claude-harness                          -> Claude Code CLI     |
|  - dsh --profile headless                  -> DSH CLI             |
+-------------------------------------------------------------------+
```

## 目录结构

```text
.
├── LICENSE                         # MIT 许可证
├── README.md                       # 项目说明与快速开始
├── HARNESS-RULES.md                # 共享工程纪律规则
├── plugin/dsh-server-link/         # DSH 远端通道与治理插件（依赖宿主提供的工具包）
│   ├── index.js                    # 17 个 server_* 工具注册与编排
│   ├── channel.js                  # 常驻分帧 SSH 通道
│   ├── channel-helper.sh           # 远端分帧助手脚本
│   ├── capabilities.json           # 机器可读能力契约
│   ├── lib/                        # profile/lease/proxy/notify/redact/metrics 等
│   ├── scripts/                    # capabilities 渲染与校验脚本
│   └── test/                       # node --test 单元测试
├── council/                        # 三方评议 clerk（council.py + README + 3 套测试）
├── scripts/harness-task            # 任务目录与 ledger CLI
├── skills/                         # 脱敏后的操作纪律文档
│   ├── server-ops/SKILL.md
│   ├── interactive-dispatch/SKILL.md
│   └── secret-hygiene/SKILL.md
├── examples/                       # 配置示例、通知钩子示例与合成任务目录示例
└── docs/
    ├── architecture.md             # 组件职责、数据流、ledger/council/lease 设计
    ├── integration.md              # Agent harness 接入指南与包装器契约
    ├── install.md                  # 安装、SSH 配置、代理与初始化
    ├── troubleshooting.md          # 常见报错、原因与排查步骤
    ├── usage.md                    # 任务目录、council 流程与 profile 用法
    └── configuration.md            # 环境变量与配置项参考表
```

## 快速开始

### 1. 运行自测（无需 SSH 或任何 agent CLI）

```bash
# 运行插件测试与能力合同校验（需要 Node.js 20+ 和宿主提供的 @deepseek-ai/dsh-tools）
cd plugin/dsh-server-link && npm test && cd ../..

# 运行 council 三套测试（在临时 COUNCIL_ROOT 中执行，不污染仓库）
python3 council/test_council.py
python3 council/test_batch_a_review.py
python3 council/test_batch_d.py
```

### 2. 创建第一个任务目录

```bash
export HARNESS_BASE="/tmp/demo-multi-harness"
./scripts/harness-task new demo-task-001 /path/to/your-project
./scripts/harness-task status demo-task-001
./scripts/harness-task ledger demo-task-001 codex review 0 logs/demo.log "initial review"
```

### 3. 配置插件与接入 Agent

1. 参考 [docs/install.md](docs/install.md) 安装 `plugin/dsh-server-link` 并配置 SSH。
2. 参考 [examples/server-link.config.example.json](examples/server-link.config.example.json) 与 [docs/configuration.md](docs/configuration.md) 填写你的服务器、包装器命令与可选代理/通知钩子。
3. 参考 [docs/integration.md](docs/integration.md) 为你的 agent CLI 编写符合契约的包装器脚本。
4. 参考 [docs/usage.md](docs/usage.md) 使用 `harness-task`、`council` 与各 `profile`。

## 安全与脱敏说明

- 本仓库不包含任何 API key、token、私钥、真实 IP/域名、个人账号、聊天群号或生产日志。
- 所有示例值（如 `example.com`、`/path/to/project`、`configured-*-model`）均为占位符，部署前请按实际环境填写。
- 通知钩子默认**未配置**且遵循 `status-only` + 正则脱敏；`server_exec` / `server_job` 在记录命令前会先经过 `lib/redact.js` 脱敏。
- 本仓库从零建立独立干净提交，不包含历史 git 记录或生产状态文件。

## 文档索引

- [架构设计](docs/architecture.md)
- [Agent 接入指南](docs/integration.md)
- [安装与初始化](docs/install.md)
- [常见报错与排查](docs/troubleshooting.md)
- [使用手册](docs/usage.md)
- [配置参考](docs/configuration.md)
- [共享工程规则](HARNESS-RULES.md)
- [Council 详情](council/README.md)

## 许可证

本项目基于 [MIT License](LICENSE) 开源（Copyright (c) 2026 multi-harness contributors）。
