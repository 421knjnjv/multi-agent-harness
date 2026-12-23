// 账号层可选代理健康探测与失败分类。
// 代理地址通过 PROXY_URL 环境变量或 config.json 的 proxyUrl 配置（默认留空，不启用）。
// 口径：代理不可用、账号鉴权失败、额度耗尽要能区分；任何失败都不静默回退到其他代理，
// 也不允许用中转层顶替评审席位。

import { q } from './shell.js'

export function parseProxyUrl(proxyUrl) {
  const raw = String(proxyUrl || '').trim()
  if (!raw) return null
  try {
    const u = new URL(raw)
    if (!u.hostname) return null
    const port = Number(u.port || (u.protocol === 'https:' ? 443 : 80))
    if (!Number.isInteger(port) || port <= 0 || port > 65535) return null
    return { url: raw, host: u.hostname, port, hostPort: u.hostname + ':' + port }
  } catch (e) {
    return null
  }
}

function escapeRegExp(s) {
  return String(s).replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

export function classifyCodexText(text, { proxyUrl = '' } = {}) {
  const t = String(text || '')
  const parsed = parseProxyUrl(proxyUrl)
  const proxyPattern = parsed
    ? new RegExp('代理不可用|proxy unavailable|Could not connect|ECONNREFUSED|Failed to connect|' + escapeRegExp(parsed.hostPort), 'i')
    : /代理不可用|proxy unavailable|Could not connect|ECONNREFUSED|Failed to connect/i
  if (proxyPattern.test(t)) return 'proxy_unavailable'
  if (/usage limit|rate limit|quota|too many requests|\b429\b/i.test(t)) return 'quota'
  if (/not logged in|login required|authentication|unauthorized|\b401\b|\b403\b/i.test(t)) return 'auth'
  return 'unknown'
}

// 有界健康探测：3s TCP + 8s 经代理请求；总耗时由调用方 ssh timeout 再兜底。
// 未配置 proxyUrl 时返回 unconfigured，不发起网络请求。
export function proxyHealthScript(proxyUrl = process.env.PROXY_URL || '', { probeUrl = process.env.PROXY_PROBE_URL || 'https://example.com/' } = {}) {
  const parsed = parseProxyUrl(proxyUrl)
  if (!parsed) {
    return 'printf \'__DSH_PROXY_STATUS__unconfigured\\n\'\n'
  }
  const safeHost = parsed.host.replace(/[^A-Za-z0-9._-]/g, '')
  return [
    'tcp=1',
    `timeout 3 bash -c 'exec 3<>/dev/tcp/${safeHost}/${parsed.port}' >/dev/null 2>&1 && tcp=0`,
    'printf \'__DSH_PROXY_TCP__%s\\n\' "$tcp"',
    `code=$(timeout 10 curl -sS -o /dev/null -m 8 -w '%{http_code}' -x ${q(parsed.url)} ${q(probeUrl)} 2>/dev/null || echo 000)`,
    'printf \'__DSH_PROXY_HTTP__%s\\n\' "$code"',
  ].join('\n') + '\n'
}

export function parseProxyHealth(out) {
  const text = String(out || '')
  if (/__DSH_PROXY_STATUS__unconfigured/.test(text)) {
    return { status: 'unconfigured', tcp: null, http: '000' }
  }
  const tcpM = /__DSH_PROXY_TCP__(\d)/.exec(text)
  const httpM = /__DSH_PROXY_HTTP__(\d{3})/.exec(text)
  const tcp = tcpM ? tcpM[1] === '0' : null
  const http = httpM ? httpM[1] : '000'
  let status = 'unknown'
  if (tcp === true && http === '200') status = 'ok'
  else if (tcp === false) status = 'unavailable'
  else if (tcp === true) status = 'error'
  return { status, tcp, http }
}

// 写进 agent 脚本：结束后按日志给失败分类，并输出 __DSH_CLASS__ 标记。
export function codexClassifyShell(logVar = '"$l"', { proxyUrl = '' } = {}) {
  const parsed = parseProxyUrl(proxyUrl)
  const extra = parsed ? '|' + escapeRegExp(parsed.hostPort) : ''
  return [
    'cls=ok',
    'if [ "${rc:-1}" != 0 ]; then',
    `  if grep -qiE '代理不可用|proxy unavailable|Could not connect|ECONNREFUSED|Failed to connect${extra}' ` + logVar + ' 2>/dev/null; then cls=proxy_unavailable',
    "  elif grep -qiE 'usage limit|rate limit|quota|too many requests|429' " + logVar + ' 2>/dev/null; then cls=quota',
    "  elif grep -qiE 'not logged in|login required|authentication|unauthorized|401|403' " + logVar + ' 2>/dev/null; then cls=auth',
    '  else cls=unknown; fi',
    'fi',
    'echo "__DSH_CLASS__$cls"',
  ]
}
