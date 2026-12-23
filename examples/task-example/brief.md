# Task: demo-task-001

- created: 2026-01-01T10:00:00+00:00
- owner: DSH (orchestrator)
- project: /path/to/example-repo
- status: done

## 目标（Goal）

为示例仓库添加输入校验并补充单元测试。

## 范围与约束（Scope / Constraints）

- 允许改动的目录/文件：`src/validator.py`、`tests/test_validator.py`
- 不允许改动：既有公共 API 签名
- 运行环境 / 分支：`main`（隔离 worktree）

## 验收标准（Acceptance）

- [x] `pytest tests/test_validator.py` 退出码为 0
- [x] 未引入额外依赖
- [x] `git diff` 仅包含预期变更

## 派活记录

| 时间 | harness | role | 结果文件 |
|---|---|---|---|
| 2026-01-01T10:05:00+00:00 | codex | review | `results/codex-review.md` |
| 2026-01-01T10:15:00+00:00 | claude | implement | `results/claude-implement.md` |
