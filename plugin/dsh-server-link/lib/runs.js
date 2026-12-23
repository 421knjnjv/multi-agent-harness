// 运行回执（acceptance receipt）：每次被接受的受治理运行都有可恢复的 runId，
// 状态落盘，断连/超时后可按 pid 指纹对账。
import fs from 'node:fs'
import path from 'node:path'
import { randomBytes } from 'node:crypto'

export function newRunId(prefix = 'run') {
  return prefix + '-' + Date.now().toString(36) + '-' + randomBytes(3).toString('hex')
}

export function createRunStore({ file, max = 200, log = () => {} }) {
  let cache = null

  function load() {
    if (cache) return cache
    try {
      const parsed = JSON.parse(fs.readFileSync(file, 'utf8'))
      cache = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {}
    } catch (e) {
      cache = {}
    }
    return cache
  }

  function save() {
    try {
      fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 })
      const tmp = file + '.tmp.' + process.pid + '.' + Math.random().toString(36).slice(2, 8)
      fs.writeFileSync(tmp, JSON.stringify(load(), null, 2) + '\n', { mode: 0o600 })
      fs.renameSync(tmp, file)
    } catch (e) {
      log('runs save failed: ' + (e && e.message ? e.message : e))
    }
  }

  function prune() {
    const all = load()
    const ids = Object.keys(all)
    if (ids.length <= max) return
    const sorted = ids.map((id) => all[id]).sort((a, b) => Date.parse(a.startedAt || 0) - Date.parse(b.startedAt || 0))
    let excess = ids.length - max
    for (const r of sorted) {
      if (excess <= 0) break
      if (r.state === 'accepted' || r.state === 'pending' || r.state === 'running') continue
      delete all[r.runId]
      excess--
    }
  }

  return {
    add(run) {
      const all = load()
      all[run.runId] = { ...run }
      prune()
      save()
      return all[run.runId]
    },
    update(id, patch) {
      const all = load()
      if (!all[id]) return null
      all[id] = { ...all[id], ...patch, updatedAt: new Date().toISOString() }
      save()
      return all[id]
    },
    get(id) { return load()[id] || null },
    list() {
      return Object.values(load()).sort((a, b) => Date.parse(b.startedAt || 0) - Date.parse(a.startedAt || 0))
    },
    size() { return Object.keys(load()).length },
  }
}
