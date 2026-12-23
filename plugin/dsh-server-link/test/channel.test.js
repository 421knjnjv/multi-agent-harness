import { test } from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { createChannel } from '../channel.js'

const cfg = { user: 'root', host: 'example.test' }
const sshArgs = () => []
const tick = () => new Promise((resolve) => setImmediate(resolve))

class FakeChild extends EventEmitter {
  constructor() {
    super()
    this.stdout = new EventEmitter()
    this.stderr = new EventEmitter()
    this.exitCode = null
    this.killed = false
    this.writes = []
    this.stdin = {
      on: () => {},
      write: (data) => { this.writes.push(String(data)); return true },
      end: () => {},
    }
  }
  kill() { this.killed = true }
  close(code = 0) {
    this.exitCode = code
    this.emit('close', code)
  }
}

function makeChannel(options = {}) {
  const children = []
  const ch = createChannel({
    cfg,
    sshArgs,
    spawnImpl: () => {
      const child = new FakeChild()
      children.push(child)
      return child
    },
    ...options,
  })
  return { ch, children }
}

function runIdOf(child) {
  const line = child.writes.find((w) => w.startsWith('RUN '))
  assert.ok(line, 'RUN line should be written')
  return line.split(' ')[1]
}

function frame(id, { rc = 0, out = '', err = '', pid = 123, startTicks = '456', bootId = 'boot-1', truncated = false, withPid = true } = {}) {
  const o = Buffer.from(out, 'utf8').toString('base64')
  const e = Buffer.from(err, 'utf8').toString('base64')
  let s = ''
  if (withPid) s += `PID ${id} ${pid} ${startTicks} ${bootId}\n`
  s += `DONE ${id} ${rc} ${o.length} ${e.length} ${truncated ? 'T' : 'F'}\n${o}\n${e}\n`
  return Buffer.from(s, 'utf8')
}

test('channel: matching frame resolves with rc, output, pid identity', async () => {
  const { ch, children } = makeChannel()
  const p = ch.run('echo hi', 1000)
  await tick()
  const id = runIdOf(children[0])
  children[0].stdout.emit('data', frame(id, { rc: 0, out: 'hi\n', pid: 4242 }))
  const r = await p
  assert.equal(r.code, 0)
  assert.equal(r.out, 'hi\n')
  assert.equal(r.pid, 4242)
  assert.equal(r.startTicks, '456')
  assert.equal(r.bootId, 'boot-1')
  assert.equal(r.accepted, true)
  ch.close()
})

test('channel: spawn failure before RUN is notAccepted (fallback allowed)', async () => {
  const ch = createChannel({
    cfg,
    sshArgs,
    spawnImpl: () => { throw new Error('no ssh') },
  })
  const r = await ch.run('echo hi', 1000)
  assert.equal(r.notAccepted, true)
  assert.equal(r.accepted, false)
  assert.equal(ch.stats().pending, false)
})

test('channel: accepted request lost after write is unknown, never replayed', async () => {
  const { ch, children } = makeChannel()
  const p = ch.run('echo hi', 1000)
  await tick()
  children[0].emit('error', new Error('boom'))
  const r = await p
  assert.equal(r.accepted, true)
  assert.equal(r.channelLost, true)
  assert.equal(r.spawnError, true)
  assert.equal(ch.stats().pending, false)
})

test('channel: stale child close does not settle a newer request', async () => {
  const { ch, children } = makeChannel()
  const p1 = ch.run('one', 15)
  await tick()
  const r1 = await p1
  assert.equal(r1.timedOut, true)

  const p2 = ch.run('two', 1000)
  await tick()
  assert.equal(children.length, 2)
  children[0].close(1) // 旧子进程的 close 迟到
  assert.equal(ch.stats().pending, true)

  const id2 = runIdOf(children[1])
  children[1].stdout.emit('data', frame(id2, { out: 'two' }))
  const r2 = await p2
  assert.equal(r2.out, 'two')
  ch.close()
})

