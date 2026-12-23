// 执行 profile / 路由能力表（Batch C）。
// 原则：不省略路由就不启动；每个 profile 的权限、席位、验证类型都是显式的。
// 包装器命令、模型与 provider 可通过环境变量或 config.json 覆盖；
// 本仓库不包含 agent CLI 或包装器脚本，具体契约见 docs/integration.md。

function envStr(name, fallback) {
  const v = process.env[name]
  return v !== undefined && String(v).trim() !== '' ? String(v).trim() : fallback
}

function envInt(name, fallback) {
  const raw = process.env[name]
  if (raw === undefined || String(raw).trim() === '') return fallback
  const n = Number(raw)
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : fallback
}

export const PROFILES = {
  review: { writable: false, verification: 'static', isolated: false, requiresAuthorization: false },
  plan: { writable: false, verification: 'static', isolated: false, requiresAuthorization: false },
  verify: { writable: true, verification: 'executed', isolated: true, requiresAuthorization: false },
  implement: { writable: true, verification: 'executed', isolated: false, requiresAuthorization: false },
  privileged: { writable: true, verification: 'executed', isolated: false, requiresAuthorization: true },
}

export const CODEX_LAYERS = {
  exec: {
    wrapper: envStr('AGENT_CODEX_EXEC_CMD', 'codex-exec'),
    model: envStr('AGENT_CODEX_EXEC_MODEL', 'configured-exec-model'),
    provider: envStr('AGENT_CODEX_EXEC_PROVIDER', 'relay'),
    seat: null,
    seatLabel: 'Codex 中转（无票）',
    contextWindow: envInt('AGENT_CODEX_EXEC_CONTEXT', 128000),
  },
  review: {
    wrapper: envStr('AGENT_CODEX_REVIEW_CMD', 'codex-review'),
    model: envStr('AGENT_CODEX_REVIEW_MODEL', 'configured-review-model'),
    provider: envStr('AGENT_CODEX_REVIEW_PROVIDER', 'account'),
    seat: 'gpt',
    seatLabel: 'Codex 账号 GPT（review，1 票）',
    contextWindow: envInt('AGENT_CODEX_REVIEW_CONTEXT', 128000),
  },
  test: {
    wrapper: envStr('AGENT_CODEX_TEST_CMD', 'codex-test'),
    model: envStr('AGENT_CODEX_TEST_MODEL', 'configured-verify-model'),
    provider: envStr('AGENT_CODEX_TEST_PROVIDER', 'account'),
    seat: null,
    seatLabel: 'Codex 账号 GPT（test，无票）',
    contextWindow: envInt('AGENT_CODEX_TEST_CONTEXT', 128000),
  },
}

export const CLAUDE_ROUTE = {
  wrapper: envStr('AGENT_CLAUDE_CMD', 'claude-harness'),
  model: envStr('AGENT_CLAUDE_MODEL', 'configured-claude-model'),
  provider: envStr('AGENT_CLAUDE_PROVIDER', 'claude-provider'),
  seat: 'claude',
  seatLabel: 'Claude Code（1 票）',
}

const SANDBOX_BY_PROFILE = {
  review: 'read-only',
  plan: 'read-only',
  verify: 'workspace-write',
  implement: 'workspace-write',
  privileged: 'danger-full-access',
}

const CODEX_DEFAULT_LAYER = {
  review: 'review',
  plan: 'review',
  verify: 'test',
  implement: 'exec',
  privileged: 'test',
}

const CODEX_ALLOWED_LAYERS = {
  review: ['review'],
  plan: ['review', 'exec'],
  verify: ['test', 'exec'],
  implement: ['exec'],
  privileged: ['test', 'exec'],
}

const CLAUDE_DEFAULT_MODE = {
  review: 'plan',
  plan: 'plan',
  verify: 'write',
  implement: 'write',
  privileged: 'write',
}

function fail(message) {
  throw new Error(message)
}

function requireCwd(cwd, tool) {
  if (!cwd) fail(tool + ' 需要显式 cwd（任务/工作区目录）；不再默认落到 remoteProject')
}

export function profileSpec(profile) {
  const spec = PROFILES[String(profile || '')]
  if (!spec) fail('未知 profile：' + profile + '（review / plan / verify / implement / privileged）')
  return spec
}

