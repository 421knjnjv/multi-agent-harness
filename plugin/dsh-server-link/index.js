// dsh-server-link —— 把构建服务器变成固定通道。
// v0.2.0：命令以 stdin 送达（绕开 8000 字符上限与多层引号转义）、后台任务、
// 远端 read/write/edit、上传自动建目录并校验落地、构建退出码取构建本身的退出码。
//
// 配置与密钥默认放在 $HOME/.dsh/server-link/（可用 DSH_SERVER_LINK_DIR 覆盖），
// 每个会话直接调 server_* 工具，不需要再交接 host / 私钥路径 / 构建路径。
//
// v0.6.0：多 harness 协同 —— server_claude（Claude Code）、server_harness
// （任务目录/账本）、三个 agent 工具的 task 参数（持久化日志 + 自动 ledger）。
// v0.6.1：口径统一到 council 三方框架 —— server_codex 默认 review（GPT 席位），
// exec 降为无席位备选；工具描述与 server-ops skill 统一。

import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawn, execFile } from 'node:child_process'
import { randomUUID, createHash } from 'node:crypto'
import { promisify } from 'node:util'
import { defineTool } from '@deepseek-ai/dsh-tools'
import { createChannel } from './channel.js'
import { redactSecrets } from './lib/redact.js'
import { proxyHealthScript, parseProxyHealth } from './lib/proxy.js'
import {
  identityProbeScript, parseIdentityProbe, parseIdentityMarkers,
  killScript, canTerminate,
} from './lib/jobs.js'
import { createRunStore, newRunId } from './lib/runs.js'
import { decideChannelOutcome, decideSshOutcome, isSshTransportError } from './lib/outcome.js'
import { PROFILES, resolveCodexProfile, resolveClaudeProfile } from './lib/profiles.js'
import {
  worktreePath, leaseAcquireScript, parseLeaseResult, worktreeCreateScript,
  parseWorktreeResult, worktreeRemoveScript, worktreeRemoveCommand, leaseReleaseCommand,
} from './lib/workspace.js'
import { q } from './lib/shell.js'
import { clip } from './lib/text.js'
import { createJobStore } from './lib/jobs-store.js'
import { notifyTail, DEFAULT_NOTIFY_CMD } from './lib/notify.js'
import { TASK_ID_RE, DEFAULT_HARNESS_BASE, DEFAULT_HARNESS_TASK_CMD, agentLogBase, agentLedgerLine } from './lib/tasks.js'
import { b64Block, agentPaths, buildAgentScript, formatAgent, routeLines } from './lib/agents.js'
import { createMetricsStore, classifyToolOutcome, estimateTokens } from './lib/metrics.js'

const exec = promisify(execFile)

export const name = 'server-link'
export const inject = ['tools']
export const VERSION = '0.10.0'

const DIR = process.env.DSH_SERVER_LINK_DIR || path.join(os.homedir(), '.dsh', 'server-link')
const CONFIG = path.join(DIR, 'config.json')
const JOBS_FILE = path.join(DIR, 'jobs.json')
const RUNS_FILE = path.join(DIR, 'runs.json')
const METRICS_FILE = path.join(DIR, 'metrics.jsonl')
const OUT_DIR = path.join(DIR, 'out')
const DEFAULT_KEY = path.join(DIR, 'id_ed25519')
const DEFAULT_SSH_KEY = path.join(os.homedir(), '.ssh', 'id_ed25519')
const LOG = path.join(DIR, 'server-link.log')

const MAX_SCRIPT = 1024 * 1024          // 单次 stdin 脚本上限（远端无 argv 长度限制）
const MAX_CAPTURE = 4 * 1024 * 1024     // 单条命令最多收 4MB，超出只留前面部分
const PREVIEW_OUT = 20000
const PREVIEW_ERR = 8000
const MAX_JOBS = 50

const runs = createRunStore({ file: RUNS_FILE, log: (line) => log(line) })
const jobStore = createJobStore({ file: JOBS_FILE, max: MAX_JOBS, ensureDir })
const loadJobs = () => jobStore.load()
const saveJobs = (jobs) => jobStore.save(jobs)
const addJob = (job) => jobStore.add(job)
const metrics = createMetricsStore({ file: METRICS_FILE, log: (line) => log(line) })

const DEFAULTS = {
  host: process.env.SSH_HOST || 'example.com',
  user: process.env.SSH_USER || 'deploy',
  port: Number(process.env.SSH_PORT || 22),
  key: process.env.SSH_KEY || DEFAULT_KEY,
  remoteProject: process.env.REMOTE_PROJECT || '/path/to/project',
  gradle: process.env.GRADLE_BIN || 'gradle',
  sdk: process.env.ANDROID_SDK_ROOT || '',
  buildTask: process.env.BUILD_TASK || ':app:assembleRelease',
  buildCmd: process.env.BUILD_CMD || '',
  buildArtifactGlob: process.env.BUILD_ARTIFACT_GLOB || 'app/build/outputs/apk/release/*.apk',
  harnessBase: DEFAULT_HARNESS_BASE,
  harnessTaskCmd: DEFAULT_HARNESS_TASK_CMD,
  dshCmd: process.env.AGENT_DSH_CMD || 'dsh',
  proxyUrl: process.env.PROXY_URL || '',
  notifyCommand: DEFAULT_NOTIFY_CMD,
  codexWrappers: {
    exec: process.env.AGENT_CODEX_EXEC_CMD || 'codex-exec',
    review: process.env.AGENT_CODEX_REVIEW_CMD || 'codex-review',
    test: process.env.AGENT_CODEX_TEST_CMD || 'codex-test',
  },
  codexModels: {},
  codexProviders: {},
  claudeWrapper: process.env.AGENT_CLAUDE_CMD || 'claude-harness',
  claudeModel: process.env.AGENT_CLAUDE_MODEL || '',
  claudeProvider: process.env.AGENT_CLAUDE_PROVIDER || '',
}

function ensureDir() {
  try {
    fs.mkdirSync(DIR, { recursive: true, mode: 0o700 })
    fs.chmodSync(DIR, 0o700)
  } catch (e) { /* 目录权限失败在下面读配置时会暴露 */ }
}

function log(line) {
  try { fs.appendFileSync(LOG, new Date().toISOString() + ' ' + line + '\n') } catch (e) { /* 日志失败不影响功能 */ }
}

function loadConfig() {
  ensureDir()
  let stored = {}
  try { stored = JSON.parse(fs.readFileSync(CONFIG, 'utf8')) } catch (e) { /* 首次运行 */ }
  const cfg = { ...DEFAULTS, ...stored }
  if (!fs.existsSync(cfg.key) && cfg.key === DEFAULT_KEY && fs.existsSync(DEFAULT_SSH_KEY)) {
    try {
      fs.copyFileSync(DEFAULT_SSH_KEY, DEFAULT_KEY)
      fs.chmodSync(DEFAULT_KEY, 0o600)
    } catch (e) { /* server_status 会报告缺失 */ }
  }
  return cfg
}

function saveConfig(cfg) {
  ensureDir()
  fs.writeFileSync(CONFIG, JSON.stringify(cfg, null, 2) + '\n', { mode: 0o600 })
  try { fs.chmodSync(CONFIG, 0o600) } catch (e) { /* 忽略 */ }
}

function keyReady(cfg) {
  try { return fs.statSync(cfg.key).isFile() } catch (e) { return false }
}

// 连接复用在本机不可用：实测 ControlMaster 的 master 进程在 proot 容器里
// 活不过一条命令（socket 文件留下、没有监听者，-O check 报 No such file）。
// ControlPersist 的后台 ssh 会被进程回收，所以不要加 Multiplexing 选项，
// 否则每次只会多留下一个 stale socket 并打印 "disabling multiplexing"。
function sshBase(cfg) {
  return [
    '-i', cfg.key,
    '-p', String(cfg.port),
    '-o', 'BatchMode=yes',
    '-o', 'StrictHostKeyChecking=accept-new',
    '-o', 'ConnectTimeout=10',
    // host key 轮换要用 link(2) 建 .old，本机 proot 禁了它，
    // 于是每条命令都刷两行 Permission denied。关掉轮换即可。
    '-o', 'UpdateHostKeys=no',
    '-o', 'ServerAliveInterval=15',
    '-o', 'ServerAliveCountMax=3',
  ]
}

function scpBase(cfg) {
  return [
    '-i', cfg.key,
    '-P', String(cfg.port),
    '-o', 'BatchMode=yes',
    '-o', 'StrictHostKeyChecking=accept-new',
    '-o', 'ConnectTimeout=10',
    '-r',
  ]
}

// 脚本不再进 argv：stdin 先落到远端临时文件，再执行。
// 这样长度不受 argv 限制，脚本里的 read/cat 也不会把剩余脚本吃掉。
const WRAPPER = 'T=$(mktemp /tmp/dsh-script-XXXXXX) && trap \'rm -f "$T"\' EXIT && cat > "$T" && bash "$T"'

function runScript(cfg, script, timeoutMs = 60000, options = {}) {
  return new Promise((resolve, reject) => {
    if (!keyReady(cfg)) {
      reject(new Error('SSH 密钥不存在：' + cfg.key + '。先跑 server_ensure，或把私钥放到这个路径。'))
      return
    }
    const bytes = Buffer.byteLength(String(script))
    if (bytes > MAX_SCRIPT) {
      reject(new Error('脚本过长：' + bytes + ' 字节，上限 ' + MAX_SCRIPT + '。拆成几次执行，或先 server_write 到远端再执行。'))
      return
    }
    const runId = options.runId || newRunId('run')
    const commandHash = createHash('sha256').update(String(script)).digest('hex').slice(0, 16)
    runs.add({
      ...(options.meta || {}),
      runId,
      kind: options.kind || 'ssh',
      state: 'pending',
      commandHash,
      command: redactSecrets(String(options.label || '')).slice(0, 200),
      host: cfg.user + '@' + cfg.host,
      startedAt: new Date().toISOString(),
    })
    let child
    try {
      child = spawn('ssh', [...sshBase(cfg), '-T', cfg.user + '@' + cfg.host, WRAPPER], { stdio: ['pipe', 'pipe', 'pipe'] })
    } catch (error) {
      runs.update(runId, { state: 'not-accepted', error: String(error && error.message ? error.message : error) })
      reject(error)
      return
    }
    const outChunks = []
    const errChunks = []
    let outBytes = 0
    let errBytes = 0
    let dropped = false
    let killed = false
    let settled = false
    let accepted = false
    let timer = null
    const settle = (code, extraErr) => {
      if (settled) return
      settled = true
      if (timer) clearTimeout(timer)
      const err = Buffer.concat(errChunks).toString('utf8') + (extraErr ? (extraErr.startsWith('\n') ? '' : '\n') + extraErr : '')
      const transportError = isSshTransportError({ code, err })
      const state = killed || transportError ? 'unknown' : (accepted ? 'done' : 'not-accepted')
      runs.update(runId, {
        state,
        exitCode: killed ? null : (typeof code === 'number' ? code : null),
        truncated: dropped,
        finishedAt: new Date().toISOString(),
      })
      resolve({
        ok: code === 0 && !killed,
        code: killed ? 1 : (typeof code === 'number' ? code : 1),
        out: Buffer.concat(outChunks).toString('utf8'),
        err,
        killed,
        dropped,
        runId,
      })
    }
    timer = setTimeout(() => {
      killed = true
      try { child.kill('SIGKILL') } catch (e) { /* 已退出 */ }
      settle(1)
    }, timeoutMs)
    const pump = (chunks, isOut) => (chunk) => {
      const used = isOut ? outBytes : errBytes
      if (used >= MAX_CAPTURE) { dropped = true; return }
      const room = MAX_CAPTURE - used
      const part = chunk.length > room ? chunk.subarray(0, room) : chunk
      chunks.push(Buffer.isBuffer(part) ? part : Buffer.from(part))
      if (isOut) outBytes += part.length; else errBytes += part.length
      if (chunk.length > room) dropped = true
    }
    child.stdout.on('data', pump(outChunks, true))
    child.stderr.on('data', pump(errChunks, false))
    child.stdin.on('error', () => { /* 远端提前退出导致的 EPIPE */ })
    child.on('error', (error) => {
      if (error && error.code === 'ENOENT') {
        settled = true
        if (timer) clearTimeout(timer)
        runs.update(runId, { state: 'not-accepted', error: 'ssh client missing' })
        reject(new Error('本机没有 ssh 客户端；先跑 server_ensure 安装 openssh-client。'))
        return
      }
      settle(1, String(error && error.message ? error.message : error))
    })
    child.on('spawn', () => {
      accepted = true
      runs.update(runId, { state: 'accepted' })
      if (typeof options.onAccepted === 'function') {
        try { options.onAccepted(runId) } catch (e) { /* 回调失败不影响执行 */ }
      }
    })
    child.on('close', (code) => { settle(code) })
    child.stdin.end(String(script))
  })
}

