// 工作区租约与一次性 worktree（Batch C）。
//
// 租约按 canonical path（realpath -m）建目录锁：<HARNESS_BASE>/.locks/workspaces/<sha>.lock。
// 锁目录用 mkdir 原子创建；owner.json 记录 runId/task/agent/profile/workspace。
// 只有 owner runId 匹配时才能释放；传输断开本身不会释放（由远端脚本在真实结束时清理）。
// verify profile 先用 git worktree 创建一次性工作区，结束后移除。

export const DEFAULT_HARNESS_BASE = process.env.HARNESS_BASE || '/root/multi-harness'
export const LEASE_DIR = DEFAULT_HARNESS_BASE.replace(/\/+$/, '') + '/.locks/workspaces'
export const WORKTREE_BASE = DEFAULT_HARNESS_BASE.replace(/\/+$/, '') + '/.worktrees'

export function sq(value) {
  return "'" + String(value).replace(/'/g, "'\\''") + "'"
}

function validRunId(runId) {
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(String(runId || ''))) throw new Error('非法 runId：' + runId)
}

function validTaskId(task) {
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(String(task || ''))) throw new Error('非法 task id：' + task)
}

function validRef(ref) {
  const value = String(ref || 'HEAD')
  if (!/^[A-Za-z0-9._\/-]{1,200}$/.test(value) || value.includes('..')) throw new Error('非法 ref：' + ref)
  return value
}

function validAbsPath(value, label) {
  const s = String(value || '')
  if (!s.startsWith('/') || s.includes('\n')) throw new Error(label + ' 必须是绝对路径：' + value)
  return s
}

export function worktreePath({ task, runId, harnessBase = DEFAULT_HARNESS_BASE }) {
  validRunId(runId)
  const base = String(harnessBase || DEFAULT_HARNESS_BASE).replace(/\/+$/, '')
  if (task) {
    validTaskId(task)
    return base + '/' + task + '/worktrees/' + runId
  }
  return base + '/.worktrees/' + runId
}

export function leaseAcquireScript({ cwd, runId, owner = {}, leaseDir = LEASE_DIR }) {
  validRunId(runId)
  const target = validAbsPath(cwd, 'lease cwd')
  const ownerB64 = Buffer.from(JSON.stringify({ ...owner, runId }), 'utf8').toString('base64')
  return [
    'set -u',
    'p=$(realpath -m -- ' + sq(target) + ' 2>/dev/null) || { echo "__DSH_LEASE__error realpath"; exit 11; }',
    '[ -d "$p" ] || { echo "__DSH_LEASE__error no-such-dir $p"; exit 12; }',
    'h=$(printf %s "$p" | sha256sum | cut -c1-32)',
    'base=' + sq(leaseDir),
    'd="$base/$h.lock"',
    'mkdir -p "$base" || { echo "__DSH_LEASE__error mkdir"; exit 13; }',
    'if mkdir "$d" 2>/dev/null; then',
    '  printf %s ' + sq(ownerB64) + ' | base64 -d > "$d/owner.json" || { rmdir "$d" 2>/dev/null; echo "__DSH_LEASE__error owner-write"; exit 14; }',
    '  echo "__DSH_LEASE__acquired $h $p"',
    '  exit 0',
    'fi',
    'if [ -f "$d/owner.json" ] && grep -Fq ' + sq('"runId":"' + runId + '"') + ' "$d/owner.json"; then',
    '  echo "__DSH_LEASE__acquired $h $p"',
    '  exit 0',
    'fi',
    'echo "__DSH_LEASE__busy $h"',
    'if [ -f "$d/owner.json" ]; then printf "__DSH_LEASE_OWNER__%s\\n" "$(cat "$d/owner.json")"; fi',
    'exit 5',
  ].join('\n') + '\n'
}

export function parseLeaseResult(out) {
  const text = String(out || '')
  let m = /__DSH_LEASE__acquired (\S+) (\S+)/.exec(text)
  if (m) return { status: 'acquired', hash: m[1], path: m[2] }
  m = /__DSH_LEASE__busy (\S+)/.exec(text)
  if (m) {
    const owner = /__DSH_LEASE_OWNER__(.+)/.exec(text)
    return { status: 'busy', hash: m[1], ownerText: owner ? owner[1].trim() : '' }
  }
  m = /__DSH_LEASE__released (\S+)/.exec(text)
  if (m) return { status: 'released', hash: m[1] }
  m = /__DSH_LEASE__already-released (\S+)/.exec(text)
  if (m) return { status: 'already-released', hash: m[1] }
  m = /__DSH_LEASE__not-owner (\S+)/.exec(text)
  if (m) return { status: 'not-owner', hash: m[1] }
  m = /__DSH_LEASE__error (.+)/.exec(text)
  if (m) return { status: 'error', detail: m[1].trim() }
  return { status: 'unknown', detail: text.trim().slice(-400) }
}