// server_codex 的路由解析。
// 兼容旧 layer：review -> review；test -> verify；exec + read-only -> plan；exec -> implement。
// 可通过 overrides（例如 config.json 的 codexWrappers / codexModels / codexProviders）覆盖默认路由。
export function resolveCodexProfile({ profile, layer, sandbox, authorize, base, cwd, overrides = {} }) {
  requireCwd(cwd, 'server_codex')
  const p = String(profile || '').trim()
  const l = String(layer || '').trim()
  const s = String(sandbox || '').trim()
  if (!p && !l) {
    fail('server_codex 需要显式 profile 或 layer（review / plan / verify / implement / privileged；旧 layer=review/test/exec 仍兼容）')
  }

  let effectiveProfile = p
  if (!effectiveProfile) {
    if (l === 'review') effectiveProfile = 'review'
    else if (l === 'test') effectiveProfile = 'verify'
    else if (l === 'exec') effectiveProfile = s === 'read-only' ? 'plan' : 'implement'
    else fail('未知 layer：' + l + '（review / test / exec）')
  }

  const spec = profileSpec(effectiveProfile)
  const allowed = CODEX_ALLOWED_LAYERS[effectiveProfile]
  let effectiveLayer = l || CODEX_DEFAULT_LAYER[effectiveProfile]
  if (!allowed.includes(effectiveLayer)) {
    fail('profile=' + effectiveProfile + ' 不允许 layer=' + effectiveLayer + '（允许：' + allowed.join('/') + '）')
  }

  const effectiveSandbox = SANDBOX_BY_PROFILE[effectiveProfile]
  if (s && s !== effectiveSandbox) {
    fail('sandbox=' + s + ' 与 profile=' + effectiveProfile + ' 冲突（应为 ' + effectiveSandbox + '）')
  }
  if (effectiveProfile === 'privileged') {
    if (authorize !== 'privileged') fail('profile=privileged 需要单独授权：传 authorize:"privileged"')
  } else if (authorize) {
    fail('authorize:"' + authorize + '" 只能用于 profile=privileged')
  }
  if (effectiveProfile === 'verify' && !base) {
    fail('profile=verify 需要 base（git 仓库路径）以创建一次性 worktree')
  }

  const baseRoute = CODEX_LAYERS[effectiveLayer]
  const wrappers = (overrides && overrides.wrappers) || {}
  const models = (overrides && overrides.models) || {}
  const providers = (overrides && overrides.providers) || {}
  const contexts = (overrides && overrides.contextWindows) || {}
  return {
    profile: effectiveProfile,
    layer: effectiveLayer,
    wrapper: String(wrappers[effectiveLayer] || baseRoute.wrapper).trim(),
    model: String(models[effectiveLayer] || baseRoute.model).trim(),
    provider: String(providers[effectiveLayer] || baseRoute.provider).trim(),
    seat: baseRoute.seat,
    seatLabel: baseRoute.seatLabel,
    contextWindow: Number(contexts[effectiveLayer]) > 0 ? Number(contexts[effectiveLayer]) : baseRoute.contextWindow,
    sandbox: effectiveSandbox,
    writable: spec.writable,
    verificationKind: spec.verification,
    isolated: spec.isolated,
    privileged: effectiveProfile === 'privileged',
    base: base || '',
  }
}

// server_claude 的路由解析。
// 兼容旧 mode：plan -> plan；write -> implement。
// 可通过 overrides（例如 config.json 的 claudeWrapper / claudeModel / claudeProvider）覆盖默认路由。
export function resolveClaudeProfile({ profile, mode, authorize, base, cwd, overrides = {} }) {
  requireCwd(cwd, 'server_claude')
  const p = String(profile || '').trim()
  const m = String(mode || '').trim()
  if (!p && !m) {
    fail('server_claude 需要显式 profile 或 mode（plan / review / verify / implement / privileged；旧 mode=plan/write 仍兼容）')
  }

  let effectiveProfile = p
  if (!effectiveProfile) {
    if (m === 'plan') effectiveProfile = 'plan'
    else if (m === 'write') effectiveProfile = 'implement'
    else fail('未知 mode：' + m + '（plan / write）')
  }

  const spec = profileSpec(effectiveProfile)
  const expectedMode = CLAUDE_DEFAULT_MODE[effectiveProfile]
  if (m && m !== expectedMode) {
    fail('mode=' + m + ' 与 profile=' + effectiveProfile + ' 冲突（应为 ' + expectedMode + '）')
  }
  if (effectiveProfile === 'privileged') {
    if (authorize !== 'privileged') fail('profile=privileged 需要单独授权：传 authorize:"privileged"')
  } else if (authorize) {
    fail('authorize:"' + authorize + '" 只能用于 profile=privileged')
  }
  if (effectiveProfile === 'verify' && !base) {
    fail('profile=verify 需要 base（git 仓库路径）以创建一次性 worktree')
  }

  return {
    profile: effectiveProfile,
    mode: expectedMode,
    wrapper: String((overrides && overrides.wrapper) || CLAUDE_ROUTE.wrapper).trim(),
    model: String((overrides && overrides.model) || CLAUDE_ROUTE.model).trim(),
    provider: String((overrides && overrides.provider) || CLAUDE_ROUTE.provider).trim(),
    seat: CLAUDE_ROUTE.seat,
    seatLabel: CLAUDE_ROUTE.seatLabel,
    sandbox: expectedMode === 'plan' ? 'claude-plan (Bash disabled)' : 'claude-write (bypassPermissions + workspace lease)',
    writable: spec.writable,
    verificationKind: spec.verification,
    isolated: spec.isolated,
    privileged: effectiveProfile === 'privileged',
    base: base || '',
  }
}