function sshRun(cfg, command, timeoutMs, options = {}) {
  return runScript(cfg, command, timeoutMs, options)
}

function pruneOut(keep = 60) {
  try {
    const files = fs.readdirSync(OUT_DIR).map((n) => {
      let t = 0
      try { t = fs.statSync(path.join(OUT_DIR, n)).mtimeMs } catch (e) { /* 忽略 */ }
      return { n, t }
    }).sort((a, b) => b.t - a.t)
    for (const f of files.slice(keep)) { try { fs.unlinkSync(path.join(OUT_DIR, f.n)) } catch (e) { /* 忽略 */ } }
  } catch (e) { /* 目录不存在 */ }
}

function spill(text, label) {
  try {
    fs.mkdirSync(OUT_DIR, { recursive: true, mode: 0o700 })
    const stamp = new Date().toISOString().replace(/[:.]/g, '-')
    const safe = String(label).replace(/[^A-Za-z0-9_-]+/g, '_').slice(0, 40)
    const file = path.join(OUT_DIR, stamp + '-' + safe + '.log')
    fs.writeFileSync(file, String(text), { mode: 0o600 })
    pruneOut()
    return file
  } catch (e) {
    return null
  }
}

function format(result, title = 'remote') {
  const out = String(result && result.out != null ? result.out : '')
  const err = String(result && result.err != null ? result.err : '')
  const code = result && typeof result.code === 'number' ? result.code : (result && result.ok ? 0 : 1)
  const notes = []
  const lines = [
    title + ' exit=' + code,
    '--- stdout ---',
    clip(out, PREVIEW_OUT),
    '--- stderr ---',
    clip(err, PREVIEW_ERR),
  ]
  if (out.length > PREVIEW_OUT) {
    const f = spill(out, title + '-stdout')
    notes.push(f ? '完整 stdout 已落盘：' + f : '（stdout 超长且落盘失败）')
  }
  if (err.length > PREVIEW_ERR) {
    const f = spill(err, title + '-stderr')
    notes.push(f ? '完整 stderr 已落盘：' + f : '（stderr 超长且落盘失败）')
  }
  if (result && result.killed) notes.push('（命令超时被终止；远端进程可能仍在跑，长任务请用 background:true + server_job）')
  if (result && (result.dropped || result.truncated)) notes.push('（输出超过上限被截断，只保留了前面部分）')
  if (result && result.runId) notes.push('run: ' + result.runId)
  return notes.length ? lines.join('\n') + '\n' + notes.join('\n') : lines.join('\n')
}