export function leaseReleaseScript({ cwd, runId, leaseDir = LEASE_DIR }) {
  validRunId(runId)
  const target = validAbsPath(cwd, 'lease cwd')
  return [
    'set -u',
    'p=$(realpath -m -- ' + sq(target) + ' 2>/dev/null) || { echo "__DSH_LEASE__error realpath"; exit 11; }',
    'h=$(printf %s "$p" | sha256sum | cut -c1-32)',
    'd=' + sq(leaseDir) + '/"$h.lock"',
    'if [ ! -d "$d" ]; then echo "__DSH_LEASE__already-released $h"; exit 0; fi',
    'if [ -f "$d/owner.json" ] && grep -Fq ' + sq('"runId":"' + runId + '"') + ' "$d/owner.json"; then',
    '  rm -f "$d/owner.json" && rmdir "$d" 2>/dev/null && { echo "__DSH_LEASE__released $h"; exit 0; }',
    '  echo "__DSH_LEASE__error release-failed $h"; exit 12',
    'fi',
    'echo "__DSH_LEASE__not-owner $h"; exit 6',
  ].join('\n') + '\n'
}

// 嵌入 agent 脚本用的单行释放命令（不 exit，不改变 $rc）。
export function leaseReleaseCommand({ cwd, runId, leaseDir = LEASE_DIR }) {
  validRunId(runId)
  const target = validAbsPath(cwd, 'lease cwd')
  return 'p=$(realpath -m -- ' + sq(target) + ' 2>/dev/null); h=$(printf %s "$p" | sha256sum | cut -c1-32); d=' + sq(leaseDir) +
    '/"$h.lock"; if [ ! -d "$d" ]; then echo "__DSH_LEASE__already-released $h"; elif [ -f "$d/owner.json" ] && grep -Fq ' +
    sq('"runId":"' + runId + '"') + ' "$d/owner.json"; then rm -f "$d/owner.json" && rmdir "$d" 2>/dev/null && echo "__DSH_LEASE__released $h" || echo "__DSH_LEASE__release-failed $h"; else echo "__DSH_LEASE__not-owner $h"; fi'
}

export function worktreeCreateScript({ base, ref = 'HEAD', dir }) {
  const repo = validAbsPath(base, 'worktree base')
  const target = validAbsPath(dir, 'worktree dir')
  const r = validRef(ref)
  return [
    'set -u',
    '[ -d ' + sq(repo) + ' ] || { echo "__DSH_WORKTREE__error base-missing"; exit 11; }',
    'git -C ' + sq(repo) + ' rev-parse --git-dir >/dev/null 2>&1 || { echo "__DSH_WORKTREE__error not-git"; exit 12; }',
    '[ ! -e ' + sq(target) + ' ] || { echo "__DSH_WORKTREE__error exists"; exit 13; }',
    'mkdir -p ' + sq(target.replace(/\/[^/]+$/, '')) + ' || { echo "__DSH_WORKTREE__error mkdir"; exit 14; }',
    'git -C ' + sq(repo) + ' worktree add --detach ' + sq(target) + ' ' + sq(r) + ' >/dev/null 2>&1 || { echo "__DSH_WORKTREE__error add-failed"; exit 15; }',
    'printf "__DSH_WORKTREE__created %s\\n" ' + sq(target),
  ].join('\n') + '\n'
}

export function parseWorktreeResult(out) {
  const text = String(out || '')
  let m = /__DSH_WORKTREE__created (.+)/.exec(text)
  if (m) return { status: 'created', path: m[1].trim() }
  m = /__DSH_WORKTREE__removed(?: (.+))?/.exec(text)
  if (m) return { status: 'removed', path: (m[1] || '').trim() }
  m = /__DSH_WORKTREE__error (.+)/.exec(text)
  if (m) return { status: 'error', detail: m[1].trim() }
  return { status: 'unknown', detail: text.trim().slice(-400) }
}

export function worktreeRemoveScript({ base, dir }) {
  const repo = validAbsPath(base, 'worktree base')
  const target = validAbsPath(dir, 'worktree dir')
  return [
    'set -u',
    'git -C ' + sq(repo) + ' worktree remove --force ' + sq(target) + ' >/dev/null 2>&1 || { echo "__DSH_WORKTREE__error remove-failed"; exit 15; }',
    'git -C ' + sq(repo) + ' worktree prune >/dev/null 2>&1 || true',
    'printf "__DSH_WORKTREE__removed %s\\n" ' + sq(target),
  ].join('\n') + '\n'
}

// 嵌入 agent 脚本用的单行移除命令。
export function worktreeRemoveCommand({ base, dir }) {
  const repo = validAbsPath(base, 'worktree base')
  const target = validAbsPath(dir, 'worktree dir')
  return 'git -C ' + sq(repo) + ' worktree remove --force ' + sq(target) + ' >/dev/null 2>&1 && git -C ' + sq(repo) +
    ' worktree prune >/dev/null 2>&1 || true; if [ -e ' + sq(target) + ' ]; then echo "__DSH_WORKTREE__remove-failed"; else echo "__DSH_WORKTREE__removed"; fi'
}

export function cleanupUnlockResult(out) {
  const text = String(out || '')
  const problems = []
  if (/__DSH_LEASE__release-failed|__DSH_LEASE__not-owner/.test(text)) problems.push('lease')
  if (/__DSH_WORKTREE__remove-failed/.test(text)) problems.push('worktree')
  return problems
}
