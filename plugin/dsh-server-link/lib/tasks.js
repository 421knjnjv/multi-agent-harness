// 多 harness 任务目录与 ledger 片段。
// 可通过 HARNESS_BASE / HARNESS_TASK_CMD 环境变量或函数参数覆盖默认路径/命令。
import { q } from './shell.js'

export const TASK_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/
export const DEFAULT_HARNESS_BASE = process.env.HARNESS_BASE || '/root/multi-harness'
export const DEFAULT_HARNESS_TASK_CMD = process.env.HARNESS_TASK_CMD || 'harness-task'

// 传了 task id 时日志放任务目录（持久化，不落 /tmp），结束时追加 ledger。
export function agentLogBase(task, { harnessBase = DEFAULT_HARNESS_BASE } = {}) {
  const id = String(task || '').trim()
  if (!id) return '/tmp'
  if (!TASK_ID_RE.test(id)) throw new Error('非法 task id：' + id + '（只允许字母数字 . _ -，不超 64）')
  const base = String(harnessBase || DEFAULT_HARNESS_BASE).replace(/\/+$/, '')
  return base + '/' + id + '/logs'
}

export function agentLedgerLine(task, harness, role, extra, { harnessTaskCmd = DEFAULT_HARNESS_TASK_CMD } = {}) {
  const id = String(task || '').trim()
  if (!id) return ''
  const cmd = String(harnessTaskCmd || DEFAULT_HARNESS_TASK_CMD).trim()
  const note = 'cwd=$cwd out=$o' + (extra ? ' ' + String(extra).replace(/["$`\\\n]/g, '') : '')
  return cmd + ' ledger ' + q(id) + ' ' + q(harness) + ' ' + q(role) +
    ' "$rc" "$l" "' + note + '" >/dev/null 2>&1 || echo "__DSH_LEDGER_FAILED__" >&2'
}
