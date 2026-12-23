// agent 脚本生成与结果格式化。
import path from 'node:path'
import { codexClassifyShell } from './proxy.js'
import { notifyTail } from './notify.js'
import { clip } from './text.js'
import { cleanupUnlockResult } from './workspace.js'
import { q } from './shell.js'

export function b64Block(text) {
  return Buffer.from(String(text), 'utf8').toString('base64').replace(/(.{1,76})/g, '$1\n')
}

export function agentPaths(tag, base = '/tmp') {
  const stamp = Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 6)
  return {
    outFile: base + '/dsh-' + tag + '-' + stamp + '.out',
    logFile: base + '/dsh-' + tag + '-' + stamp + '.log',
  }
}

export function routeLines(meta) {
  return [
    'profile : ' + meta.profile + (meta.privileged ? '（privileged，已单独授权）' : ''),
    'layer   : ' + (meta.layer || '-'),
    'model   : ' + (meta.model || '-') + (meta.provider ? ' · ' + meta.provider : ''),
    'seat    : ' + (meta.seatLabel || meta.seat || '无席位'),
    'sandbox : ' + (meta.sandbox || '-'),
    'verify  : ' + (meta.verificationKind || '-') + (meta.isolated ? '（一次性 worktree）' : ''),
    'workspace: ' + meta.workspace + (meta.leaseHash ? '（lease ' + String(meta.leaseHash).slice(0, 12) + '）' : ''),
  ]
}

// 统一的 agent 脚本：prompt 落远端临时文件；命令里 __PROMPT__ / __OUT__ / __LOG__ 占位。
// notify 为真且配置了通知命令时，在末尾调用通用通知钩子（rc、产物、日志都已准备好）。
export function buildAgentScript({ cwd, prompt, command, outFile, logFile, notify, ledger, classify, proxyUrl = '', cleanup = [] }) {
  const tail = notify
    ? [
        ...notifyTail({
          command: notify.command,
          titleFmt: '服务器任务%s',
          titleArgs: ['"$st"'],
          bodyFmt: notify.bodyFmt,
          bodyArgs: ['"$rc"', '"$cwd"', '"$o"', '"$l"'],
        }),
      ]
    : []
  return [
    'set -u',
    cwd ? 'cd ' + q(cwd) + ' || { echo "agent: cd 失败: ' + cwd.replace(/'/g, '') + '" >&2; exit 2; }' : '',
    'cwd=$(pwd)',
    'o=' + q(outFile),
    'l=' + q(logFile),
    'mkdir -p ' + q(path.posix.dirname(outFile)),
    'mkdir -p ' + q(path.posix.dirname(logFile)),
    'p=$(mktemp /tmp/dsh-agent-prompt-XXXXXX) || { echo "agent: mktemp 失败" >&2; exit 3; }',
    'trap \'rm -f "$p"\' EXIT',
    'base64 -d > "$p" <<\'DSH_PROMPT_EOF\'',
    b64Block(prompt),
    'DSH_PROMPT_EOF',
    command
      .replace(/__PROMPT__/g, '"$(cat "$p")"')
      .replace(/__OUT__/g, '"$o"')
      .replace(/__LOG__/g, '"$l"'),
    'rc=$?',
    ...(classify ? codexClassifyShell('"$l"', { proxyUrl }) : []),
    ...(ledger ? [ledger] : []),
    ...cleanup,
    'echo "__DSH_RC__$rc"',
    'echo __DSH_FINAL__',
    'cat "$o" 2>/dev/null',
    'echo __DSH_TAIL__',
    'tail -n 15 "$l" 2>/dev/null',
    ...tail,
  ].filter((line) => line !== '').join('\n') + '\n'
}

export function formatAgent(result, meta) {
  const out = String((result && result.out) || '')
  const rcMatch = /__DSH_RC__(\d+)/.exec(out)
  const rcKnown = Boolean(rcMatch)
  const rc = rcMatch ? Number(rcMatch[1]) : null
  const final = (out.split('__DSH_FINAL__')[1] || '').split('__DSH_TAIL__')[0].trim()
  const tail = (out.split('__DSH_TAIL__')[1] || '').trim()
  const classMatch = /__DSH_CLASS__([a-z_]+)/.exec(out)
  const lines = [
    meta.title + ' exit=' + (rcKnown ? rc : 'unknown'),
    'agent : ' + meta.agent,
    'cwd   : ' + meta.cwd,
    ...(meta.routeLines || []),
    '--- 最终回答 ---',
    clip(final, 6000) || '（没有拿到最终消息，看下面的日志尾）',
    '--- 日志尾 ---',
    clip(tail, 3000),
  ]
  if (result && result.runId) lines.push('run   : ' + result.runId)
  if (!rcKnown) lines.push('（没有拿到权威退出码；不要当成功，也不要自动重跑）')
  if (classMatch) {
    const cls = classMatch[1]
    let text = '席位状态：' + cls
    if (cls === 'proxy_unavailable') text += '（代理不可用；不会静默回退到其他代理，也不会改用中转）'
    else if (cls === 'quota') text += '（账号额度/限流；不会改用中转）'
    else if (cls === 'auth') text += '（账号鉴权失败；不会改用中转）'
    lines.push(text)
  }
  if (/__DSH_LEDGER_FAILED__/.test(out + String((result && result.err) || ''))) {
    lines.push('（ledger 写入失败，账本记录可能缺失）')
  }
  const cleanupProblems = cleanupUnlockResult(out + String((result && result.err) || ''))
  if (cleanupProblems.length) lines.push('（清理未完成：' + cleanupProblems.join(' / ') + '；请手动检查 lease/worktree）')
  if (result && result.killed) lines.push('（超时被终止；长任务改用 background:true，再用 server_job 收）')
  if (result && (result.truncated || result.dropped)) lines.push('（输出被截断，只保留前部；完整内容看日志）')
  return lines.join('\n')
}
