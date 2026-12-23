// 执行结果判定：一旦请求被接受，断连/超时只能报 unknown，绝不回退重跑。

export function decideChannelOutcome(r) {
  if (!r || r.notAccepted) return { kind: 'not-accepted', runId: r && r.id, err: r && r.err }
  const runId = r.id
  if (r.timedOut) {
    if (r.pid) {
      return {
        kind: 'detached',
        runId,
        pid: r.pid,
        startTicks: r.startTicks || '',
        bootId: r.bootId || '',
        log: '/tmp/dsh-ch-' + runId + '.out',
      }
    }
    return { kind: 'unknown', runId, pid: null, reason: 'timeout-no-pid', err: r.err || '' }
  }
  if (r.channelLost || r.protocolError) {
    return {
      kind: 'unknown',
      runId,
      pid: r.pid || null,
      reason: r.protocolError ? 'protocol-error' : 'channel-lost',
      err: r.err || '',
      startTicks: r.startTicks || '',
      bootId: r.bootId || '',
    }
  }
  return {
    kind: 'done',
    runId,
    result: { out: r.out, err: r.err, code: r.code, ok: r.code === 0, killed: false, truncated: Boolean(r.truncated) },
  }
}

export function decideSshOutcome(result, markers = {}) {
  const runId = result && result.runId
  const { rcMatch, pidMatch, logFile } = markers
  if (rcMatch) {
    const code = Number(rcMatch[1])
    return { kind: 'done', runId, result: { ...result, code, ok: code === 0 && !result.killed } }
  }
  if (result && result.killed && pidMatch) {
    return { kind: 'detached', runId, pid: Number(pidMatch[1]), log: logFile || '' }
  }
  if (result && result.killed) {
    return { kind: 'unknown', runId, pid: null, reason: 'timeout-no-pid', err: result.err || '' }
  }
  return { kind: 'done', runId, result }
}

// ssh 自身断连（exit=255 + 传输错误文本）不能当成远端命令的退出码。
export function isSshTransportError(result) {
  if (!result || result.code !== 255) return false
  const err = String(result.err || '')
  return /client_loop|Broken pipe|Connection (reset|closed|refused|timed out)|ssh_exchange_identification|kex_exchange_identification|Timeout, server/i.test(err)
}