test('channel: response frames must match the owning request id', async () => {
  const { ch, children } = makeChannel()
  const p = ch.run('echo hi', 1000)
  await tick()
  const id = runIdOf(children[0])
  const wrong = frame('other-request', { out: 'WRONG', pid: 999 })
  const right = frame(id, { out: 'RIGHT', pid: 123 })
  children[0].stdout.emit('data', Buffer.concat([wrong, right]))
  const r = await p
  assert.equal(r.out, 'RIGHT')
  assert.equal(r.pid, 123)
  ch.close()
})

test('channel: declared body over frame bound is rejected as unknown', async () => {
  const { ch, children } = makeChannel({ maxFrameBytes: 100 })
  const p = ch.run('echo hi', 1000)
  await tick()
  const id = runIdOf(children[0])
  children[0].stdout.emit('data', frame(id, { out: 'x'.repeat(200) }))
  const r = await p
  assert.equal(r.accepted, true)
  assert.equal(r.protocolError, 'frame too large')
  assert.equal(ch.stats().pending, false)
})

test('channel: overlong header line is rejected as unknown', async () => {
  const { ch, children } = makeChannel({ maxLineBytes: 20 })
  const p = ch.run('echo hi', 1000)
  await tick()
  children[0].stdout.emit('data', Buffer.from('X'.repeat(100)))
  const r = await p
  assert.equal(r.accepted, true)
  assert.equal(r.protocolError, 'header too long')
})

test('channel: truncated output is explicitly marked', async () => {
  const { ch, children } = makeChannel({ maxOutputBytes: 5 })
  const p = ch.run('echo hi', 1000)
  await tick()
  const id = runIdOf(children[0])
  children[0].stdout.emit('data', frame(id, { out: 'abcdefghij' }))
  const r = await p
  assert.equal(r.out, 'abcde')
  assert.equal(r.truncated, true)
  ch.close()
})

test('channel: helper truncation flag is propagated', async () => {
  const { ch, children } = makeChannel()
  const p = ch.run('echo hi', 1000)
  await tick()
  const id = runIdOf(children[0])
  children[0].stdout.emit('data', frame(id, { out: 'abc', truncated: true }))
  const r = await p
  assert.equal(r.truncated, true)
  ch.close()
})

test('channel: timeout with pid returns identity for detached job', async () => {
  const { ch, children } = makeChannel()
  const p = ch.run('sleep 10', 15)
  await tick()
  const id = runIdOf(children[0])
  children[0].stdout.emit('data', Buffer.from(`PID ${id} 777 888 boot-9\n`))
  const r = await p
  assert.equal(r.timedOut, true)
  assert.equal(r.pid, 777)
  assert.equal(r.startTicks, '888')
  assert.equal(r.bootId, 'boot-9')
  assert.equal(r.accepted, true)
})

test('channel: missing start ticks placeholder is not treated as identity', async () => {
  const { ch, children } = makeChannel()
  const p = ch.run('sleep 10', 15)
  await tick()
  const id = runIdOf(children[0])
  children[0].stdout.emit('data', Buffer.from(`PID ${id} 778 - boot-x\n`))
  const r = await p
  assert.equal(r.pid, 778)
  assert.equal(r.startTicks, '')
  assert.equal(r.bootId, 'boot-x')
})

test('channel: timeout without pid reports uncertainty', async () => {
  const { ch } = makeChannel()
  const r = await ch.run('sleep 10', 15)
  assert.equal(r.timedOut, true)
  assert.equal(r.pid, null)
  assert.equal(r.accepted, true)
})

test('channel: close settles pending request exactly once', async () => {
  const { ch } = makeChannel()
  const p = ch.run('sleep 10', 1000)
  await tick()
  ch.close()
  const r = await p
  assert.equal(r.closed, true)
  assert.equal(r.channelLost, true)
  assert.equal(ch.stats().pending, false)
})
