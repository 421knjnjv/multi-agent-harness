import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createJobStore } from '../lib/jobs-store.js'

test('jobs store: persists, prunes old finished jobs, keeps recent running jobs', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-jobs-'))
  try {
    const file = path.join(dir, 'jobs.json')
    const store = createJobStore({ file, max: 2 })
    const old = '2026-01-01T00:00:00.000Z'
    store.add({ id: 'running', startedAt: new Date().toISOString() })
    store.add({ id: 'old1', startedAt: old, stoppedAt: old })
    store.add({ id: 'old2', startedAt: old, stoppedAt: old })
    const jobs = store.load()
    assert.ok(jobs.running, 'recent running job kept')
    assert.ok(jobs.old2, 'newest old job kept')
    assert.ok(!jobs.old1, 'oldest finished job pruned')
    assert.equal(store.load().old2.startedAt, old)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('jobs store: corrupt file loads as empty', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-jobs-'))
  try {
    const file = path.join(dir, 'jobs.json')
    fs.writeFileSync(file, '{broken')
    const store = createJobStore({ file, max: 2 })
    assert.deepEqual(store.load(), {})
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})
