import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawn, spawnSync, execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { redactSecrets, REDACT_SED } from '../lib/redact.js'
import { classifyCodexText, proxyHealthScript, parseProxyHealth, parseProxyUrl } from '../lib/proxy.js'
import {
  parseProcStat, identityProbeScript, parseIdentityProbe, parseIdentityMarkers,
  killScript, canTerminate,
} from '../lib/jobs.js'
import { createRunStore, newRunId } from '../lib/runs.js'
import { decideChannelOutcome, decideSshOutcome, isSshTransportError } from '../lib/outcome.js'

const execFileAsync = promisify(execFile)

test('redact: synthetic credentials never leak', () => {
  const text = [
    'api_key=sk-live-abcdefgh12345678',
    'token: ghp_abcdefgh12345678',
    'Authorization: Bearer abcdefghijklmnop',
    'password=hunter2',
    'normal text stays',
  ].join('\n')
  const out = redactSecrets(text)
  assert.ok(!out.includes('sk-live-abcdefgh12345678'))
  assert.ok(!out.includes('ghp_abcdefgh12345678'))
  assert.ok(!out.includes('abcdefghijklmnop'))
  assert.ok(!out.includes('hunter2'))
  assert.ok(out.includes('normal text stays'))
  assert.equal(redactSecrets('hello world'), 'hello world')
})

test('redact: remote sed pipeline has the same effect', () => {
  const input = 'token=sk-live-abcdefgh12345678\nok=1\n'
  const r = spawnSync('sed', ['-E', REDACT_SED], { input, encoding: 'utf8' })
  assert.equal(r.status, 0)
  assert.ok(!r.stdout.includes('sk-live-abcdefgh12345678'))
  assert.ok(r.stdout.includes('ok=1'))
})

test('proxy: classify proxy/auth/quota distinctly', () => {
  assert.equal(classifyCodexText('[codex-review] 代理不可用（重试 3 次），中止'), 'proxy_unavailable')
  assert.equal(classifyCodexText('stream error: ECONNREFUSED 127.0.0.1:10808', { proxyUrl: 'http://127.0.0.1:10808' }), 'proxy_unavailable')
  assert.equal(classifyCodexText('You have hit your usage limit'), 'quota')
  assert.equal(classifyCodexText('HTTP 429 Too Many Requests'), 'quota')
  assert.equal(classifyCodexText('Not logged in. Run codex login'), 'auth')
  assert.equal(classifyCodexText('HTTP 401 Unauthorized'), 'auth')
  assert.equal(classifyCodexText('some random failure'), 'unknown')
})

test('proxy: health probe is unconfigured by default and bounded when set', () => {
  const unconf = proxyHealthScript('')
  assert.match(unconf, /__DSH_PROXY_STATUS__unconfigured/)
  assert.equal(parseProxyHealth(unconf).status, 'unconfigured')

  const parsed = parseProxyUrl('http://127.0.0.1:10808')
  assert.equal(parsed.host, '127.0.0.1')
  assert.equal(parsed.port, 10808)

  const script = proxyHealthScript('http://127.0.0.1:10808')
  assert.match(script, /127\.0\.0\.1\/10808/)
  assert.match(script, /-m 8/)
  assert.match(script, /timeout 3/)
})

test('proxy: parse health status', () => {
  assert.equal(parseProxyHealth('__DSH_PROXY_STATUS__unconfigured\n').status, 'unconfigured')
  assert.equal(parseProxyHealth('__DSH_PROXY_TCP__0\n__DSH_PROXY_HTTP__200\n').status, 'ok')
  assert.equal(parseProxyHealth('__DSH_PROXY_TCP__1\n__DSH_PROXY_HTTP__000\n').status, 'unavailable')
  assert.equal(parseProxyHealth('__DSH_PROXY_TCP__0\n__DSH_PROXY_HTTP__000\n').status, 'error')
  assert.equal(parseProxyHealth('').status, 'unknown')
})

test('jobs: parse /proc stat starttime with a comm containing spaces', () => {
  const afterComm = ['S', '1', '2', '3', '4', '5', '6', '7', '8', '9', '10', '11', '12', '13', '14', '15', '16', '17', '18', '123456789']
  const line = '123 (my proc) ' + afterComm.join(' ')
  assert.deepEqual(parseProcStat(line), { startTicks: '123456789' })
  assert.equal(parseProcStat('garbage'), null)
})

test('jobs: identity markers and probe parsing', () => {
  const markers = parseIdentityMarkers('__DSH_PID__42\n__DSH_BOOT__boot-a\n__DSH_START__777\n')
  assert.deepEqual(markers, { pid: 42, bootId: 'boot-a', startTicks: '777' })
  const states = parseIdentityProbe('alive a\ndead b\nmismatch c\nunverified d\n')
  assert.deepEqual(states, { a: 'alive', b: 'dead', c: 'mismatch', d: 'unverified' })
  assert.equal(canTerminate('alive'), true)
  assert.equal(canTerminate('mismatch'), false)
})

