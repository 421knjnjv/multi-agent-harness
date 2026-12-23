import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createMetricsStore, classifyToolOutcome, estimateTokens } from '../lib/metrics.js'

test('metrics: classify unknown outcomes and estimate tokens', () => {
  assert.equal(classifyToolOutcome('状态未知，不会自动重跑'), 'unknown')
  assert.equal(classifyToolOutcome('codex exit=unknown'), 'unknown')
  assert.equal(classifyToolOutcome('remote exit=0'), 'ok')
  assert.equal(estimateTokens(0), 0)
  assert.equal(estimateTokens(9), 3)
})

test('metrics: append/recent/summary aggregate durations, outcomes, retries and tokens', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-metrics-'))
  try {
    const store = createMetricsStore({ file: path.join(dir, 'metrics.jsonl') })
    store.append({ tool: 'server_exec', durationMs: 100, outcome: 'ok' })
    store.append({ tool: 'server_exec', durationMs: 300, outcome: 'unknown', retryNeeded: true })
    store.append({ tool: 'server_codex', durationMs: 50, outcome: 'ok', tokenEstimate: 120 })
    store.append({ tool: 'server_claude', durationMs: 150, outcome: 'error', error: 'redacted' })
    const rows = store.recent(10)
    assert.equal(rows.length, 4)
    const s = store.summary({ now: Date.now() + 1000, windowMs: 60_000 })
    assert.equal(s.total, 4)
    assert.equal(s.ok, 2)
    assert.equal(s.unknown, 1)
    assert.equal(s.error, 1)
    assert.equal(s.retryNeeded, 1)
    assert.equal(s.avgDurationMs, 150)
    assert.equal(s.maxDurationMs, 300)
    assert.equal(s.tokenEstimateTotal, 120)
    assert.equal(s.tokenEstimateSamples, 1)
    assert.equal(s.byTool.server_exec, 2)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('metrics: corrupt lines are ignored and rotation preserves recent file', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'dsh-metrics-'))
  try {
    const file = path.join(dir, 'corrupt.jsonl')
    const store = createMetricsStore({ file })
    store.append({ tool: 'a', durationMs: 1, outcome: 'ok' })
    store.append({ tool: 'b', durationMs: 2, outcome: 'ok' })
    fs.appendFileSync(file, '{broken line\n')
    store.append({ tool: 'c', durationMs: 3, outcome: 'ok' })
    const rows = store.recent(10)
    assert.deepEqual(rows.map((r) => r.tool), ['a', 'b', 'c'])

    const rotFile = path.join(dir, 'rotate.jsonl')
    const rotating = createMetricsStore({ file: rotFile, maxBytes: 1 })
    rotating.append({ tool: 'a', durationMs: 1, outcome: 'ok' })
    rotating.append({ tool: 'b', durationMs: 2, outcome: 'ok' })
    assert.ok(fs.existsSync(rotFile + '.1'), 'previous file rotated')
    assert.equal(rotating.recent(10)[0].tool, 'b')
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})
