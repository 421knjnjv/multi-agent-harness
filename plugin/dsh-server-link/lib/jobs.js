// 后台 job 身份与终止校验。
// 只凭 pid 就 kill 会在 pid 复用或主机重启后误杀；这里用 boot_id + /proc/<pid>/stat
// 的 starttime（第 22 字段）作为启动指纹，验证不过就拒绝终止。

export function sanitizeJobId(id) {
  return String(id || '').replace(/[^A-Za-z0-9._-]/g, '_')
}

export function parseProcStat(statText) {
  const text = String(statText || '').trim()
  const close = text.lastIndexOf(')')
  if (close === -1) return null
  const rest = text.slice(close + 1).trim().split(/\s+/)
  // comm 之后是字段 3（state），starttime 是字段 22 → rest[19]
  const startTicks = rest[19]
  if (!/^\d+$/.test(startTicks || '')) return null
  return { startTicks }
}

function startTicksExpr(pid) {
  return `awk -F')' '{n=split($2,a," "); print a[20]}' /proc/${Number(pid)}/stat 2>/dev/null`
}

function safeBootId(bootId) {
  return String(bootId || '').replace(/[^A-Za-z0-9._-]/g, '')
}

export function hasIdentity(job) {
  return Boolean(job && job.pid && job.startTicks && job.bootId)
}

export function verifyCondition(job) {
  if (!hasIdentity(job)) return 'false'
  const pid = Number(job.pid)
  if (!Number.isFinite(pid) || pid <= 0) return 'false'
  return `[ -r /proc/${pid}/stat ] && [ "$boot" = '${safeBootId(job.bootId)}' ] && [ "$(${startTicksExpr(pid)})" = '${String(job.startTicks).replace(/[^0-9]/g, '')}' ]`
}

export function identityProbeScript(jobs) {
  const lines = ['boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)']
  for (const job of jobs) {
    const id = sanitizeJobId(job.id || job.runId)
    if (!job.pid) { lines.push(`echo "dead ${id}"`); continue }
    const pid = Number(job.pid)
    if (!hasIdentity(job)) {
      lines.push(`if kill -0 ${pid} 2>/dev/null; then echo "unverified ${id}"; else echo "dead ${id}"; fi`)
      continue
    }
    lines.push(`if ${verifyCondition(job)}; then echo "alive ${id}"; elif [ -r /proc/${pid}/stat ]; then echo "mismatch ${id}"; else echo "dead ${id}"; fi`)
  }
  return lines.join('\n') + '\n'
}

export function parseIdentityProbe(out) {
  const states = {}
  for (const raw of String(out || '').split('\n')) {
    const m = /^(alive|dead|mismatch|unverified) (\S+)$/.exec(raw.trim())
    if (m) states[m[2]] = m[1]
  }
  return states
}

export function parseIdentityMarkers(out, prefix = '') {
  const text = String(out || '')
  const pid = new RegExp('__DSH_' + prefix + 'PID__(\\d+)').exec(text)
  const boot = new RegExp('__DSH_' + prefix + 'BOOT__(\\S+)').exec(text)
  const start = new RegExp('__DSH_' + prefix + 'START__(\\d+)').exec(text)
  return {
    pid: pid ? Number(pid[1]) : null,
    bootId: boot ? boot[1] : '',
    startTicks: start ? start[1] : '',
  }
}

export function canTerminate(probeState) {
  return probeState === 'alive'
}

// 终止脚本在发信号前重新验证一次归属，验证不过就输出 __DSH_UNVERIFIED__。
export function killScript(job, sig) {
  const pid = Number(job.pid)
  const cond = verifyCondition(job)
  return [
    'boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)',
    `if ${cond}; then`,
    `  kill -${sig} -${pid} 2>/dev/null || kill -${sig} ${pid} 2>/dev/null || true`,
    '  sleep 0.6',
    `  if ${cond}; then echo __DSH_STILL__; else echo __DSH_STOPPED__; fi`,
    'else',
    `  if kill -0 ${pid} 2>/dev/null; then echo __DSH_UNVERIFIED__; else echo __DSH_DEAD__; fi`,
    'fi',
  ].join('\n') + '\n'
}