async function startBackground(cfg, command, cwd, meta = {}, runId = '') {
  const id = runId || ('srv-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 6))
  const logFile = '/tmp/dsh-job-' + id + '.log'
  const lines = []
  if (cwd) lines.push('cd ' + q(cwd) + ' || { echo "server_exec: cd 失败" >&2; exit 2; }')
  lines.push('setsid nohup bash -c ' + q(command + '\nprintf \'__DSH_RC__%s\\n\' "$?"') + ' > ' + q(logFile) + ' 2>&1 < /dev/null &')
  lines.push('p=$!')
  lines.push('printf \'__DSH_PID__%s\\n\' "$p"')
  lines.push(`printf '__DSH_BOOT__%s\\n' "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)"`)
  lines.push(`printf '__DSH_START__%s\\n' "$(awk -F')' '{n=split($2,a," "); print a[20]}' /proc/$p/stat 2>/dev/null)"`)
  const result = await runScript(cfg, lines.join('\n') + '\n', 30000, {
    kind: 'job-launch',
    label: 'background launch ' + String(command).slice(0, 80),
  })
  const identity = parseIdentityMarkers(result.out)
  if (!identity.pid) {
    return format(result, 'background') + '\n（没拿到 pid：后台任务可能没起来，看上面的 stderr）'
  }
  const commandHash = createHash('sha256').update(String(command)).digest('hex').slice(0, 16)
  const redactedCommand = redactSecrets(String(command)).slice(0, 400)
  const startedAt = new Date().toISOString()
  const job = addJob({
    ...meta,
    id,
    pid: identity.pid,
    log: logFile,
    cwd: cwd || '',
    command: redactedCommand,
    startedAt,
    host: cfg.user + '@' + cfg.host,
    bootId: identity.bootId,
    startTicks: identity.startTicks,
    runId: id,
  })
  runs.add({
    ...meta,
    runId: id,
    kind: 'job',
    state: 'running',
    jobId: id,
    pid: job.pid,
    bootId: job.bootId,
    startTicks: job.startTicks,
    log: job.log,
    commandHash,
    command: redactedCommand,
    host: job.host,
    startedAt,
  })
  log('background ' + job.id + ' pid=' + job.pid)
  return 'background job=' + job.id + ' pid=' + job.pid + '\n' +
    'run: ' + id + '\n' +
    'log: ' + job.log + '\n' +
    '看输出：server_job {jobId:"' + job.id + '", op:"logs"}；结束：op:"kill"'
}


// 前台执行的语义：timeout 是「人愿意站着等多久」，不是「命令能活多久」。
// 到点不再杀掉然后报失败 —— 远端命令本来就在 setsid 里跑，直接收编成后台任务，
// 返回 jobId。这样既不会「看起来失败了其实还在跑」，也不会重复下发。
// 长连通道实例：apply 时建，dispose 时关。
let channel = null

// 走长连通道执行；返回 null 表示请求还没被接受（没写出 RUN），调用方可以退回一次性 ssh。
// 一旦 RUN 写出（accepted），断连/超时只返回 unknown/detached，绝不回退重跑。
async function tryChannel(cfg, script, timeoutMs, command, cwd, runId) {
  if (!channel) return null
  let r
  try {
    r = await channel.run(script, timeoutMs, {
      requestId: runId,
      onAccepted: (id) => runs.update(id, { state: 'accepted' }),
    })
  } catch (e) {
    const msg = e && e.message ? e.message : String(e)
    log('channel threw: ' + msg)
    runs.update(runId, { state: 'unknown', error: msg })
    return { kind: 'unknown', runId, pid: null, err: 'channel threw: ' + msg }
  }
  const decision = decideChannelOutcome(r)
  if (decision.kind === 'not-accepted') {
    runs.update(runId, { state: 'not-accepted', error: decision.err || '' })
    return null
  }
  if (r.timedOut || r.channelLost) log('channel ' + (r.timedOut ? 'timeout' : 'lost') + ' pid=' + (r.pid || '-'))
  if (decision.kind === 'detached') {
    const job = addJob({
      id: runId,
      pid: decision.pid,
      log: decision.log,
      cwd: cwd || '',
      command: redactSecrets(String(command || '')).slice(0, 400),
      startedAt: new Date().toISOString(),
      host: cfg.user + '@' + cfg.host,
      detached: true,
      bootId: decision.bootId,
      startTicks: decision.startTicks,
      runId,
    })
    runs.update(runId, {
      state: 'detached', jobId: job.id, pid: job.pid,
      bootId: job.bootId, startTicks: job.startTicks, log: job.log,
    })
    log('channel detach ' + job.id + ' pid=' + job.pid)
    return { kind: 'detached', job, runId }
  }
  if (decision.kind === 'unknown') {
    runs.update(runId, {
      state: 'unknown', pid: decision.pid || null, reason: decision.reason,
      error: decision.err || '', bootId: decision.bootId || '', startTicks: decision.startTicks || '',
    })
    return {
      kind: 'unknown', runId, pid: decision.pid || null, reason: decision.reason,
      err: decision.err, bootId: decision.bootId, startTicks: decision.startTicks,
    }
  }
  runs.update(runId, { state: 'done', exitCode: r.code, truncated: Boolean(r.truncated) })
  return { kind: 'done', result: { ...decision.result, runId }, runId }
}

async function execOrDetach(cfg, command, cwd, timeoutMs) {
  const runId = newRunId('run')
  const commandHash = createHash('sha256').update(String(command)).digest('hex').slice(0, 16)
  runs.add({
    runId,
    kind: 'exec',
    state: 'pending',
    commandHash,
    command: redactSecrets(String(command)).slice(0, 200),
    host: cfg.user + '@' + cfg.host,
    startedAt: new Date().toISOString(),
  })
  // 先走长连通道（22ms/条）；只有请求没被接受时才退回一次性 ssh。
  const prelude0 = cwd ? 'cd ' + q(cwd) + ' || { echo "server_exec: cd 失败" >&2; exit 2; }\n' : ''
  const viaChannel = await tryChannel(cfg, prelude0 + command + '\n', timeoutMs, command, cwd, runId)
  if (viaChannel) return viaChannel
  const logFile = '/tmp/dsh-fg-' + runId + '.log'
  const body = [
    'set -u',
    cwd ? 'cd ' + q(cwd) + ' || { echo "server_exec: cd 失败" >&2; exit 2; }' : '',
    'o=' + q(logFile),
    'setsid bash -c ' + q(command) + ' > "$o" 2>&1 < /dev/null &',
    'p=$!',
    'printf \'__DSH_BG_PID__%s\\n\' "$p"',
    `printf '__DSH_BG_BOOT__%s\\n' "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)"`,
    `printf '__DSH_BG_START__%s\\n' "$(awk -F')' '{n=split($2,a," "); print a[20]}' /proc/$p/stat 2>/dev/null)"`,
    'wait "$p"; rc=$?',
    'printf \'__DSH_RC__%s\\n\' "$rc"',
    'cat "$o"',
  ].filter(Boolean).join('\n') + '\n'

  const result = await runScript(cfg, body, timeoutMs, { runId, kind: 'exec', label: command })
  const pidMatch = /__DSH_BG_PID__(\d+)/.exec(result.out)
  const rcMatch = /__DSH_RC__(\d+)/.exec(result.out)
  const identity = parseIdentityMarkers(result.out, 'BG_')
  const decision = decideSshOutcome(result, { rcMatch, pidMatch, logFile })
  if (decision.kind === 'done' && isSshTransportError(result)) {
    runs.update(runId, { state: 'unknown', reason: 'ssh-transport' })
    return { kind: 'unknown', runId, pid: null, reason: 'ssh-transport', err: result.err || '' }
  }
  if (decision.kind === 'done') {
    if (rcMatch) {
      result.out = result.out
        .replace(/^__DSH_BG_PID__\d+\n/, '')
        .replace(/^__DSH_BG_BOOT__\S+\n/, '')
        .replace(/^__DSH_BG_START__\d*\n/, '')
        .replace(/^__DSH_RC__\d+\n/, '')
      result.code = Number(rcMatch[1])
      result.ok = result.code === 0 && !result.killed
    }
    runs.update(runId, { state: 'done', exitCode: result.code })
    return { kind: 'done', result: { ...result, runId }, runId }
  }
  if (decision.kind === 'detached') {
    const job = addJob({
      id: runId,
      pid: decision.pid,
      log: logFile,
      cwd: cwd || '',
      command: redactSecrets(String(command)).slice(0, 400),
      startedAt: new Date().toISOString(),
      host: cfg.user + '@' + cfg.host,
      detached: true,
      bootId: identity.bootId,
      startTicks: identity.startTicks,
      runId,
    })
    runs.update(runId, {
      state: 'detached', jobId: job.id, pid: job.pid,
      bootId: job.bootId, startTicks: job.startTicks, log: job.log,
    })
    log('detach ' + job.id + ' pid=' + job.pid)
    return { kind: 'detached', job, runId }
  }
  runs.update(runId, { state: 'unknown', reason: decision.reason })
  return { kind: 'unknown', runId, pid: null, reason: decision.reason, err: decision.err || result.err || '' }
}
// ---------- 服务器上的 agent CLI：codex / dsh ----------
//
// 这两个是服务器上现成的、可以直接当工具调用的 agent，不需要手搓 ssh 拼接：
//   server_codex —— 走可配置的 codex 包装器（默认 codex-exec/review/test，见 docs/integration.md）
//   server_dsh   —— 走服务器自带的 DeepSeek Harness CLI（headless profile，单次问答）
//
// 注意 ssh 的 stdin 已经被脚本占用（命令经 stdin 送达），所以 prompt 必须
// base64 落到远端临时文件、再以 argv 传给 CLI；`codex exec -` 或 `echo | dsh`
// 这类 stdin 形式在这里不可用。
// ---------- governed workspace：profile / lease / disposable worktree ----------
async function acquireGovernedWorkspace(cfg, { profile, cwd, base, task, runId, agent }) {
  const spec = PROFILES[profile]
  if (!spec) throw new Error('未知 profile：' + profile)
  const harnessBase = (cfg && cfg.harnessBase) || DEFAULT_HARNESS_BASE
  const leaseDir = String(harnessBase).replace(/\/+$/, '') + '/.locks/workspaces'
  let workspace = cwd
  let worktree = null
  if (spec.isolated) {
    if (!base) throw new Error('profile=verify 需要 base（git 仓库路径）')
    const dir = worktreePath({ task, runId, harnessBase })
    const res = await runScript(cfg, worktreeCreateScript({ base, ref: 'HEAD', dir }), 120000, { label: 'worktree create ' + runId })
    const parsed = parseWorktreeResult(res.out)
    if (parsed.status !== 'created') {
      throw new Error('创建一次性 worktree 失败：' + String(parsed.detail || res.err || res.out || '').trim().slice(0, 800))
    }
    workspace = dir
    worktree = { base, dir }
  }
  let leaseHash = ''
  if (spec.writable) {
    const owner = { runId, task: task || '', agent, profile, workspace, startedAt: new Date().toISOString() }
    const res = await runScript(cfg, leaseAcquireScript({ cwd: workspace, runId, owner, leaseDir }), 60000, { label: 'lease acquire ' + runId })
    const parsed = parseLeaseResult(res.out)
    if (parsed.status !== 'acquired') {
      if (worktree) {
        try { await runScript(cfg, worktreeRemoveScript(worktree), 60000, { label: 'worktree rollback ' + runId }) } catch (e) { /* 保留租约给人工核对 */ }
      }
      const detail = parsed.status === 'busy'
        ? ('被占用：' + (parsed.ownerText || '未知 owner'))
        : (parsed.detail || res.err || res.out || '')
      throw new Error('工作区租约获取失败（不会启动写入者）：' + String(detail).trim().slice(0, 800))
    }
    leaseHash = parsed.hash || ''
  }
  return { workspace, worktree, leaseHash, leaseDir }
}

function governedCleanupLines({ workspace, runId, worktree, leaseHash, leaseDir }) {
  const lines = []
  if (worktree) lines.push(worktreeRemoveCommand({ base: worktree.base, dir: worktree.dir }))
  if (leaseHash) lines.push(leaseReleaseCommand({ cwd: workspace, runId, leaseDir }))
  return lines
}

async function rollbackGovernedWorkspace(cfg, { workspace, runId, worktree, leaseHash, leaseDir }) {
  const lines = governedCleanupLines({ workspace, runId, worktree, leaseHash, leaseDir })
  if (!lines.length) return
  try { await runScript(cfg, lines.join('\n') + '\n', 60000, { label: 'workspace rollback ' + runId }) } catch (e) { /* 保留租约给人工核对 */ }
}

// ---------- 相对路径解析 ----------

function resolveRemote(cfg, input) {
  const s = String(input || '').trim()
  if (!s) return ''
  if (s.startsWith('/')) return s
  if (s === '~' || s.startsWith('~/')) {
    if (cfg.user !== 'root') throw new Error('远程用户不是 root，请写绝对路径：' + s)
    return '/root' + s.slice(1)
  }
  return path.posix.join(cfg.remoteProject || DEFAULTS.remoteProject, s)
}

// ---------- 远端读写 ----------

async function remoteWrite(cfg, target, content, options = {}) {
  const mkdirs = options.mkdirs !== false
  const buf = Buffer.from(String(content), 'utf8')
  if (buf.length > MAX_SCRIPT) {
    throw new Error('内容过大：' + buf.length + ' 字节，上限 ' + MAX_SCRIPT + '；大文件请用 server_put。')
  }
  const mode = String(options.mode || '')
  if (mode && !/^[0-7]{3,4}$/.test(mode)) throw new Error('mode 只能是 600 / 644 / 0755 这类八进制')
  const dir = path.posix.dirname(target)
  const b64 = buf.toString('base64').replace(/(.{1,76})/g, '$1\n')
  const lines = [
    'set -e',
    'f=' + q(target),
    mkdirs
      ? 'mkdir -p ' + q(dir)
      : '[ -d ' + q(dir) + ' ] || { echo "目录不存在，需要 mkdirs:true" >&2; exit 2; }',
    // 软链要写到它指向的真实文件：mv 会顶掉链接本身，目标却没动。
    'r="$f"',
    'if [ -L "$f" ]; then r=$(readlink -f "$f") || { echo "软链解析失败" >&2; exit 3; }; fi',
    // 覆盖已有文件时保留原权限：临时文件吃 umask，不 chmod 会把 755 变 644。
    'old=$(stat -c %a "$r" 2>/dev/null || true)',
    't="${r}.dsh-tmp.$$"',
    'base64 -d > "$t" <<\'DSH_B64_EOF\'',
    b64,
    'DSH_B64_EOF',
    mode ? 'chmod ' + mode + ' "$t"' : 'if [ -n "$old" ]; then chmod "$old" "$t"; fi',
    'mv -f "$t" "$r"',
    'printf \'__DSH_WROTE__%s %s\\n\' "$(wc -c < "$r")" "$r"',
  ]
  const result = await runScript(cfg, lines.join('\n') + '\n', 60000, { label: 'write ' + target })
  const wrote = /__DSH_WROTE__(\d+) ([^\n]+)/.exec(result.out)
  if (result.code !== 0 || !wrote) {
    throw new Error('写远端失败：' + target + '\n' + (result.err || result.out || '').trim().slice(0, 800))
  }
  return { bytes: Number(wrote[1]), expected: buf.length, path: wrote[2].trim(), requested: target }
}

async function remoteRead(cfg, target) {
  const lines = [
    'f=' + q(target),
    '[ -f "$f" ] || { echo "不是可读文件" >&2; exit 4; }',
    'cat "$f"',
  ]
  const result = await runScript(cfg, lines.join('\n') + '\n', 60000, { label: 'read ' + target })
  if (result.code === 4) throw new Error('读失败：' + target + ' 不存在或不是普通文件')
  if (result.code !== 0) throw new Error('读远端失败：' + target + '\n' + (result.err || '').trim().slice(0, 800))
  if (result.dropped) throw new Error('文件超过 ' + Math.round(MAX_CAPTURE / 1048576) + 'MB，server_edit 不支持；请用 server_get 拉到本地改。')
  return result.out
}

const AGENT_METRIC_TOOLS = new Set(['server_codex', 'server_dsh', 'server_claude'])

function register(ctx, tool) {
  const wrapped = {
    ...tool,
    async execute(...args) {
      const started = Date.now()
      const input = (args && args[0]) || {}
      try {
        const result = await tool.execute.apply(this, args)
        const text = String(result ?? '')
        const outcome = classifyToolOutcome(text)
        const rec = { tool: tool.name, durationMs: Date.now() - started, outcome }
        if (outcome === 'unknown') rec.retryNeeded = true
        const runMatch = /(?:^|\n)run\s*:\s*([A-Za-z0-9._-]+)/.exec(text)
        if (runMatch) rec.runId = runMatch[1]
        const jobMatch = /(?:^|\n)(?:background )?job[=:]\s*([A-Za-z0-9._-]+)/.exec(text)
        if (jobMatch) rec.jobId = jobMatch[1]
        if (AGENT_METRIC_TOOLS.has(tool.name)) {
          const promptBytes = Buffer.byteLength(typeof input.prompt === 'string' ? input.prompt : '', 'utf8')
          const outputBytes = Buffer.byteLength(text, 'utf8')
          rec.promptBytes = promptBytes
          rec.outputBytes = outputBytes
          rec.tokenEstimate = estimateTokens(promptBytes + outputBytes)
        }
        metrics.append(rec)
        return result
      } catch (error) {
        metrics.append({
          tool: tool.name,
          durationMs: Date.now() - started,
          outcome: 'error',
          error: redactSecrets(String(error && error.message ? error.message : error)).slice(0, 200),
        })
        throw error
      }
    },
  }
  ctx.tools.register(defineTool({
    ...wrapped,
    output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: String(value) }] },
  }))
}

