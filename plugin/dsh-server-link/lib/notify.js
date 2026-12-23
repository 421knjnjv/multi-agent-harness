// 通用可插拔通知钩子生成：默认 status-only + sed 脱敏。
// 通过 HARNESS_NOTIFY_CMD 或 config.json 的 notifyCommand 指定通知命令；
// 契约：<notifyCommand> --b64 <title_b64> <body_b64>
// 未配置时跳过通知并在 stderr 给出提示，不内置任何个人通道或 webhook 地址。
import { REDACT_SED } from './redact.js'
import { q } from './shell.js'

export const DEFAULT_NOTIFY_CMD = process.env.HARNESS_NOTIFY_CMD || ''

export function notifyTail({ command = DEFAULT_NOTIFY_CMD, titleFmt, titleArgs = [], bodyFmt, bodyArgs = [] }) {
  const cmd = String(command || '').trim()
  const titleLine = 't=$(printf ' + q(titleFmt) + (titleArgs.length ? ' ' + titleArgs.join(' ') : '') + ' | redact | base64 -w0 2>/dev/null)'
  const bodyLine = 'b=$(printf ' + q(bodyFmt) + (bodyArgs.length ? ' ' + bodyArgs.join(' ') : '') + ' | redact | base64 -w0 2>/dev/null)'
  const sendLine = cmd
    ? cmd + ' --b64 "$t" "$b" >/dev/null 2>&1 || echo "NOTIFY FAILED" >&2'
    : 'echo "NOTIFY SKIPPED: notifyCommand not configured (set HARNESS_NOTIFY_CMD or config.notifyCommand)" >&2'
  return [
    'redact() { sed -E ' + q(REDACT_SED) + ' 2>/dev/null; }',
    'if [ "${rc:-1}" = 0 ]; then st=完成; else st=失败; fi',
    titleLine,
    bodyLine,
    sendLine,
  ]
}
