// 长连通道：一条常驻 ssh，命令走它，省掉每次 ~0.5s 的握手。
//
// 为什么不用 ControlMaster：本机 proot 禁了 link(2)，mux 监听 socket 建不出来
// (muxserver_listen: link ... Permission denied)，所以自己实现一条。
//
// 协议（长度分帧，二进制安全）：
//   本地 -> 远端  RUN <id> <base64 脚本>
//   远端 -> 本地  PID <id> <pid> <startTicks> <bootId>
//                 DONE <id> <rc> <outB64Len> <errB64Len> <T|F>
//                 <outB64>
//                 <errB64>
//
// 串行：一条通道一次只跑一条命令，外面用 Promise 队列排队，并发调用不会串味。
// 超时：杀本地 ssh 并推倒重建；远端命令在 setsid 里继续跑，pid + 启动指纹交回调用方按 job 处理。
//
// Batch B 加固：
// - 每个子进程有 generation；旧子进程的 close/error/data 不会结算新请求。
// - 响应帧必须带当前请求 id；不匹配的帧（含其 body）被消费丢弃，不会结算当前请求。
// - 帧长度有上限；超限/协议错误按 unknown 结算，不假装成功。
// - 输出超限由远端截断并在 DONE 里带 T 标记，本地同时做上限保护。
// - 只有「还没写 RUN」的失败才算 notAccepted，允许调用方回退一次性 ssh；
//   写过 RUN 之后一律 accepted，断连只报 unknown，绝不自动重放。
import { spawn } from 'node:child_process'
import fs from 'node:fs'

const HELPER = fs.readFileSync(new URL('./channel-helper.sh', import.meta.url), 'utf8')
let seq = 0

const DEFAULT_MAX_LINE = 4096
const DEFAULT_MAX_FRAME = 8 * 1024 * 1024
const DEFAULT_MAX_OUTPUT = 4 * 1024 * 1024