export function apply(ctx) {
  ensureDir()
  if (!fs.existsSync(CONFIG)) saveConfig(DEFAULTS)
  const cfg = loadConfig()
  try { if (keyReady(cfg)) fs.chmodSync(cfg.key, 0o600) } catch (e) { /* 忽略 */ }
  log('apply v' + VERSION + ' target=' + cfg.user + '@' + cfg.host + ':' + cfg.port + ' key=' + (keyReady(cfg) ? 'ok' : 'missing'))

  channel = createChannel({ cfg, sshArgs: sshBase, log })
  const closeChannel = () => { try { channel && channel.close() } catch (e) {} channel = null }
  // 卸载时关掉常驻 ssh，否则每次热重载都会漏一条连接。
  if (typeof ctx.effect === 'function') ctx.effect(() => closeChannel)
  else if (typeof ctx.on === 'function') ctx.on('dispose', closeChannel)

  register(ctx, {
    name: 'server_status',
    description: '检查构建服务器通道：本机 ssh、密钥、远端主机、项目路径、Java/Gradle/SDK 和磁盘。',
    parameters: {},
    async execute() {
      const current = loadConfig()
      let sshVersion = 'missing'
      try {
        const version = await exec('ssh', ['-V'], { timeout: 5000, encoding: 'utf8' })
        sshVersion = String(version.stderr || version.stdout || '').trim()
      } catch (error) {
        if (error && error.code !== 'ENOENT') sshVersion = String(error && error.message ? error.message : error)
      }
      const jobs = Object.values(loadJobs())
      const lines = [
        'server-link v' + VERSION,
        'config   : ' + CONFIG,
        'target   : ' + cfg.user + '@' + cfg.host + ':' + cfg.port,
        'key      : ' + current.key + (keyReady(current) ? ' (OK)' : ' (MISSING)'),
        'ssh      : ' + sshVersion,
        'project  : ' + current.remoteProject,
        'jobs     : ' + jobs.length + ' 条记录（server_job op:"list" 查看）',
      ]
      if (!keyReady(current)) {
        return lines.join('\n') + '\n\n（密钥缺失：把私钥放到上面的 key 路径，或运行 server_ensure）'
      }
      const remote = [
        'printf \'host=\'; hostname',
        'printf \'date=\'; date -Is',
        'printf \'bash=\'; command -v bash || echo missing',
        'printf \'project=\'; if [ -d ' + q(current.remoteProject) + ' ]; then echo yes; else echo no; fi',
        'printf \'java=\'; java -version 2>&1 | head -n 1',
        'printf \'gradle=\'; if [ -x ' + q(current.gradle) + ' ]; then echo yes; else echo no; fi',
        'printf \'sdk=\'; if [ -d ' + q(current.sdk) + ' ]; then echo yes; else echo no; fi',
        'df -h /root | tail -n 1',
      ].join('; ')
      const result = await sshRun(current, remote, 60000, { label: 'server_status' })
      lines.push('', format(result, 'remote'))
      const proxy = await runScript(current, proxyHealthScript(current.proxyUrl), 15000, { label: 'proxy health' })
      const health = parseProxyHealth(proxy.out)
      lines.push('', 'proxy    : ' + health.status + (current.proxyUrl ? '（tcp=' + String(health.tcp) + '，http=' + health.http + '）' : '（未配置 PROXY_URL / config.proxyUrl）'))
      if (health.status !== 'ok' && health.status !== 'unconfigured') {
        lines.push('（代理不可用时不会静默回退到其他代理，也不会改用中转层）')
      }
      const unknownRuns = runs.list().filter((r) => r.state === 'unknown').length
      lines.push('runs     : ' + runs.size() + ' 条记录（unknown ' + unknownRuns + '，server_job op:"reconcile" 对账）')
      const m = metrics.summary()
      lines.push('metrics  : ' + m.total + ' 次 / ok ' + m.ok + ' / error ' + m.error + ' / unknown ' + m.unknown +
        ' / retryNeeded ' + m.retryNeeded + ' / avg ' + m.avgDurationMs + 'ms / tokenEstimate ' + m.tokenEstimateTotal)
      return lines.join('\n')
    },
  })

  register(ctx, {
    name: 'server_ensure',
    description: '检查/安装本机 openssh-client，并确保 plugin 自己有可用的私钥副本。',
    parameters: {},
    async execute() {
      const lines = []
      try {
        const version = await exec('ssh', ['-V'], { timeout: 5000, encoding: 'utf8' })
        lines.push('ssh: 已安装 ' + String(version.stderr || version.stdout || '').trim())
      } catch (error) {
        if (error && error.code !== 'ENOENT') throw error
        lines.push('ssh: 缺失，安装 openssh-client…')
        const install = await exec('bash', ['-lc', 'apt-get update && apt-get install -y openssh-client'], {
          timeout: 300000, maxBuffer: 16 * 1024 * 1024, encoding: 'utf8',
        })
        lines.push(clip((install.stdout || '') + (install.stderr || ''), 4000))
      }
      const current = loadConfig()
      if (keyReady(current)) lines.push('key: ' + current.key + ' (OK)')
      else if (current.key === DEFAULT_KEY && fs.existsSync(DEFAULT_SSH_KEY)) {
        fs.copyFileSync(DEFAULT_SSH_KEY, DEFAULT_KEY)
        fs.chmodSync(DEFAULT_KEY, 0o600)
        lines.push('key: 已从 ' + DEFAULT_SSH_KEY + ' 复制到 ' + DEFAULT_KEY)
      } else lines.push('key: MISSING ' + current.key)
      return lines.join('\n')
    },
  })

  register(ctx, {
    name: 'server_exec',
    description: '在构建服务器上以 root 执行命令（等价 ssh root@host；会返回 exit/stdout/stderr）。命令按脚本经 stdin 送达：带引号、$()、反引号、中文、几十 KB 都不需要转义。timeoutMs 是「前台等待上限」而非命令寿命：到点不杀，命令自动转入后台并返回 jobId。长任务仍应直接 background:true。',
    parameters: {
      command: { type: 'string', required: true, description: '远端 shell 脚本（原样送达，不需要转义）' },
      timeoutMs: { type: 'number', description: '超时毫秒，默认 120000，最大 1800000（background 模式下不生效）' },
      cwd: { type: 'string', description: '执行前 cd 到该远端目录；相对路径按 remoteProject 解析' },
      background: { type: 'boolean', description: '后台运行并立刻返回 jobId/pid，用 server_job 看日志/结束（不会再挂住通道）' },
    },
    async execute(args) {
      const command = String((args && args.command) || '')
      if (!command.trim()) throw new Error('server_exec 需要 command')
      const current = loadConfig()
      const cwd = args && args.cwd ? resolveRemote(current, String(args.cwd)) : ''
      log('exec ' + (args && args.background ? '[bg] ' : '') + command.slice(0, 200).replace(/\s+/g, ' '))
      if (args && args.background) {
        return startBackground(current, command, cwd)
      }
      const timeout = Math.min(1800000, Math.max(1000, Number(args && args.timeoutMs) || 120000))
      const outcome = await execOrDetach(current, command, cwd, timeout)
      if (outcome.kind === 'done') return format(outcome.result)
      if (outcome.kind === 'unknown') {
        const lines = ['server_exec 通道中断，命令状态未知（既不保证成功，也不保证失败，且不会自动重跑）']
        lines.push('run   : ' + (outcome.runId || '未知'))
        lines.push('pid   : ' + (outcome.pid ? outcome.pid : '未知（连 PID 都没来得及拿到）'))
        if (outcome.reason) lines.push('原因  : ' + outcome.reason)
        if (outcome.err) lines.push('通道错误：' + String(outcome.err).trim().split('\n').slice(-2).join(' / '))
        if (outcome.pid) lines.push('确认/停止：server_exec {command:"ps -p ' + outcome.pid + '; kill ' + outcome.pid + '"}')
        return lines.join('\n')
      }
      if (outcome.kind === 'detached') {
        return [
          'server_exec 超过 ' + Math.round(timeout / 1000) + 's，已转后台（不是失败，命令仍在跑）',
          'run   : ' + (outcome.runId || outcome.job.id),
          'job   : ' + outcome.job.id,
          'pid   : ' + outcome.job.pid,
          'log   : ' + outcome.job.log,
          '看输出/结束：server_job {jobId:"' + outcome.job.id + '", op:"logs"|"kill"}',
        ].join('\n')
      }
      return format(outcome.result)
    },
  })

  register(ctx, {
    name: 'server_job',
    description: '管理 server_exec background:true 起的后台任务：op=status 看状态与日志尾、logs 看日志、kill/kill9 结束（先验证 pid 归属）、reconcile 对账 unknown 运行、list 列出全部。',
    parameters: {
      jobId: { type: 'string', description: 'server_exec background:true 返回的 jobId（op=list/reconcile 时可省略）' },
      op: { type: 'string', enum: ['status', 'logs', 'kill', 'kill9', 'list', 'reconcile'], description: '默认 status' },
      lines: { type: 'number', description: 'logs/status 返回的日志行数，默认 200/20' },
    },
    async execute(args) {
      const op = String((args && args.op) || 'status')
      const current = loadConfig()
      const jobs = loadJobs()
      if (op === 'list') {
        const rows = Object.values(jobs).sort((a, b) => new Date(b.startedAt || 0) - new Date(a.startedAt || 0))
        if (rows.length === 0) return '还没有后台任务。用 server_exec {background:true} 起一个。'
        const probe = await runScript(current, identityProbeScript(rows.slice(0, 30)), 60000, { label: 'job list probe' })
        const states = parseIdentityProbe(probe.out)
        const out = rows.map((j) => {
          const state = states[j.id] || 'dead'
          return j.id + '  ' + state + '  pid=' + j.pid + '  ' + j.startedAt + '  ' + redactSecrets(String(j.command || '')).slice(0, 80)
        })
        return 'jobs (' + rows.length + ')\n' + out.join('\n')
      }
      if (op === 'reconcile') {
        const pending = runs.list().filter((r) => ['unknown', 'accepted', 'running'].includes(r.state))
        if (pending.length === 0) return '没有需要对账的运行记录。'
        const withIdentity = pending.filter((r) => r.pid && r.startTicks && r.bootId)
        let states = {}
        if (withIdentity.length) {
          const probe = await runScript(current, identityProbeScript(withIdentity.map((r) => ({
            id: r.runId, pid: r.pid, startTicks: r.startTicks, bootId: r.bootId,
          }))), 60000, { label: 'run reconcile probe' })
          states = parseIdentityProbe(probe.out)
        }
        const lines = []
        for (const r of pending) {
          let result
          if (!r.pid) result = 'no-pid'
          else if (states[r.runId]) result = states[r.runId]
          else result = 'unverified'
          runs.update(r.runId, { reconciledAt: new Date().toISOString(), reconcileResult: result })
          lines.push(r.runId + '  state=' + r.state + '  reconcile=' + result + (r.pid ? '  pid=' + r.pid : ''))
        }
        return 'reconcile (' + pending.length + ')\n' + lines.join('\n')
      }
      const id = String((args && args.jobId) || '')
      if (!id) throw new Error('server_job 需要 jobId（或用 op:"list" 列出来）')
      const job = jobs[id]
      if (!job) throw new Error('没有这个 job：' + id + '（用 op:"list" 看已有的）')
      const n = Math.min(2000, Math.max(1, Number(args && args.lines) || (op === 'status' ? 20 : 200)))
      if (op === 'kill' || op === 'kill9') {
        const sig = op === 'kill' ? 'TERM' : 'KILL'
        const probe = await runScript(current, identityProbeScript([job]), 60000, { label: 'job verify' })
        const state = parseIdentityProbe(probe.out)[job.id] || 'dead'
        if (!canTerminate(state)) {
          if (state === 'dead') {
            const latest = loadJobs()
            if (latest[id]) { latest[id].stoppedAt = new Date().toISOString(); saveJobs(latest) }
            return 'job ' + id + ' 进程已不在（无需终止）'
          }
          const why = state === 'unverified'
            ? '记录缺少启动指纹（旧记录），无法验证 pid 归属'
            : state === 'mismatch'
              ? 'pid 归属不一致（可能已被复用或主机重启）'
              : '当前状态 ' + state
          return 'job ' + id + ' 拒绝终止：' + why + '；不会对未验证的 pid 发信号。'
        }
        const result = await runScript(current, killScript(job, sig), 60000, { label: 'job kill ' + id })
        if (/__DSH_STOPPED__|__DSH_DEAD__/.test(result.out)) {
          const latest = loadJobs()
          if (latest[id]) { latest[id].stoppedAt = new Date().toISOString(); saveJobs(latest) }
          runs.update(id, { state: 'stopped', stoppedAt: new Date().toISOString() })
          return 'job ' + id + ' 已结束（pid=' + job.pid + '，SIG' + sig + '，归属已验证）'
        }
        if (/__DSH_UNVERIFIED__/.test(result.out)) return 'job ' + id + ' 拒绝终止：发信号前复核归属失败，未发信号。'
        return 'job ' + id + ' 还在运行（pid=' + job.pid + '）；可以试 op:"kill9" 强杀\n' + format(result, 'kill')
      }
      const probe = await runScript(current, identityProbeScript([job]), 60000, { label: 'job status probe' })
      const state = parseIdentityProbe(probe.out)[job.id] || 'dead'
      const script = [
        'if [ -f ' + q(job.log) + ' ]; then echo "__DSH_LOG__$(wc -c < ' + q(job.log) + ')"; else echo __DSH_LOG__0; fi',
        'tail -n ' + n + ' ' + q(job.log) + ' 2>/dev/null',
      ].join('\n')
      const result = await runScript(current, script + '\n', 60000, { label: 'job logs ' + id })
      const sizeMatch = /__DSH_LOG__(\d+)/.exec(result.out)
      const tail = result.out.split('\n').filter((line) => !/^__DSH_LOG__\d+$/.test(line.trim())).join('\n').replace(/^\n+/, '')
      const stateText = state === 'alive'
        ? '运行中（归属已验证）'
        : state === 'dead'
          ? '已结束'
          : state === 'mismatch'
            ? 'pid 归属不一致'
            : 'unverified（旧记录，无法验证归属）'
      const head = [
        'job ' + job.id + ' (' + stateText + ')',
        'host    : ' + job.host,
        'pid     : ' + job.pid,
        'log     : ' + job.log + ' (' + (sizeMatch ? sizeMatch[1] : '0') + ' 字节)',
        'started : ' + job.startedAt,
        'command : ' + redactSecrets(String(job.command || '')).split('\n')[0].slice(0, 160),
      ]
      return head.join('\n') + '\n--- 日志尾 ---\n' + clip(tail, PREVIEW_OUT)
    },
  })

  register(ctx, {
    name: 'server_build',
    description: '在服务器 remoteProject 目录跑构建（默认 Gradle 任务取配置 buildTask，或使用自定义 buildCmd）。长构建按规范下发：background:true，完成时调用可配置通知钩子（如已配置 HARNESS_NOTIFY_CMD / notifyCommand），下发完本端这一轮就结束。前台模式返回日志尾部与产物列表，exit 是构建本身的退出码；前台不支持 notify。',
    parameters: {
      task: { type: 'string', description: '构建任务名（如 Gradle task），默认取配置 buildTask' },
      timeoutMs: { type: 'number', description: '超时毫秒，默认 900000' },
      background: { type: 'boolean', description: '后台构建，立刻返回 jobId；完成调用通知钩子，本端不监听' },
      notify: { type: 'boolean', description: '完成后调用通知钩子（notifyCommand），仅 background 生效；background 时默认开，前台传 true 会报错' },
    },
    async execute(args) {
      const current = loadConfig()
      const task = String((args && args.task) || current.buildTask || DEFAULTS.buildTask)
      if (!/^[:A-Za-z0-9_.-]{1,200}$/.test(task)) throw new Error('非法构建任务：' + task)
      const background = Boolean(args && args.background)
      const notifyOn = Boolean(args && (args.notify === true || (background && args.notify !== false)))
      if (args && args.notify === true && !background) {
        throw new Error('notify 只对 background 生效：前台调用当场就有结果，再发通知是重复。去掉 notify，或改用 background:true。')
      }
      const runId = newRunId('build')
      const ws = await acquireGovernedWorkspace(current, {
        profile: 'implement', cwd: current.remoteProject, base: '', task: '', runId, agent: 'build',
      })
      const meta = {
        agent: 'build', profile: 'implement', layer: 'build', model: 'build',
        provider: '', seat: null, seatLabel: '无席位（构建）',
        sandbox: 'build（workspace lease）', verificationKind: 'executed',
        isolated: false, privileged: false, workspace: ws.workspace, leaseHash: ws.leaseHash,
      }
      const cleanup = governedCleanupLines({ workspace: ws.workspace, runId, worktree: ws.worktree, leaseHash: ws.leaseHash, leaseDir: ws.leaseDir })
      const sdkEnv = current.sdk ? 'ANDROID_SDK_ROOT=' + q(current.sdk) + ' ANDROID_HOME=' + q(current.sdk) + ' ' : ''
      const buildExec = current.buildCmd
        ? current.buildCmd.replace(/__TASK__/g, q(task))
        : sdkEnv + q(current.gradle || 'gradle') + ' ' + q(task)
      const artifactGlob = current.buildArtifactGlob || DEFAULTS.buildArtifactGlob
      if (background) {
        const { logFile } = agentPaths('build')
        const lines = [
          'set -u',
          'cwd=$(pwd)',
          'cd ' + q(current.remoteProject) + ' || { echo "server_build: 项目目录不存在" >&2; exit 2; }',
          buildExec + ' > ' + q(logFile) + ' 2>&1',
          'rc=$?',
          'artifact=$(ls -1t ' + artifactGlob + ' 2>/dev/null | head -1)',
          'size=$(du -h "$artifact" 2>/dev/null | cut -f1)',
          'sha=$(sha256sum "$artifact" 2>/dev/null | cut -c1-16)',
          ...(notifyOn
            ? notifyTail({
                command: current.notifyCommand,
                titleFmt: '构建%s',
                titleArgs: ['"$st"'],
                bodyFmt: '任务 %s\n退出码：%s\n产物：%s（%s）\nsha256：%s…\n日志：%s',
                bodyArgs: [q(task), '"$rc"', '"${artifact:-无}"', '"${size:-?}"', '"${sha:-?}"', q(logFile)],
              })
            : []),
          ...cleanup,
          'echo "__DSH_BUILD_RC__$rc"',
          'echo "artifact=${artifact:-}"',
          'echo "log=' + logFile + '"',
          'exit "$rc"',
        ]
        log('build ' + task + ' [bg]')
        const job = await startBackground(current, lines.join('\n') + '\n', '', meta, runId)
        if (!/background job=/.test(job)) {
          await rollbackGovernedWorkspace(current, { workspace: ws.workspace, runId, worktree: ws.worktree, leaseHash: ws.leaseHash, leaseDir: ws.leaseDir })
        }
        return job +
          '\n' + routeLines(meta).join('\n') +
          '\nnotify : ' + (notifyOn ? (current.notifyCommand ? 'enabled' : 'unconfigured（未设置 notifyCommand）') : 'off（只写日志）') +
          '\nlog    : ' + logFile
      }
      const timeout = Math.min(1800000, Math.max(10000, Number(args && args.timeoutMs) || 900000))
      const script = [
        'cd ' + q(current.remoteProject) + ' || { echo "server_build: 项目目录不存在" >&2; exit 2; }',
        buildExec + ' 2>&1',
        'rc=$?',
        ...cleanup,
        'echo __DSH_BUILD_EXIT__$rc',
        'ls -lh ' + artifactGlob + ' 2>/dev/null | tail -n 6',
      ].join('\n')
      log('build ' + task)
      const result = await sshRun(current, script, timeout, { runId, label: 'build ' + task, meta })
      const found = /__DSH_BUILD_EXIT__(\d+)/.exec(result.out)
      result.out = result.out.replace(/__DSH_BUILD_EXIT__\d+\n?/g, '')
      if (found) {
        result.code = Number(found[1])
        result.ok = result.code === 0 && !result.killed
      }
      return format(result, 'build') + (found ? '\nbuild_exit=' + found[1] : '') +
        '\n' + routeLines(meta).join('\n')
    },
  })

  register(ctx, {
    name: 'server_codex',
    description: '在服务器上调用 Codex CLI 包装器（非交互；包装器由使用者自备，通过 AGENT_CODEX_*_CMD 或 config.codexWrappers 配置）。受治理调用必须显式传 profile（review/plan/verify/implement/privileged）或兼容 layer（review/test/exec）以及显式 cwd。review=评审席位只读（唯一投票路由）；plan=只读静态分析（可走 relay）；verify=写入 + 一次性 git worktree（需 base）；implement=中转写入 + workspace lease；privileged 需 authorize:"privileged"。长任务用 background:true，完成调用可配置通知钩子。',
    parameters: {
      prompt: { type: 'string', required: true, description: '任务描述，原样交给 codex 包装器（不需要转义；上限约 128KB）' },
      profile: { type: 'string', enum: ['review', 'plan', 'verify', 'implement', 'privileged'], description: '执行 profile；与 layer 二选一（同时传必须匹配）' },
      layer: { type: 'string', enum: ['exec', 'review', 'test'], description: '兼容旧路由：review->review；test->verify；exec+只读->plan；exec->implement' },
      cwd: { type: 'string', required: true, description: '必填：任务/工作区目录（显式，不再默认 remoteProject）' },
      base: { type: 'string', description: 'profile=verify 必填：git 仓库路径，用于创建一次性 worktree' },
      authorize: { type: 'string', enum: ['privileged'], description: '仅 profile=privileged 需要：显式的单独授权标记' },
      task: { type: 'string', description: '可选：多 harness 任务 id；日志落 <HARNESS_BASE>/<task>/logs 并自动追加 ledger' },
      sandbox: { type: 'string', enum: ['read-only', 'workspace-write', 'danger-full-access'], description: '兼容参数，必须与 profile 匹配；不能用来提权' },
      timeoutMs: { type: 'number', description: '超时毫秒，默认 600000，最大 3600000（background 下不生效）' },
      background: { type: 'boolean', description: '后台跑，立刻返回 jobId；用 server_job 看日志（最终回答在 __DSH_FINAL__ 标记后）' },
      notify: { type: 'boolean', description: '完成后调用通知钩子（notifyCommand），仅 background 生效；background 时默认开，前台传 true 会报错' },
    },
    async execute(args) {
      const current = loadConfig()
      const prompt = String((args && args.prompt) || '')
      if (!prompt.trim()) throw new Error('server_codex 需要 prompt')
      if (Buffer.byteLength(prompt) > 128 * 1024) throw new Error('prompt 过长（上限 128KB）；把细节写进远端文件，让 agent 自己去读')
      const rawCwd = String((args && args.cwd) || '')
      const cwd = rawCwd ? resolveRemote(current, rawCwd) : ''
      const route = resolveCodexProfile({
        profile: String((args && args.profile) || ''),
        layer: String((args && args.layer) || ''),
        sandbox: String((args && args.sandbox) || ''),
        authorize: String((args && args.authorize) || ''),
        base: String((args && args.base) || ''),
        cwd,
        overrides: {
          wrappers: current.codexWrappers,
          models: current.codexModels,
          providers: current.codexProviders,
        },
      })
      const task = String((args && args.task) || '').trim()
      const logBase = agentLogBase(task, { harnessBase: current.harnessBase })
      const runId = newRunId('run')
      const ws = await acquireGovernedWorkspace(current, {
        profile: route.profile, cwd, base: route.base, task, runId, agent: 'codex',
      })
      const effectiveCwd = ws.workspace
      const { outFile, logFile } = agentPaths('codex', logBase)
      const flags = ['exec']
      if (route.layer === 'exec') flags.push('--sandbox', route.sandbox)
      flags.push('--skip-git-repo-check', '-C', q(effectiveCwd), '-o', '__OUT__', '--', '__PROMPT__')
      const envPrefix = route.privileged ? 'CODEX_PRIVILEGED_AUTH=1 ' : ''
      const command = envPrefix + route.wrapper + ' ' + flags.join(' ') + ' > __LOG__ 2>&1'
      const notifyOn = Boolean(args && (args.notify === true || (args.background && args.notify !== false)))
      if (args && args.notify === true && !args.background) {
        throw new Error('notify 只对 background 生效：前台调用当场就有结果，再发通知是重复。去掉 notify，或改用 background:true。')
      }
      const cleanup = governedCleanupLines({ workspace: effectiveCwd, runId, worktree: ws.worktree, leaseHash: ws.leaseHash, leaseDir: ws.leaseDir })
      const script = buildAgentScript({
        cwd: effectiveCwd, prompt, command, outFile, logFile,
        ledger: agentLedgerLine(task, 'codex', route.profile, '', { harnessTaskCmd: current.harnessTaskCmd }),
        classify: route.layer === 'review' || route.layer === 'test',
        proxyUrl: current.proxyUrl,
        notify: notifyOn ? { command: current.notifyCommand, bodyFmt: 'codex ' + route.profile + ' (' + route.layer + ') 结束：exit=%s\ncwd=%s\n产物=%s\n日志=%s' } : null,
        cleanup,
      })
      const meta = {
        agent: 'codex', profile: route.profile, layer: route.layer, model: route.model,
        provider: route.provider, seat: route.seat, seatLabel: route.seatLabel,
        sandbox: route.sandbox, verificationKind: route.verificationKind,
        isolated: route.isolated, privileged: route.privileged,
        workspace: effectiveCwd, leaseHash: ws.leaseHash,
      }
      const routeText = routeLines(meta).join('\n')
      log('codex ' + route.profile + '/' + route.layer + ' cwd=' + effectiveCwd + (args && args.background ? ' [bg]' : ''))
      if (args && args.background) {
        const job = await startBackground(current, script, '', meta, runId)
        if (!/background job=/.test(job)) {
          await rollbackGovernedWorkspace(current, { workspace: effectiveCwd, runId, worktree: ws.worktree, leaseHash: ws.leaseHash, leaseDir: ws.leaseDir })
        }
        return job +
          '\n' + routeText +
          '\nnotify : ' + (notifyOn ? (current.notifyCommand ? 'enabled' : 'unconfigured') : 'off') +
          '\ntask   : ' + (task || '(none)') +
          '\nfinal  : ' + logFile + ' 的 __DSH_FINAL__ 之后' +
          '\noutput : ' + outFile
      }
      const timeout = Math.min(3600000, Math.max(10000, Number(args && args.timeoutMs) || 600000))
      let result
      try {
        result = await sshRun(current, script, timeout, { runId, kind: 'agent', label: 'codex ' + route.profile, meta })
      } catch (e) {
        await rollbackGovernedWorkspace(current, { workspace: effectiveCwd, runId, worktree: ws.worktree, leaseHash: ws.leaseHash, leaseDir: ws.leaseDir })
        throw e
      }
      return formatAgent(result, {
        title: 'server_codex',
        agent: route.profile + ' · ' + route.layer + ' · ' + route.seatLabel,
        cwd: effectiveCwd,
        routeLines: routeLines(meta),
      })
    },
  })

  register(ctx, {
    name: 'server_dsh',
    description: '在服务器上调用 DeepSeek Harness CLI（默认 dsh --profile headless，可用 AGENT_DSH_CMD / config.dshCmd 配置）跑一次问答，是 council 的 DSH 席位/服务器侧独立问答与评审；本机 DSH 是用户交互终端和主持席，不用它替代本机。答完退出，答案走 stdout、诊断走 stderr。可带 sessionId 续跑。长任务用 background:true，完成调用可配置通知钩子，本端不监听。',
    parameters: {
      prompt: { type: 'string', required: true, description: '任务描述，原样交给 dsh headless（不需要转义）' },
      cwd: { type: 'string', required: true, description: '必填：任务/工作区目录（显式，不再默认 remoteProject）' },
      sessionId: { type: 'string', description: '续跑已有 session（dsh --session-id <id>，未知 id 会报错）' },
      task: { type: 'string', description: '可选：多 harness 任务 id；日志落 <HARNESS_BASE>/<task>/logs 并自动追加 ledger' },
      json: { type: 'boolean', description: '输出 JSON 事件流而不是最终消息（调试用）' },
      timeoutMs: { type: 'number', description: '超时毫秒，默认 600000，最大 3600000（background 下不生效）' },
      background: { type: 'boolean', description: '后台跑，立刻返回 jobId；用 server_job 看日志' },
      notify: { type: 'boolean', description: '完成后调用通知钩子（notifyCommand），仅 background 生效；background 时默认开，前台传 true 会报错' },
    },
    async execute(args) {
      const current = loadConfig()
      const prompt = String((args && args.prompt) || '')
      if (!prompt.trim()) throw new Error('server_dsh 需要 prompt')
      if (Buffer.byteLength(prompt) > 128 * 1024) throw new Error('prompt 过长（上限 128KB）；把细节写进远端文件，让 dsh 自己去读')
      const rawCwd = String((args && args.cwd) || '')
      if (!rawCwd.trim()) throw new Error('server_dsh 需要显式 cwd（任务/工作区目录）；不再默认 remoteProject')
      const cwd = resolveRemote(current, rawCwd)
      const sessionId = String((args && args.sessionId) || '')
      if (sessionId && !/^[A-Za-z0-9._:-]{1,200}$/.test(sessionId)) throw new Error('非法 sessionId：' + sessionId)
      const task = String((args && args.task) || '').trim()
      const logBase = agentLogBase(task, { harnessBase: current.harnessBase })
      const { outFile, logFile } = agentPaths('dsh', logBase)
      const flags = ['--profile', 'headless']
      if (sessionId) flags.push('--session-id', q(sessionId))
      if (args && args.json) flags.push('--json')
      flags.push('--', '__PROMPT__')
      const dshCmd = String(current.dshCmd || 'dsh').trim()
      const command = dshCmd + ' ' + flags.join(' ') + ' > __OUT__ 2> __LOG__'
      const notifyOn = Boolean(args && (args.notify === true || (args.background && args.notify !== false)))
      if (args && args.notify === true && !args.background) {
        throw new Error('notify 只对 background 生效：前台调用当场就有结果，再发通知是重复。去掉 notify，或改用 background:true。')
      }
      const runId = newRunId('run')
      const meta = {
        agent: 'dsh', profile: 'headless', layer: 'dsh-headless', model: 'server-dsh',
        provider: '', seat: 'dsh', seatLabel: 'DSH（1 票，headless）',
        sandbox: 'trusted-headless（无沙箱）', verificationKind: 'delegated',
        isolated: false, privileged: false, workspace: cwd, leaseHash: '',
      }
      const script = buildAgentScript({
        cwd, prompt, command, outFile, logFile,
        ledger: agentLedgerLine(task, 'dsh', sessionId ? 'resume' : 'headless', '', { harnessTaskCmd: current.harnessTaskCmd }),
        notify: notifyOn ? { command: current.notifyCommand, bodyFmt: 'dsh headless 结束：exit=%s\ncwd=%s\n产物=%s\n日志=%s' } : null,
      })
      log('dsh headless cwd=' + cwd + (args && args.background ? ' [bg]' : ''))
      if (args && args.background) {
        const job = await startBackground(current, script, '', meta, runId)
        return job +
          '\n' + routeLines(meta).join('\n') +
          '\nnotify : ' + (notifyOn ? (current.notifyCommand ? 'enabled' : 'unconfigured') : 'off') +
          '\ntask   : ' + (task || '(none)') +
          '\nfinal  : ' + logFile + ' 的 __DSH_FINAL__ 之后' +
          '\noutput : ' + outFile
      }
      const timeout = Math.min(3600000, Math.max(10000, Number(args && args.timeoutMs) || 600000))
      const result = await sshRun(current, script, timeout, { runId, kind: 'agent', label: 'dsh headless', meta })
      return formatAgent(result, {
        title: 'server_dsh',
        agent: 'headless · 服务器端 DSH（答案 stdout / 诊断 stderr）',
        cwd,
        routeLines: routeLines(meta),
      })
    },
  })

  register(ctx, {
    name: 'server_claude',
    description: '在服务器上调用 Claude Code 包装器（非交互；包装器由使用者自备，通过 AGENT_CLAUDE_CMD 或 config.claudeWrapper 配置），是 council 的 Claude 席位。受治理调用必须显式传 profile（review/plan/verify/implement/privileged）或兼容 mode（plan/write）以及显式 cwd。review/plan=只读静态分析（建议 plan 模式禁用 Bash）；verify=写入 + 一次性 git worktree（需 base）；implement=写入 + workspace lease；privileged 需 authorize:"privileged"。可用 sessionId 续跑。长任务用 background:true，完成调用可配置通知钩子。',
    parameters: {
      prompt: { type: 'string', required: true, description: '任务描述，原样交给 Claude 包装器（不需要转义；上限约 128KB）' },
      profile: { type: 'string', enum: ['review', 'plan', 'verify', 'implement', 'privileged'], description: '执行 profile；与 mode 二选一（同时传必须匹配）' },
      mode: { type: 'string', enum: ['plan', 'write'], description: '兼容旧路由：plan->plan；write->implement' },
      cwd: { type: 'string', required: true, description: '必填：任务/工作区目录（显式，不再默认 remoteProject）' },
      base: { type: 'string', description: 'profile=verify 必填：git 仓库路径，用于创建一次性 worktree' },
      authorize: { type: 'string', enum: ['privileged'], description: '仅 profile=privileged 需要：显式的单独授权标记' },
      sessionId: { type: 'string', description: '续跑已有 Claude session（UUID）；不传则新建，返回里带新 session id' },
      task: { type: 'string', description: '可选：多 harness 任务 id；日志落 <HARNESS_BASE>/<task>/logs 并自动追加 ledger' },
      timeoutMs: { type: 'number', description: '超时毫秒，默认 600000，最大 3600000（background 下不生效）' },
      background: { type: 'boolean', description: '后台跑，立刻返回 jobId；用 server_job 看日志' },
      notify: { type: 'boolean', description: '完成后调用通知钩子（notifyCommand），仅 background 生效；background 时默认开，前台传 true 会报错' },
    },
    async execute(args) {
      const current = loadConfig()
      const prompt = String((args && args.prompt) || '')
      if (!prompt.trim()) throw new Error('server_claude 需要 prompt')
      if (Buffer.byteLength(prompt) > 128 * 1024) throw new Error('prompt 过长（上限 128KB）；把细节写进远端文件，让 claude 自己去读')
      const rawCwd = String((args && args.cwd) || '')
      const cwd = rawCwd ? resolveRemote(current, rawCwd) : ''
      const route = resolveClaudeProfile({
        profile: String((args && args.profile) || ''),
        mode: String((args && args.mode) || ''),
        authorize: String((args && args.authorize) || ''),
        base: String((args && args.base) || ''),
        cwd,
        overrides: {
          wrapper: current.claudeWrapper,
          model: current.claudeModel,
          provider: current.claudeProvider,
        },
      })
      const resume = String((args && args.sessionId) || '').trim()
      if (resume && !/^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(resume)) {
        throw new Error('非法 sessionId：需要 Claude 的 UUID')
      }
      const sessionId = resume || randomUUID()
      const task = String((args && args.task) || '').trim()
      const logBase = agentLogBase(task, { harnessBase: current.harnessBase })
      const runId = newRunId('run')
      const ws = await acquireGovernedWorkspace(current, {
        profile: route.profile, cwd, base: route.base, task, runId, agent: 'claude',
      })
      const effectiveCwd = ws.workspace
      const { outFile, logFile } = agentPaths('claude', logBase)
      const sessionFlags = resume ? ['--resume', q(sessionId)] : ['--session-id', q(sessionId)]
      const command = route.wrapper + ' ' + route.mode + ' ' + sessionFlags.join(' ') + ' -- __PROMPT__ > __OUT__ 2> __LOG__'
      const notifyOn = Boolean(args && (args.notify === true || (args.background && args.notify !== false)))
      if (args && args.notify === true && !args.background) {
        throw new Error('notify 只对 background 生效：前台调用当场就有结果，再发通知是重复。去掉 notify，或改用 background:true。')
      }
      const cleanup = governedCleanupLines({ workspace: effectiveCwd, runId, worktree: ws.worktree, leaseHash: ws.leaseHash, leaseDir: ws.leaseDir })
      const script = buildAgentScript({
        cwd: effectiveCwd, prompt, command, outFile, logFile,
        ledger: agentLedgerLine(task, 'claude', route.profile, 'session=' + sessionId, { harnessTaskCmd: current.harnessTaskCmd }),
        notify: notifyOn ? { command: current.notifyCommand, bodyFmt: 'claude ' + route.profile + ' (' + route.mode + ') 结束：exit=%s\ncwd=%s\n产物=%s\n日志=%s' } : null,
        cleanup,
      })
      const meta = {
        agent: 'claude', profile: route.profile, layer: route.mode, model: route.model,
        provider: route.provider, seat: route.seat, seatLabel: route.seatLabel,
        sandbox: route.sandbox, verificationKind: route.verificationKind,
        isolated: route.isolated, privileged: route.privileged,
        workspace: effectiveCwd, leaseHash: ws.leaseHash,
      }
      const routeText = routeLines(meta).join('\n')
      log('claude ' + route.profile + '/' + route.mode + ' cwd=' + effectiveCwd + ' session=' + sessionId + (args && args.background ? ' [bg]' : ''))
      if (args && args.background) {
        const job = await startBackground(current, script, '', meta, runId)
        if (!/background job=/.test(job)) {
          await rollbackGovernedWorkspace(current, { workspace: effectiveCwd, runId, worktree: ws.worktree, leaseHash: ws.leaseHash, leaseDir: ws.leaseDir })
        }
        return job +
          '\n' + routeText +
          '\nnotify : ' + (notifyOn ? (current.notifyCommand ? 'enabled' : 'unconfigured') : 'off') +
          '\ntask   : ' + (task || '(none)') +
          '\nsession: ' + sessionId + (resume ? '（续跑）' : '（新建）') +
          '\nfinal  : ' + logFile + ' 的 __DSH_FINAL__ 之后' +
          '\noutput : ' + outFile
      }
      const timeout = Math.min(3600000, Math.max(10000, Number(args && args.timeoutMs) || 600000))
      let result
      try {
        result = await sshRun(current, script, timeout, { runId, kind: 'agent', label: 'claude ' + route.profile, meta })
      } catch (e) {
        await rollbackGovernedWorkspace(current, { workspace: effectiveCwd, runId, worktree: ws.worktree, leaseHash: ws.leaseHash, leaseDir: ws.leaseDir })
        throw e
      }
      return formatAgent(result, {
        title: 'server_claude',
        agent: route.profile + ' · ' + route.mode + ' · ' + route.seatLabel,
        cwd: effectiveCwd,
        routeLines: routeLines(meta),
      }) +
        '\nsession: ' + sessionId + (resume ? '（续跑）' : '（新建，可传 sessionId 续跑）')
    },
  })

  register(ctx, {
    name: 'server_harness',
    description: '多 harness 协同的任务目录与账本（/root/multi-harness/<task>/）：new 建任务（brief 模板、results/logs、ledger）；status/list 查看；ledger 追加一条调度记录。council 三方评议目录在 /root/multi-harness/council/（提案/表决/tally 用 server_exec 调 council.py）；任务 id 只允许字母数字 . _ -。',
    parameters: {
      action: { type: 'string', enum: ['new', 'status', 'list', 'ledger'], required: true, description: 'new 建任务；status 看任务或列全部；list 列全部；ledger 追加记录' },
      task: { type: 'string', description: '任务 id；new/ledger 必填' },
      project: { type: 'string', description: 'new 时记录的项目目录（可选）' },
      harness: { type: 'string', description: 'ledger：harness 名（codex/claude/dsh）' },
      role: { type: 'string', description: 'ledger：角色（exec/review/test/plan/write/headless…）' },
      exit: { type: 'number', description: 'ledger：退出码' },
      log: { type: 'string', description: 'ledger：日志路径' },
      note: { type: 'string', description: 'ledger：备注' },
    },
    async execute(args) {
      const current = loadConfig()
      const action = String((args && args.action) || '')
      if (!['new', 'status', 'list', 'ledger'].includes(action)) throw new Error('未知 action：' + action)
      const task = String((args && args.task) || '').trim()
      if ((action === 'new' || action === 'ledger') && !task) throw new Error('server_harness ' + action + ' 需要 task')
      if (task && !TASK_ID_RE.test(task)) throw new Error('非法 task id：' + task)
      const cmd = String(current.harnessTaskCmd || DEFAULT_HARNESS_TASK_CMD).trim()
      const parts = [cmd, q(action)]
      if (action === 'status' && task) parts.push(q(task))
      if (action === 'new') {
        parts.push(q(task))
        if (args && args.project) parts.push(q(String(args.project)))
      }
      if (action === 'ledger') {
        const harness = String((args && args.harness) || '').trim()
        const role = String((args && args.role) || '').trim()
        if (!harness || !role) throw new Error('server_harness ledger 需要 harness 和 role')
        parts.push(
          q(task), q(harness), q(role),
          q(args && args.exit !== undefined && args.exit !== null ? String(args.exit) : ''),
          q(String((args && args.log) || '')),
          q(String((args && args.note) || '')),
        )
      }
      const result = await sshRun(current, parts.join(' ') + '\n', 30000, { label: 'server_harness ' + action })
      return format(result, 'server_harness ' + action)
    },
  })

  register(ctx, {
    name: 'server_put',
    description: '上传本地文件或目录到服务器（scp -r）；remote 可写绝对路径或相对 remoteProject 的路径。默认自动建父目录，上传后会校验文件真的落地，没落地就报错而不是假成功。',
    parameters: {
      local: { type: 'string', required: true, description: '本机路径' },
      remote: { type: 'string', required: true, description: '服务器目标路径（绝对，或相对 remoteProject）' },
      timeoutMs: { type: 'number', description: '超时毫秒，默认 1800000' },
      mkdirs: { type: 'boolean', description: '自动创建远端父目录，默认 true' },
    },
    async execute(args) {
      const current = loadConfig()
      const local = String((args && args.local) || '')
      const rawRemote = String((args && args.remote) || '')
      if (!local || !rawRemote) throw new Error('server_put 需要 local 和 remote')
      if (!fs.existsSync(local)) throw new Error('本机路径不存在：' + local)
      const remote = resolveRemote(current, rawRemote)
      const timeout = Math.min(3600000, Math.max(10000, Number(args && args.timeoutMs) || 1800000))
      const endsSlash = /\/$/.test(remote)
      const parent = endsSlash ? remote.replace(/\/+$/, '') : path.posix.dirname(remote)
      const mkdirs = !args || args.mkdirs !== false
      if (mkdirs && parent && parent !== '.' && parent !== '/') {
        const mk = await runScript(current, 'mkdir -p ' + q(parent) + '\n', 120000, { label: 'put mkdir ' + parent })
        if (mk.code !== 0) return 'upload exit=' + mk.code + '\n（创建远端目录失败：' + parent + '）\n' + clip(mk.err, 2000)
      }
      let result
      try {
        const done = await exec('scp', [...scpBase(current), local, current.user + '@' + current.host + ':' + remote], {
          timeout, maxBuffer: 16 * 1024 * 1024, encoding: 'utf8',
        })
        result = { code: 0, text: (done.stdout || '') + (done.stderr || '') }
      } catch (error) {
        result = { code: typeof error.code === 'number' ? error.code : 1, text: String((error && error.stdout) || '') + String((error && error.stderr) || (error && error.message) || '') }
      }
      if (result.code !== 0) {
        return 'upload exit=' + result.code + '\n' + clip(result.text, 4000)
      }
      const base = path.posix.basename(local)
      const verifyScript = [
        'r=' + q(remote),
        'b=' + q(base),
        'if [ -d "$r" ]; then t="$r/$b"; else t="$r"; fi',
        '[ -e "$t" ] || t="$r"',
        'if [ ! -e "$t" ]; then echo __DSH_MISSING__; exit 4; fi',
        'printf \'__DSH_TARGET__%s\\n\' "$t"',
        'printf \'__DSH_ABS__%s\\n\' "$(readlink -f "$t" 2>/dev/null || echo "$t")"',
        'ls -ld "$t" | awk \'{ print $5, $9 }\'',
      ].join('\n')
      const check = await runScript(current, verifyScript + '\n', 60000, { label: 'put verify ' + remote })
      const target = /__DSH_TARGET__(.+)/.exec(check.out)
      const abs = /__DSH_ABS__(.+)/.exec(check.out)
      if (!target) {
        return 'upload exit=4\n（scp 返回成功但目标没落地：' + remote + '）\n' + clip(result.text + '\n' + check.out + '\n' + check.err, 4000)
      }
      const sizeLine = check.out.split('\n').filter((line) => /^\d+\s/.test(line.trim()))[0] || ''
      const extra = []
      if (abs) extra.push('落地：' + abs[1].trim())
      if (sizeLine) extra.push('权限/大小：' + sizeLine.trim())
      try {
        const st = fs.statSync(local)
        const remoteSize = Number((sizeLine.trim().split(/\s+/)[0] || 'NaN'))
        if (!st.isDirectory() && Number.isFinite(remoteSize) && remoteSize !== st.size) {
          extra.push('注意：本地 ' + st.size + ' 字节，远端 ' + remoteSize + ' 字节，大小不一致')
        }
      } catch (e) { /* 忽略 */ }
      return 'upload exit=0' + (result.text.trim() ? '\n' + clip(result.text, 2000) : '') + (extra.length ? '\n' + extra.join('\n') : '')
    },
  })

  register(ctx, {
    name: 'server_get',
    description: '从服务器下载文件或目录到本机（scp -r）；remote 可写绝对路径或相对 remoteProject 的路径，local 写本机绝对路径。下载后会校验本地真的落地。',
    parameters: {
      remote: { type: 'string', required: true, description: '服务器源路径（绝对，或相对 remoteProject）' },
      local: { type: 'string', required: true, description: '本机目标路径' },
      timeoutMs: { type: 'number', description: '超时毫秒，默认 1800000' },
      mkdirs: { type: 'boolean', description: '自动创建本机父目录，默认 true' },
    },
    async execute(args) {
      const current = loadConfig()
      const rawRemote = String((args && args.remote) || '')
      const local = String((args && args.local) || '')
      if (!rawRemote || !local) throw new Error('server_get 需要 remote 和 local')
      const remote = resolveRemote(current, rawRemote)
      const timeout = Math.min(3600000, Math.max(10000, Number(args && args.timeoutMs) || 1800000))
      const target = /\/$/.test(local) ? path.join(local, path.posix.basename(remote.replace(/\/+$/, ''))) : local
      if (!args || args.mkdirs !== false) {
        try { fs.mkdirSync(path.dirname(target), { recursive: true }) } catch (e) { /* 交给 scp 报错 */ }
      }
      let result
      try {
        const done = await exec('scp', [...scpBase(current), current.user + '@' + current.host + ':' + remote, local], {
          timeout, maxBuffer: 16 * 1024 * 1024, encoding: 'utf8',
        })
        result = { code: 0, text: (done.stdout || '') + (done.stderr || '') }
      } catch (error) {
        result = { code: typeof error.code === 'number' ? error.code : 1, text: String((error && error.stdout) || '') + String((error && error.stderr) || (error && error.message) || '') }
      }
      if (result.code !== 0) return 'download exit=' + result.code + '\n' + clip(result.text, 4000)
      const looksLikeDir = fs.existsSync(target) && fs.statSync(target).isDirectory()
      const extra = []
      if (!fs.existsSync(target)) {
        return 'download exit=4\n（scp 返回成功但本地没落地：' + target + '）\n' + clip(result.text, 2000)
      }
      try {
        const st = fs.statSync(target)
        extra.push('落地：' + target + '（' + (st.isDirectory() ? '目录' : st.size + ' 字节') + '）')
      } catch (e) { /* 忽略 */ }
      return 'download exit=0' + (result.text.trim() ? '\n' + clip(result.text, 2000) : '') + (extra.length ? '\n' + extra.join('\n') : '')
    },
  })

  register(ctx, {
    name: 'server_read',
    description: '直接读远端文件（带行号），省掉「下载 → 改 → 上传」的来回。offset/limit 是行。',
    parameters: {
      path: { type: 'string', required: true, description: '远端文件路径，可相对 remoteProject' },
      offset: { type: 'number', description: '起始行，默认 1' },
      limit: { type: 'number', description: '最多几行，默认 2000，最大 5000' },
    },
    async execute(args) {
      const current = loadConfig()
      const target = resolveRemote(current, String((args && args.path) || ''))
      if (!target) throw new Error('server_read 需要 path')
      const offset = Math.max(1, Number(args && args.offset) || 1)
      const limit = Math.min(5000, Math.max(1, Number(args && args.limit) || 2000))
      const end = offset + limit - 1
      const script = [
        'f=' + q(target),
        '[ -f "$f" ] || { echo "server_read: 不是普通文件" >&2; exit 4; }',
        'printf \'__DSH_TOTAL__%s\\n\' "$(wc -l < "$f")"',
        'awk -v s=' + offset + ' -v e=' + end + ' \'NR>=s && NR<=e { printf "%d\\t%s\\n", NR, $0 }\' "$f"',
      ].join('\n')
      const result = await runScript(current, script + '\n', 60000)
      if (result.code === 4) throw new Error('server_read 失败：' + target + ' 不存在或不是普通文件')
      if (result.code !== 0) throw new Error('server_read 失败：' + target + '\n' + clip(result.err, 2000))
      const totalMatch = /__DSH_TOTAL__(\d+)/.exec(result.out)
      const body = result.out.replace(/__DSH_TOTAL__\d+\n?/, '')
      const total = totalMatch ? Number(totalMatch[1]) : 0
      const header = 'server_read ' + target + ' total=' + total + ' 行，显示 ' + offset + '-' + Math.min(end, total)
      return header + '\n' + body
    },
  })

  register(ctx, {
    name: 'server_write',
    description: '直接写远端文件（原子写：临时文件 + mv）。内容走 base64，不需要转义；默认自动建父目录。',
    parameters: {
      path: { type: 'string', required: true, description: '远端文件路径，可相对 remoteProject' },
      content: { type: 'string', required: true, description: '完整文件内容（UTF-8）' },
      mkdirs: { type: 'boolean', description: '自动创建父目录，默认 true' },
      mode: { type: 'string', description: '权限，例如 600 / 644 / 0755（可选）' },
    },
    async execute(args) {
      const current = loadConfig()
      const target = resolveRemote(current, String((args && args.path) || ''))
      if (!target) throw new Error('server_write 需要 path')
      const content = String((args && args.content) != null ? args.content : '')
      log('write ' + target + ' bytes=' + Buffer.byteLength(content))
      const done = await remoteWrite(current, target, content, { mkdirs: !args || args.mkdirs !== false, mode: args && args.mode })
      const note = done.bytes === done.expected ? '' : '\n注意：写入 ' + done.bytes + ' 字节，预期 ' + done.expected + ' 字节'
      const linkNote = done.path !== target ? '\n（目标是指向 ' + done.path + ' 的软链，已写到真实文件，链接保留）' : ''
      return 'write ok ' + target + '\n' + done.bytes + ' 字节（原子写）' + note + linkNote
    },
  })

  register(ctx, {
    name: 'server_edit',
    description: '直接改远端文件里的一段文本（读 → 替换 → 原子写回）。old 必须唯一，除非 replaceAll:true。',
    parameters: {
      path: { type: 'string', required: true, description: '远端文件路径，可相对 remoteProject' },
      old: { type: 'string', required: true, description: '要替换的原文（字面匹配）' },
      new: { type: 'string', required: true, description: '替换成的文本' },
      replaceAll: { type: 'boolean', description: '替换全部匹配，默认 false（要求唯一）' },
    },
    async execute(args) {
      const current = loadConfig()
      const target = resolveRemote(current, String((args && args.path) || ''))
      if (!target) throw new Error('server_edit 需要 path')
      const oldText = String((args && args.old) != null ? args.old : '')
      const newText = String((args && args.new) != null ? args.new : '')
      if (!oldText) throw new Error('server_edit 需要 old（要替换的原文）')
      const content = await remoteRead(current, target)
      const parts = content.split(oldText)
      const count = parts.length - 1
      if (count === 0) throw new Error('没找到要替换的文本（' + target + '）')
      const replaceAll = Boolean(args && args.replaceAll)
      if (!replaceAll && count > 1) throw new Error('要替换的文本出现 ' + count + ' 次，不唯一；加 replaceAll:true 或写更长的一段')
      const next = parts.join(newText)
      const done = await remoteWrite(current, target, next, { mkdirs: false })
      log('edit ' + target + ' count=' + count)
      const linkNote = done.path !== target ? '\n（目标是指向 ' + done.path + ' 的软链，已写到真实文件，链接保留）' : ''
      return 'edit ok ' + target + '\n替换 ' + count + ' 处，写入 ' + done.bytes + ' 字节（原子写，保留原权限）' + linkNote
    },
  })

  register(ctx, {
    name: 'server_log',
    description: '查看服务器日志尾部；path 必填，lines 默认 200。',
    parameters: {
      path: { type: 'string', required: true, description: '远端日志文件' },
      lines: { type: 'number', description: '行数，默认 200，最大 5000' },
    },
    async execute(args) {
      const current = loadConfig()
      const target = String((args && args.path) || '')
      if (!target) throw new Error('server_log 需要 path')
      const n = Math.min(5000, Math.max(1, Number(args && args.lines) || 200))
      const result = await sshRun(current, 'tail -n ' + n + ' ' + q(target) + '\n', 30000, { label: 'server_log ' + target })
      return format(result, 'log')
    },
  })

  register(ctx, {
    name: 'server_notify',
    description: '通过可配置的通知钩子（HARNESS_NOTIFY_CMD / config.notifyCommand）发送通知（标题 + 正文均先脱敏再走 base64，引号/中文安全）。未配置时跳过并给出提示。用于长任务收尾、构建完成、需要人回来接手的时候。',
    parameters: {
      title: { type: 'string', required: true, description: '标题，例如「构建完成」「任务中断」' },
      body: { type: 'string', description: '正文，默认空' },
    },
    async execute(args) {
      const current = loadConfig()
      const notifyCmd = String(current.notifyCommand || '').trim()
      if (!notifyCmd) {
        return 'notify skipped（未配置 notifyCommand / HARNESS_NOTIFY_CMD；参考 examples/notify-hook.example.sh）'
      }
      const title = redactSecrets(String((args && args.title) || ''))
      if (!title.trim()) throw new Error('server_notify 需要 title')
      const body = redactSecrets(String((args && args.body) || ''))
      const script = [
        notifyCmd + ' --b64 ' + q(Buffer.from(title, 'utf8').toString('base64')) + ' ' + q(Buffer.from(body, 'utf8').toString('base64')),
      ].join('\n') + '\n'
      const result = await runScript(current, script, 120000, { label: 'notify ' + title.slice(0, 60) })
      log('notify ' + title.slice(0, 60))
      const text = (result.out || '').trim() || (result.err || '').trim() || '(没有输出)'
      return 'notify exit=' + result.code + '\n' + clip(text, 2000)
    },
  })

  register(ctx, {
    name: 'server_config',
    description: '查看服务器通道配置（不输出私钥内容）。',
    parameters: {},
    async execute() {
      const current = loadConfig()
      const jobs = loadJobs()
      return JSON.stringify({
        version: VERSION,
        ...current,
        keyExists: keyReady(current),
        config: CONFIG,
        jobs: Object.keys(jobs).length,
        metrics: METRICS_FILE,
        metricsSamples: metrics.summary().total,
      }, null, 2)
    },
  })
}

// 测试钩子：不改变运行时行为，仅供 node --test 直接调用纯函数/脚本生成器。
export const __test__ = {
  buildAgentScript,
  formatAgent,
  notifyTail,
  agentLedgerLine,
  execOrDetach,
  runScript,
  startBackground,
}
