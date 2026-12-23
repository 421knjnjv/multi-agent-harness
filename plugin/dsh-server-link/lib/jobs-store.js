// 后台 job 的本地持久化存储（jobs.json）。保留原 index.js 的裁剪策略：
// 超过 max 时按 startedAt 从旧到新删，24 小时内启动且未标记结束的视为可能仍在跑，不删。
import fs from 'node:fs'

export function createJobStore({ file, max = 50, ensureDir = () => {} }) {
  function load() {
    try {
      const parsed = JSON.parse(fs.readFileSync(file, 'utf8'))
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {}
    } catch (e) {
      return {}
    }
  }

  function save(jobs) {
    ensureDir()
    fs.writeFileSync(file, JSON.stringify(jobs, null, 2) + '\n', { mode: 0o600 })
  }

  function add(job) {
    const jobs = load()
    jobs[job.id] = job
    const all = Object.keys(jobs)
    if (all.length > max) {
      const sorted = all.map((id) => jobs[id]).sort((a, b) => new Date(a.startedAt || 0) - new Date(b.startedAt || 0))
      const dayAgo = Date.now() - 24 * 3600 * 1000
      let excess = all.length - max
      for (const old of sorted) {
        if (excess <= 0) break
        if (!old.stoppedAt && Date.parse(old.startedAt || 0) > dayAgo) continue
        delete jobs[old.id]
        excess--
      }
    }
    save(jobs)
    return job
  }

  return { load, save, add }
}