test('jobs: identity probe and kill verify ownership on a real process', async () => {
  const child = spawn('sleep', ['30'], { detached: true, stdio: 'ignore' })
  try {
    const stat = fs.readFileSync(`/proc/${child.pid}/stat`, 'utf8')
    const { startTicks } = parseProcStat(stat)
    const bootId = fs.readFileSync('/proc/sys/kernel/random/boot_id', 'utf8').trim()
    const job = { id: 'job1', pid: child.pid, startTicks, bootId }

    const probe = spawnSync('bash', ['-c', identityProbeScript([job])], { encoding: 'utf8' })
    assert.match(probe.stdout, /alive job1/)

    const wrong = { ...job, startTicks: String(Number(startTicks) + 1) }
    const probeWrong = spawnSync('bash', ['-c', identityProbeScript([wrong])], { encoding: 'utf8' })
    assert.match(probeWrong.stdout, /mismatch job1/)

    const refused = spawnSync('bash', ['-c', killScript(wrong, 'TERM')], { encoding: 'utf8' })
    assert.match(refused.stdout, /__DSH_UNVERIFIED__/)
    assert.equal(spawnSync('kill', ['-0', String(child.pid)]).status, 0)

    const exited = new Promise((resolve) => child.once('exit', resolve))
    const killed = await execFileAsync('bash', ['-c', killScript(job, 'TERM')])
    await exited
    assert.match(killed.stdout, /__DSH_STOPPED__|__DSH_DEAD__/)
  } finally {
    try { process.kill(-child.pid, 'SIGKILL') } catch (e) { /* 已退出 */ }
    try { child.kill('SIGKILL') } catch (e) { /* 已退出 */ }
  }
})

test('runs: durable receipts add/update/list and survive reload', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-runs-'))
  try {
    const file = path.join(dir, 'runs.json')
    const store = createRunStore({ file })
    const id = newRunId('run')
    assert.match(id, /^run-[a-z0-9]+-[0-9a-f]{6}$/)
    store.add({ runId: id, state: 'accepted', startedAt: new Date().toISOString(), pid: 10 })
    store.update(id, { state: 'unknown', pid: 10 })
    assert.equal(store.get(id).state, 'unknown')
    const reloaded = createRunStore({ file })
    assert.equal(reloaded.get(id).state, 'unknown')
    assert.equal(reloaded.list().length, 1)
    assert.equal(reloaded.size(), 1)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('outcome: accepted channel loss is unknown, not not-accepted', () => {
  assert.equal(decideChannelOutcome({ id: 'r1', channelLost: true, accepted: true }).kind, 'unknown')
  assert.equal(decideChannelOutcome({ id: 'r1', protocolError: 'x', accepted: true }).kind, 'unknown')
  assert.equal(decideChannelOutcome({ id: 'r1', notAccepted: true, accepted: false }).kind, 'not-accepted')
  assert.equal(decideChannelOutcome({ id: 'r1', timedOut: true, pid: null, accepted: true }).kind, 'unknown')
  const detached = decideChannelOutcome({ id: 'r1', timedOut: true, pid: 9, startTicks: '1', bootId: 'b', accepted: true })
  assert.equal(detached.kind, 'detached')
  assert.equal(detached.pid, 9)
  assert.equal(decideChannelOutcome({ id: 'r1', code: 0, out: 'ok', err: '', accepted: true }).kind, 'done')
})

test('outcome: ssh timeout with pid detaches, without pid is unknown', () => {
  const pidMatch = /(\d+)/.exec('42')
  assert.equal(decideSshOutcome({ killed: true, runId: 'r' }, { pidMatch, logFile: '/tmp/x' }).kind, 'detached')
  assert.equal(decideSshOutcome({ killed: true, runId: 'r' }, {}).kind, 'unknown')
  assert.equal(decideSshOutcome({ killed: false, runId: 'r', code: 3 }, { rcMatch: /__DSH_RC__(\d+)/.exec('__DSH_RC__3') }).result.code, 3)
})

test('outcome: ssh transport exit=255 is uncertainty, not a command exit code', () => {
  assert.equal(isSshTransportError({ code: 255, err: 'client_loop: send disconnect: Broken pipe' }), true)
  assert.equal(isSshTransportError({ code: 255, err: 'kex_exchange_identification: Connection closed' }), true)
  assert.equal(isSshTransportError({ code: 255, err: 'command wrote something and exited 255' }), false)
  assert.equal(isSshTransportError({ code: 1, err: 'Broken pipe' }), false)
})
