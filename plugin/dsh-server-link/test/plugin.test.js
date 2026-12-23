import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { VERSION, __test__ } from '../index.js'

const { buildAgentScript, formatAgent, notifyTail, agentLedgerLine } = __test__

test('agent script: rc captured before ledger/notify, ledger failures visible', () => {
  const script = buildAgentScript({
    cwd: '/tmp/work',
    prompt: 'PROMPT',
    command: 'echo hi > __LOG__ 2>&1',
    outFile: '/tmp/out',
    logFile: '/tmp/log',
    notify: { command: 'my-notify-hook', bodyFmt: 'codex review 结束：exit=%s\ncwd=%s\n产物=%s\n日志=%s' },
    ledger: agentLedgerLine('task-1', 'codex', 'review'),
    classify: true,
  })
  assert.match(script, /__DSH_CLASS__\$cls/)
  assert.match(script, /__DSH_LEDGER_FAILED__/)
  assert.match(script, /redact\(\) \{ sed -E/)
  assert.match(script, /\| redact \| base64/)
  assert.match(script, /my-notify-hook --b64/)
  assert.ok(!script.includes('ans=$(head'))
  assert.ok(!script.includes('最终回答（前 400'))
  assert.ok(!script.includes('"$ans"'))
  const rcAt = script.indexOf('rc=$?')
  const classAt = script.indexOf('__DSH_CLASS__$cls')
  const ledgerAt = script.indexOf('__DSH_LEDGER_FAILED__')
  const markerAt = script.indexOf('echo "__DSH_RC__$rc"')
  assert.ok(rcAt >= 0 && rcAt < classAt && classAt < ledgerAt && ledgerAt < markerAt)
})

test('formatAgent: proxy failure is classified and never silently rerouted', () => {
  const result = {
    out: 'noise\n__DSH_CLASS__proxy_unavailable\n__DSH_RC__1\n__DSH_FINAL__\nanswer\n__DSH_TAIL__\nlogtail\n',
    err: '',
    runId: 'run-1',
    truncated: true,
  }
  const text = formatAgent(result, { title: 'server_codex', agent: 'review', cwd: '/tmp/work' })
  assert.match(text, /server_codex exit=1/)
  assert.match(text, /席位状态：proxy_unavailable/)
  assert.match(text, /不会静默回退到其他代理/)
  assert.match(text, /不会改用中转/)
  assert.match(text, /run   : run-1/)
  assert.match(text, /输出被截断/)
})

test('formatAgent: missing authoritative rc is reported as unknown', () => {
  const text = formatAgent({ out: 'partial output only', err: '', code: 0 }, { title: 'server_codex', agent: 'review', cwd: '/x' })
  assert.match(text, /exit=unknown/)
  assert.match(text, /没有拿到权威退出码/)
})

test('formatAgent: ledger failure is surfaced without changing rc', () => {
  const text = formatAgent({
    out: '__DSH_RC__0\n__DSH_FINAL__\nok\n__DSH_TAIL__\n__DSH_LEDGER_FAILED__\n',
    err: '',
  }, { title: 'server_codex', agent: 'review', cwd: '/x' })
  assert.match(text, /exit=0/)
  assert.match(text, /ledger 写入失败/)
})

test('agent script: cleanup runs after rc capture and before the rc marker', () => {
  const script = buildAgentScript({
    cwd: '/tmp/work', prompt: 'P', command: 'true',
    outFile: '/tmp/o', logFile: '/tmp/l',
    cleanup: ['echo __CLEANUP__'],
  })
  const rcAt = script.indexOf('rc=$?')
  const cleanupAt = script.indexOf('echo __CLEANUP__')
  const markerAt = script.indexOf('echo "__DSH_RC__$rc"')
  assert.ok(rcAt >= 0 && cleanupAt > rcAt && cleanupAt < markerAt)
})

test('formatAgent: effective routing and cleanup problems are exposed', () => {
  const text = formatAgent({
    out: '__DSH_LEASE__release-failed abc\n__DSH_RC__0\n__DSH_FINAL__\nok\n__DSH_TAIL__\n',
    err: '',
  }, {
    title: 'server_codex', agent: 'review', cwd: '/tmp/work',
    routeLines: ['profile : review', 'layer   : review', 'seat    : Codex 账号 GPT（review，1 票）'],
  })
  assert.match(text, /profile : review/)
  assert.match(text, /seat    : Codex 账号 GPT/)
  assert.match(text, /清理未完成：lease/)
})

test('notifyTail: notifications are redacted and status-only', () => {
  const lines = notifyTail({
    command: 'my-notify-hook',
    titleFmt: '构建%s',
    titleArgs: ['"$st"'],
    bodyFmt: 'exit=%s\ncwd=%s',
    bodyArgs: ['"$rc"', '"$cwd"'],
  }).join('\n')
  assert.match(lines, /redact\(\) \{ sed -E/)
  assert.match(lines, /\| redact \| base64/)
  assert.match(lines, /NOTIFY FAILED/)
  assert.ok(!lines.includes('ans'))

  const skipped = notifyTail({
    command: '',
    titleFmt: '构建%s',
    titleArgs: ['"$st"'],
    bodyFmt: 'exit=%s',
    bodyArgs: ['"$rc"'],
  }).join('\n')
  assert.match(skipped, /NOTIFY SKIPPED/)
})

test('source guards: explicit routing required, notify redacts input', () => {
  const src = fs.readFileSync(new URL('../index.js', import.meta.url), 'utf8')
  const profiles = fs.readFileSync(new URL('../lib/profiles.js', import.meta.url), 'utf8')
  assert.match(src, /resolveCodexProfile/)
  assert.ok(!/args\.layer\) \|\| 'review'/.test(src))
  assert.match(profiles, /server_codex 需要显式 profile 或 layer/)
  assert.match(profiles, /server_claude 需要显式 profile 或 mode/)
  assert.match(src, /const title = redactSecrets/)
  assert.match(src, /const body = redactSecrets/)
})

test('version is bumped consistently', () => {
  const pkg = JSON.parse(fs.readFileSync(new URL('../package.json', import.meta.url), 'utf8'))
  assert.equal(pkg.version, '0.10.0')
  assert.equal(VERSION, '0.10.0')
})
