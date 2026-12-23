// 轻量本地指标（JSONL，append-only，按工具调用记录）：
// durationMs / outcome / retryNeeded / tokenEstimate（仅 agent 工具，bytes/4 估算）。
// 不记录 prompt、输出正文或凭证；错误片段由调用方脱敏后写入。
import fs from 'node:fs'
import path from 'node:path'

export function classifyToolOutcome(text) {
  return /状态未知|exit=unknown/.test(String(text || '')) ? 'unknown' : 'ok'
}

export function estimateTokens(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return 0
  return Math.ceil(bytes / 4)
}

export function createMetricsStore({ file, maxBytes = 2 * 1024 * 1024, log = () => {} }) {
  function append(record) {
    const rec = { ts: new Date().toISOString(), ...record }
    try {
      fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 })
      if (fs.existsSync(file)) {
        try {
          if (fs.statSync(file).size > maxBytes) fs.renameSync(file, file + '.1')
        } catch (e) { /* 轮换失败不阻塞记录 */ }
      }
      fs.appendFileSync(file, JSON.stringify(rec) + '\n', { mode: 0o600 })
    } catch (e) {
      log('metrics append failed: ' + (e && e.message ? e.message : e))
    }
    return rec
  }

  function recent(limit = 200) {
    try {
      const lines = fs.readFileSync(file, 'utf8').split('\n').filter(Boolean)
      const out = []
      for (const line of lines.slice(-limit)) {
        try { out.push(JSON.parse(line)) } catch (e) { /* 跳过损坏行 */ }
      }
      return out
    } catch (e) {
      return []
    }
  }

  function summary({ windowMs = 24 * 3600 * 1000, now = Date.now(), limit = 5000 } = {}) {
    const rows = recent(limit).filter((r) => Date.parse(r.ts || 0) >= now - windowMs)
    const byOutcome = { ok: 0, error: 0, unknown: 0 }
    const byTool = {}
    let durationSum = 0
    let durationCount = 0
    let maxDurationMs = 0
    let tokenEstimateTotal = 0
    let tokenEstimateSamples = 0
    let retryNeeded = 0
    for (const r of rows) {
      if (r.outcome in byOutcome) byOutcome[r.outcome] += 1
      if (r.tool) byTool[r.tool] = (byTool[r.tool] || 0) + 1
      if (Number.isFinite(r.durationMs)) {
        durationSum += r.durationMs
        durationCount += 1
        maxDurationMs = Math.max(maxDurationMs, r.durationMs)
      }
      if (Number.isFinite(r.tokenEstimate)) {
        tokenEstimateTotal += r.tokenEstimate
        tokenEstimateSamples += 1
      }
      if (r.retryNeeded) retryNeeded += 1
    }
    return {
      windowMs,
      total: rows.length,
      ok: byOutcome.ok,
      error: byOutcome.error,
      unknown: byOutcome.unknown,
      retryNeeded,
      avgDurationMs: durationCount ? Math.round(durationSum / durationCount) : 0,
      maxDurationMs,
      tokenEstimateTotal,
      tokenEstimateSamples,
      byTool,
    }
  }

  return { file, append, recent, summary }
}
