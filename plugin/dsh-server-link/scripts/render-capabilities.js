#!/usr/bin/env node
// 从 capabilities.json 生成 README 中的能力说明块，避免多处手写漂移。
// 用法：node scripts/render-capabilities.js [--write]
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
export const CAP_BEGIN = '<!-- CAPABILITIES:BEGIN -->'
export const CAP_END = '<!-- CAPABILITIES:END -->'

export function renderCapabilities(caps) {
  const lines = []
  lines.push(CAP_BEGIN)
  lines.push('> 本块由 `capabilities.json` 生成，不要手改；`npm run check-capabilities` / `prepack` 会校验。')
  lines.push('')
  lines.push('- 插件版本：`' + caps.version + '`')
  lines.push('- 工具（' + caps.tools.length + '）：`' + caps.tools.join('`、`') + '`')
  lines.push('- 执行 profile：' + Object.keys(caps.profiles).map((p) => '`' + p + '`').join('、'))
  for (const [name, route] of Object.entries(caps.codexLayers)) {
    lines.push('- Codex `' + name + '`：`' + route.wrapper + '` · model=`' + route.model + '` · seat=' + (route.seat ? '`' + route.seat + '`' : '无票') + ' · context=' + route.contextWindow)
  }
  lines.push('- Claude：`' + caps.claude.wrapper + '` · model=`' + caps.claude.model + '` · seat=`' + caps.claude.seat + '`')
  const proxyLabel = caps.proxy.defaultUrl ? '`' + caps.proxy.defaultUrl + '`' : '未默认启用（经 `' + caps.proxy.env + '` 配置）'
  lines.push('- 代理：' + proxyLabel + '（fallbackEnabled=' + caps.proxy.fallbackEnabled + '）')
  lines.push('- 通知默认：`' + caps.notifications.default + '`（hookEnv=`' + caps.notifications.hookEnv + '`，redaction=' + caps.notifications.redaction + '）')
  if (caps.metrics) {
    lines.push('- 指标：`' + caps.metrics.file + '` · 字段 ' + caps.metrics.fields.map((f) => '`' + f + '`').join('、') + ' · token=' + caps.metrics.tokenEstimate)
  }
  lines.push(CAP_END)
  return lines.join('\n')
}

function main() {
  const caps = JSON.parse(fs.readFileSync(path.join(root, 'capabilities.json'), 'utf8'))
  const rendered = renderCapabilities(caps)
  if (process.argv.includes('--write')) {
    const readmePath = path.join(root, 'README.md')
    const readme = fs.readFileSync(readmePath, 'utf8')
    const begin = readme.indexOf(CAP_BEGIN)
    const end = readme.indexOf(CAP_END)
    if (begin === -1 || end === -1 || end < begin) throw new Error('README 缺少 CAPABILITIES 标记块')
    const next = readme.slice(0, begin) + rendered + readme.slice(end + CAP_END.length)
    fs.writeFileSync(readmePath, next)
    console.log('README capability block updated')
    return
  }
  process.stdout.write(rendered + '\n')
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) main()
