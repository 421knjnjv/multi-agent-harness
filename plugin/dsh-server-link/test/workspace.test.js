import { test, after } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { execFileSync } from 'node:child_process'
import {
  leaseAcquireScript, leaseReleaseScript, leaseReleaseCommand, parseLeaseResult,
  worktreeCreateScript, worktreeRemoveScript, worktreeRemoveCommand, parseWorktreeResult,
  worktreePath,
} from '../lib/workspace.js'

const temps = []
function tmp(prefix) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix))
  temps.push(dir)
  return dir
}
after(() => {
  for (const dir of temps) {
    try { fs.rmSync(dir, { recursive: true, force: true }) } catch (e) { /* 清理失败不影响断言结果 */ }
  }
})

function runBash(script, allowFail = false) {
  try {
    return execFileSync('bash', ['-c', script], { encoding: 'utf8' })
  } catch (e) {
    if (allowFail) return String(e.stdout || '') + String(e.stderr || '')
    throw e
  }
}

function makeRepo() {
  const dir = tmp('dsh-wt-repo-')
  execFileSync('git', ['init', '-q', dir])
  execFileSync('git', ['-C', dir, 'config', 'user.email', 'test@example.invalid'])
  execFileSync('git', ['-C', dir, 'config', 'user.name', 'test'])
  fs.writeFileSync(path.join(dir, 'README.txt'), 'base\n')
  execFileSync('git', ['-C', dir, 'add', 'README.txt'])
  execFileSync('git', ['-C', dir, 'commit', '-q', '-m', 'base'])
  return dir
}

test('lease: acquire is exclusive, same runId is idempotent', () => {
  const dir = tmp('dsh-lease-')
  const workspace = path.join(dir, 'ws')
  fs.mkdirSync(workspace)
  const leaseDir = path.join(dir, 'locks')
  const a = leaseAcquireScript({ cwd: workspace, runId: 'run-a', owner: { agent: 'codex' }, leaseDir })
  const b = leaseAcquireScript({ cwd: workspace, runId: 'run-b', owner: { agent: 'claude' }, leaseDir })
  const pa = parseLeaseResult(runBash(a))
  assert.equal(pa.status, 'acquired')
  assert.equal(pa.path, workspace)

  const pb = parseLeaseResult(runBash(b, true))
  assert.equal(pb.status, 'busy')
  assert.match(pb.ownerText, /run-a/)

  assert.equal(parseLeaseResult(runBash(a)).status, 'acquired')

  const wrong = parseLeaseResult(runBash(leaseReleaseScript({ cwd: workspace, runId: 'run-b', leaseDir }), true))
  assert.equal(wrong.status, 'not-owner')
  assert.equal(parseLeaseResult(runBash(b, true)).status, 'busy')

  const released = parseLeaseResult(runBash(leaseReleaseScript({ cwd: workspace, runId: 'run-a', leaseDir }), true))
  assert.equal(released.status, 'released')
  assert.equal(parseLeaseResult(runBash(b)).status, 'acquired')
})

test('lease: embedded release command only releases its own runId', () => {
  const dir = tmp('dsh-lease-')
  const workspace = path.join(dir, 'ws')
  fs.mkdirSync(workspace)
  const leaseDir = path.join(dir, 'locks')
  assert.equal(parseLeaseResult(runBash(leaseAcquireScript({ cwd: workspace, runId: 'run-a', leaseDir }))).status, 'acquired')
  const other = runBash(leaseReleaseCommand({ cwd: workspace, runId: 'run-x', leaseDir }))
  assert.match(other, /__DSH_LEASE__not-owner/)
  const mine = runBash(leaseReleaseCommand({ cwd: workspace, runId: 'run-a', leaseDir }))
  assert.match(mine, /__DSH_LEASE__released/)
})

test('worktree: create, lease, remove, and remove command', () => {
  const repo = makeRepo()
  const dir = tmp('dsh-wt-')
  const leaseDir = path.join(dir, 'locks')
  const target = path.join(dir, 'worktrees', 'run-wt')

  const created = parseWorktreeResult(runBash(worktreeCreateScript({ base: repo, ref: 'HEAD', dir: target }), true))
  assert.equal(created.status, 'created')
  assert.equal(created.path, target)
  assert.ok(fs.existsSync(path.join(target, 'README.txt')))
  assert.equal(execFileSync('git', ['-C', repo, 'status', '--porcelain'], { encoding: 'utf8' }).trim(), '')

  assert.equal(parseLeaseResult(runBash(leaseAcquireScript({ cwd: target, runId: 'run-wt', leaseDir }))).status, 'acquired')
  const removed = runBash(worktreeRemoveCommand({ base: repo, dir: target }), true)
  assert.match(removed, /__DSH_WORKTREE__removed/)
  assert.equal(fs.existsSync(target), false)
  const releaseOut = runBash(leaseReleaseCommand({ cwd: target, runId: 'run-wt', leaseDir }), true)
  assert.match(releaseOut, /__DSH_LEASE__released/)

  const again = parseWorktreeResult(runBash(worktreeRemoveScript({ base: repo, dir: target }), true))
  assert.equal(again.status, 'error')
})

test('worktreePath: task-scoped, fallback, and custom harnessBase paths', () => {
  assert.equal(worktreePath({ task: 'task-1', runId: 'run-a' }), '/root/multi-harness/task-1/worktrees/run-a')
  assert.equal(worktreePath({ runId: 'run-a' }), '/root/multi-harness/.worktrees/run-a')
  assert.equal(worktreePath({ task: 'task-1', runId: 'run-a', harnessBase: '/opt/harness' }), '/opt/harness/task-1/worktrees/run-a')
  assert.throws(() => worktreePath({ task: '../bad', runId: 'run-a' }), /非法 task id/)
})
