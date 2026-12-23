import { test } from 'node:test'
import assert from 'node:assert/strict'
import { resolveCodexProfile, resolveClaudeProfile, PROFILES } from '../lib/profiles.js'

const cwd = '/tmp/work'

test('profiles: explicit routing and cwd are required', () => {
  assert.throws(() => resolveCodexProfile({ cwd }), /显式 profile 或 layer/)
  assert.throws(() => resolveCodexProfile({ profile: 'review' }), /需要显式 cwd/)
  assert.throws(() => resolveClaudeProfile({ cwd }), /显式 profile 或 mode/)
  assert.throws(() => resolveClaudeProfile({ profile: 'plan' }), /需要显式 cwd/)
  assert.equal(PROFILES.review.writable, false)
  assert.equal(PROFILES.verify.isolated, true)
  assert.equal(PROFILES.privileged.requiresAuthorization, true)
})

test('profiles: codex review is the only GPT voting route', () => {
  const r = resolveCodexProfile({ profile: 'review', cwd })
  assert.equal(r.layer, 'review')
  assert.equal(r.wrapper, 'codex-review')
  assert.equal(r.seat, 'gpt')
  assert.equal(r.sandbox, 'read-only')
  assert.equal(r.writable, false)
  assert.equal(r.verificationKind, 'static')

  const overridden = resolveCodexProfile({
    profile: 'review',
    cwd,
    overrides: { wrappers: { review: '/custom/review' }, models: { review: 'custom-model' }, providers: { review: 'custom-provider' } },
  })
  assert.equal(overridden.wrapper, '/custom/review')
  assert.equal(overridden.model, 'custom-model')
  assert.equal(overridden.provider, 'custom-provider')

  const planRelay = resolveCodexProfile({ profile: 'plan', layer: 'exec', cwd })
  assert.equal(planRelay.layer, 'exec')
  assert.equal(planRelay.seat, null)
  assert.equal(planRelay.sandbox, 'read-only')
  assert.equal(planRelay.writable, false)

  const verify = resolveCodexProfile({ profile: 'verify', cwd, base: '/repo' })
  assert.equal(verify.layer, 'test')
  assert.equal(verify.seat, null)
  assert.equal(verify.sandbox, 'workspace-write')
  assert.equal(verify.isolated, true)
  assert.equal(verify.writable, true)

  const implement = resolveCodexProfile({ profile: 'implement', cwd })
  assert.equal(implement.layer, 'exec')
  assert.equal(implement.seat, null)
  assert.equal(implement.sandbox, 'workspace-write')
  assert.equal(implement.writable, true)
  assert.equal(implement.isolated, false)
})

test('profiles: legacy layers map conservatively', () => {
  assert.equal(resolveCodexProfile({ layer: 'review', cwd }).profile, 'review')
  const legacyReadOnly = resolveCodexProfile({ layer: 'exec', cwd, sandbox: 'read-only' })
  assert.equal(legacyReadOnly.profile, 'plan')
  assert.equal(legacyReadOnly.layer, 'exec')
  assert.equal(legacyReadOnly.writable, false)
  const legacyWrite = resolveCodexProfile({ layer: 'exec', cwd })
  assert.equal(legacyWrite.profile, 'implement')
  assert.equal(legacyWrite.writable, true)
  assert.throws(() => resolveCodexProfile({ layer: 'test', cwd }), /需要 base/)
  assert.equal(resolveCodexProfile({ layer: 'test', cwd, base: '/repo' }).profile, 'verify')
})

test('profiles: conflicting/insecure arguments are rejected', () => {
  assert.throws(() => resolveCodexProfile({ profile: 'review', cwd, sandbox: 'workspace-write' }), /冲突/)
  assert.throws(() => resolveCodexProfile({ profile: 'review', layer: 'test', cwd, base: '/repo' }), /不允许 layer=test/)
  assert.throws(() => resolveCodexProfile({ layer: 'exec', cwd, sandbox: 'danger-full-access' }), /冲突/)
  assert.throws(() => resolveCodexProfile({ profile: 'verify', cwd }), /需要 base/)
  assert.throws(() => resolveCodexProfile({ profile: 'privileged', cwd }), /authorize/)
  assert.throws(() => resolveCodexProfile({ profile: 'review', cwd, authorize: 'privileged' }), /只能用于/)
  const priv = resolveCodexProfile({ profile: 'privileged', cwd, authorize: 'privileged' })
  assert.equal(priv.sandbox, 'danger-full-access')
  assert.equal(priv.privileged, true)
})

test('profiles: claude plan keeps Bash restriction, write profiles are separate', () => {
  const plan = resolveClaudeProfile({ profile: 'plan', cwd })
  assert.equal(plan.mode, 'plan')
  assert.equal(plan.writable, false)
  assert.equal(plan.verificationKind, 'static')
  assert.equal(plan.seat, 'claude')
  assert.match(plan.sandbox, /Bash disabled/)

  const overridden = resolveClaudeProfile({
    profile: 'plan',
    cwd,
    overrides: { wrapper: '/custom/claude', model: 'custom-claude-model', provider: 'custom-p' },
  })
  assert.equal(overridden.wrapper, '/custom/claude')
  assert.equal(overridden.model, 'custom-claude-model')
  assert.equal(overridden.provider, 'custom-p')

  const review = resolveClaudeProfile({ profile: 'review', cwd })
  assert.equal(review.mode, 'plan')
  assert.equal(review.writable, false)

  const implement = resolveClaudeProfile({ mode: 'write', cwd })
  assert.equal(implement.profile, 'implement')
  assert.equal(implement.mode, 'write')
  assert.equal(implement.writable, true)
  assert.equal(implement.isolated, false)

  const verify = resolveClaudeProfile({ profile: 'verify', cwd, base: '/repo' })
  assert.equal(verify.mode, 'write')
  assert.equal(verify.isolated, true)
  assert.throws(() => resolveClaudeProfile({ profile: 'verify', cwd }), /需要 base/)
  assert.throws(() => resolveClaudeProfile({ profile: 'verify', mode: 'plan', cwd, base: '/repo' }), /冲突/)
  assert.throws(() => resolveClaudeProfile({ profile: 'privileged', cwd }), /authorize/)
  assert.throws(() => resolveClaudeProfile({ profile: 'review', cwd, authorize: 'privileged' }), /只能用于/)
})
