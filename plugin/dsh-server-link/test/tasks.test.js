import { test } from 'node:test'
import assert from 'node:assert/strict'
import { TASK_ID_RE, agentLogBase, agentLedgerLine } from '../lib/tasks.js'
import { routeLines } from '../lib/agents.js'
import { q } from '../lib/shell.js'

test('tasks: id validation, log base, ledger failure marker', () => {
  assert.equal(TASK_ID_RE.test('task-1'), true)
  assert.equal(TASK_ID_RE.test('../bad'), false)
  assert.equal(agentLogBase(''), '/tmp')
  assert.equal(agentLogBase('task-1'), '/root/multi-harness/task-1/logs')
  assert.equal(agentLogBase('task-1', { harnessBase: '/opt/harness' }), '/opt/harness/task-1/logs')
  assert.throws(() => agentLogBase('../bad'), /非法 task id/)
  const ledger = agentLedgerLine('task-1', 'codex', 'review', 'session=abc')
  assert.match(ledger, /harness-task ledger/)
  assert.match(ledger, /__DSH_LEDGER_FAILED__/)
  assert.equal(agentLedgerLine('', 'codex', 'review'), '')
})

test('shell/text/agents: quoting and route lines kept compatible', () => {
  assert.equal(q("a'b"), "'a'\\''b'")
  const lines = routeLines({ profile: 'review', layer: 'review', model: 'm', provider: 'p', seatLabel: 'gpt', workspace: '/w' })
  assert.ok(lines.join('\n').includes('profile : review'))
  assert.ok(lines.join('\n').includes('seat    : gpt'))
  assert.ok(lines.join('\n').includes('workspace: /w'))
})
