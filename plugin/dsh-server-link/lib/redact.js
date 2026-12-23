// 敏感信息脱敏：通知、job 摘要、运行记录都不应带出凭证。
// 只做「明显像密钥」的替换，不改普通文本。
const PATTERNS = [
  [/-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----/g, '[private key redacted]'],
  [/\b(sk-[A-Za-z0-9_-]{8,})\b/g, 'sk-***'],
  [/\b(gh[pousr]_[A-Za-z0-9]{8,})\b/g, 'gh*_***'],
  [/\b(AKIA[0-9A-Z]{12,})\b/g, 'AKIA***'],
  [/\b(xox[abprs]-[A-Za-z0-9-]{8,})\b/g, 'xox*-***'],
  [/\b(Bearer\s+)[A-Za-z0-9._~+\/=-]{8,}/gi, '$1***'],
  [/\b(api[_-]?key|access[_-]?token|token|secret|password|passwd)\b(\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,;]+)/gi, '$1$2***'],
]

export function redactSecrets(text) {
  let s = String(text ?? '')
  for (const [re, replacement] of PATTERNS) s = s.replace(re, replacement)
  return s
}

// 远端 shell 里的同口径脱敏（通知正文在服务器上生成）。
export const REDACT_SED = [
  's/(sk-|gh[pousr]_|xox[abprs]-|AKIA)[A-Za-z0-9_-]+/\\1***REDACTED***/g',
  's/((api[_-]?key|access[_-]?token|token|secret|password|passwd)[[:space:]]*[=:][[:space:]]*)[^[:space:]]+/\\1***REDACTED***/Ig',
  's/(Bearer[[:space:]]+)[A-Za-z0-9._-]+/\\1***REDACTED***/Ig',
].join('; ')