export function createChannel({
  cfg,
  sshArgs,
  log = () => {},
  spawnImpl = spawn,
  helper = HELPER,
  maxLineBytes = DEFAULT_MAX_LINE,
  maxFrameBytes = DEFAULT_MAX_FRAME,
  maxOutputBytes = DEFAULT_MAX_OUTPUT,
}) {
  const state = {
    child: null,
    gen: 0,
    generation: 0,
    buf: Buffer.alloc(0),
    cur: null,
    queue: Promise.resolve(),
    errTail: '',
    starts: 0,
  }

  function ensure() {
    if (state.child && state.child.exitCode === null && !state.child.killed) return state.child
    const gen = ++state.generation
    state.gen = gen
    const b64 = Buffer.from(helper, 'utf8').toString('base64')
    const remote = "printf %s '" + b64 + "' | base64 -d > /tmp/dsh-ch-helper.sh && exec bash /tmp/dsh-ch-helper.sh"
    let child
    try {
      child = spawnImpl('ssh', [...sshArgs(cfg), '-T', cfg.user + '@' + cfg.host, remote], { stdio: ['pipe', 'pipe', 'pipe'] })
    } catch (e) {
      state.child = null
      throw e
    }
    state.child = child
    state.buf = Buffer.alloc(0)
    state.errTail = ''
    state.starts++
    child.stdout.on('data', (chunk) => {
      if (state.child !== child || state.gen !== gen) return
      onData(gen, chunk)
    })
    child.stderr.on('data', (chunk) => {
      if (state.child !== child || state.gen !== gen) return
      state.errTail = (state.errTail + chunk.toString('utf8')).slice(-2000)
    })
    child.on('close', (code) => {
      if (state.child === child) state.child = null
      if (state.gen !== gen) return
      log('channel ssh closed code=' + code + ' pending=' + Boolean(state.cur))
      const cur = state.cur
      if (cur && cur.gen === gen) {
        settle(cur, {
          channelLost: true,
          id: cur.id,
          pid: cur.pid,
          startTicks: cur.startTicks,
          bootId: cur.bootId,
          out: '',
          err: state.errTail,
          code: typeof code === 'number' ? code : null,
        })
      }
    })
    child.on('error', (error) => {
      if (state.child === child) state.child = null
      if (state.gen !== gen) return
      const cur = state.cur
      if (cur && cur.gen === gen) {
        const msg = state.errTail ? state.errTail + '\n' + String(error && error.message ? error.message : error) : String(error && error.message ? error.message : error)
        settle(cur, {
          channelLost: true,
          spawnError: true,
          id: cur.id,
          pid: cur.pid,
          startTicks: cur.startTicks,
          bootId: cur.bootId,
          out: '',
          err: msg,
        })
      }
    })
    child.stdin.on('error', () => { /* 远端提前退出导致的 EPIPE */ })
    try { child.stdin.write('PING\n') } catch (e) { /* 由 error/close 结算 */ }
    return child
  }

  function settle(cur, result) {
    if (state.cur !== cur) return
    state.cur = null
    if (cur.timer) clearTimeout(cur.timer)
    const accepted = typeof result.accepted === 'boolean' ? result.accepted : Boolean(cur.accepted)
    cur.resolve({ ...result, accepted })
  }

  function onData(gen, chunk) {
    state.buf = Buffer.concat([state.buf, chunk])
    for (;;) {
      const cur = state.cur
      if (!cur || cur.gen !== gen) { state.buf = Buffer.alloc(0); return }
      if (cur.skipBody) {
        if (state.buf.length < cur.skipBody) return
        state.buf = state.buf.subarray(cur.skipBody)
        cur.skipBody = 0
        continue
      }
      if (cur.phase === 'header') {
        const nl = state.buf.indexOf(10)
        if (nl === -1) {
          if (state.buf.length > maxLineBytes) {
            settle(cur, { channelLost: true, protocolError: 'header too long', id: cur.id, pid: cur.pid, out: '', err: 'channel: 响应头超过上限' })
          }
          return
        }
        if (nl > maxLineBytes) {
          settle(cur, { channelLost: true, protocolError: 'header too long', id: cur.id, pid: cur.pid, out: '', err: 'channel: 响应头超过上限' })
          return
        }
        const line = state.buf.subarray(0, nl).toString('utf8').trim()
        state.buf = state.buf.subarray(nl + 1)
        if (line === 'PONG') continue
        const pidM = /^PID (\S+) (\d+)(.*)$/.exec(line)
        if (pidM) {
          if (pidM[1] === cur.id) {
            cur.pid = Number(pidM[2])
            const rest = pidM[3].trim().split(/\s+/).filter(Boolean)
            cur.startTicks = rest[0] && /^\d+$/.test(rest[0]) ? rest[0] : ''
            cur.bootId = rest[1] || ''
          }
          continue
        }
        const doneM = /^DONE (\S+) (\d+) (\d+) (\d+)(?: ([TF01]))?$/.exec(line)
        if (doneM) {
          const id = doneM[1]
          const outLen = Number(doneM[3])
          const errLen = Number(doneM[4])
          const need = outLen + 1 + errLen + 1
          if (id !== cur.id) {
            // 旧请求/别的请求的帧：连同 body 一起丢掉，绝不结算当前请求。
            if (need > maxFrameBytes) {
              settle(cur, { channelLost: true, protocolError: 'foreign frame too large', id: cur.id, pid: cur.pid, out: '', err: 'channel: 外来帧超过上限' })
              return
            }
            cur.skipBody = need
            continue
          }
          if (outLen + errLen > maxFrameBytes || need > maxFrameBytes) {
            settle(cur, { channelLost: true, protocolError: 'frame too large', id: cur.id, pid: cur.pid, out: '', err: 'channel: 响应帧超过上限' })
            return
          }
          cur.rc = Number(doneM[2])
          cur.outLen = outLen
          cur.errLen = errLen
          cur.remoteTruncated = doneM[5] === 'T' || doneM[5] === '1'
          cur.phase = 'body'
          continue
        }
        if (line.indexOf('BAD ') === 0) {
          const badId = line.slice(4).trim()
          if (badId === cur.id) {
            settle(cur, { channelLost: true, protocolError: 'helper rejected script', id: cur.id, pid: cur.pid, out: '', err: 'channel: 远端脚本落盘失败' })
          }
          continue
        }
        // 未知行（ssh banner 等）忽略，继续等真正的帧。
        continue
      }
      const need = cur.outLen + 1 + cur.errLen + 1
      if (state.buf.length < need) return
      const outB64 = state.buf.subarray(0, cur.outLen).toString('utf8')
      const errB64 = state.buf.subarray(cur.outLen + 1, cur.outLen + 1 + cur.errLen).toString('utf8')
      state.buf = state.buf.subarray(need)
      let out = Buffer.from(outB64, 'base64').toString('utf8')
      let err = Buffer.from(errB64, 'base64').toString('utf8')
      let truncated = Boolean(cur.remoteTruncated)
      if (out.length > maxOutputBytes) { out = out.slice(0, maxOutputBytes); truncated = true }
      if (err.length > maxOutputBytes) { err = err.slice(0, maxOutputBytes); truncated = true }
      settle(cur, {
        code: cur.rc,
        id: cur.id,
        out,
        err,
        pid: cur.pid,
        startTicks: cur.startTicks,
        bootId: cur.bootId,
        truncated,
        accepted: true,
      })
      return
    }
  }

  function execOnce(script, timeoutMs, options = {}) {
    return new Promise((resolve) => {
      const id = options.requestId || ((++seq).toString(36) + Math.random().toString(36).slice(2, 6))
      let child
      try {
        child = ensure()
      } catch (e) {
        resolve({ id, accepted: false, notAccepted: true, err: String(e && e.message ? e.message : e) })
        return
      }
      const cur = {
        id,
        gen: state.gen,
        pid: null,
        startTicks: '',
        bootId: '',
        phase: 'header',
        resolve,
        timer: null,
        accepted: false,
        skipBody: 0,
        remoteTruncated: false,
      }
      state.cur = cur
      cur.timer = setTimeout(() => {
        const pid = cur.pid
        try { child.kill('SIGKILL') } catch (e) { /* 已退出 */ }
        if (state.child === child) state.child = null
        settle(cur, {
          timedOut: true,
          channelLost: true,
          id: cur.id,
          pid,
          startTicks: cur.startTicks,
          bootId: cur.bootId,
          out: '',
          err: state.errTail,
        })
      }, timeoutMs)
      const payload = Buffer.from(String(script), 'utf8').toString('base64')
      try {
        child.stdin.write('RUN ' + id + ' ' + payload + '\n')
        cur.accepted = true
        if (typeof options.onAccepted === 'function') {
          try { options.onAccepted(id) } catch (e) { log('onAccepted failed: ' + (e && e.message ? e.message : e)) }
        }
      } catch (e) {
        // 无法确认是否已经写出：按 accepted 但状态未知处理，绝不回退重跑。
        cur.accepted = true
        settle(cur, {
          accepted: true,
          channelLost: true,
          id: cur.id,
          pid: cur.pid,
          out: '',
          err: String(e && e.message ? e.message : e),
        })
      }
    })
  }

  return {
    run(script, timeoutMs, options = {}) {
      const p = state.queue.then(() => execOnce(script, timeoutMs, options))
      state.queue = p.then(() => {}, () => {})
      return p
    },
    stats() {
      return { starts: state.starts, alive: Boolean(state.child), pending: Boolean(state.cur), generation: state.generation }
    },
    close() {
      const child = state.child
      if (child) { try { child.kill('SIGTERM') } catch (e) { /* 已退出 */ } }
      state.child = null
      state.gen = ++state.generation
      const cur = state.cur
      if (cur) {
        settle(cur, {
          channelLost: true,
          closed: true,
          id: cur.id,
          pid: cur.pid,
          startTicks: cur.startTicks,
          bootId: cur.bootId,
          out: '',
          err: state.errTail,
        })
      }
      state.buf = Buffer.alloc(0)
    },
  }
}
