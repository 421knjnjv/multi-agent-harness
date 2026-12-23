#!/usr/bin/env node
// Capability contract check：packaging/发布前校验版本、工具表、profile、
// 路由与文档是否一致。失败时非零退出，避免把漂移的包打出去。
import fs from 'node:fs'
import path from 'node:path'
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { PROFILES, CODEX_LAYERS, CLAUDE_ROUTE } from '../lib/profiles.js'
import { VERSION } from '../index.js'
import { renderCapabilities } from './render-capabilities.js'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const read = (rel) => fs.readFileSync(path.join(root, rel), 'utf8')

const pkg = JSON.parse(read('package.json'))
const caps = JSON.parse(read('capabilities.json'))
const indexSrc = read('index.js')
const readme = read('README.md')

assert.equal(caps.schema, 1, 'capabilities schema must be 1')
assert.equal(caps.plugin, 'dsh-server-link', 'capabilities plugin name')
assert.equal(caps.version, VERSION, 'capabilities version must match index VERSION')
assert.equal(pkg.version, VERSION, 'package version must match index VERSION')
assert.equal(pkg.name, caps.plugin, 'package name must match capabilities plugin')

const tools = [...indexSrc.matchAll(/name:\s*'(server_[a-z_]+)'/g)].map((m) => m[1])
assert.equal(new Set(tools).size, tools.length, 'duplicate tool registrations')
assert.deepEqual([...tools].sort(), [...caps.tools].sort(), 'capabilities tools must match index registrations')
assert.equal(tools.length, 17, 'expected 17 tools')

assert.deepEqual(caps.profiles, PROFILES, 'capabilities profiles drift from lib/profiles.js')
assert.deepEqual(caps.codexLayers, CODEX_LAYERS, 'capabilities codexLayers drift from lib/profiles.js')
assert.deepEqual(caps.claude, CLAUDE_ROUTE, 'capabilities claude route drift from lib/profiles.js')

assert.equal(caps.proxy.fallbackEnabled, false, 'proxy fallback must stay disabled')
assert.equal(caps.proxy.env, 'PROXY_URL', 'proxy env contract must be PROXY_URL')
assert.equal(caps.notifications.default, 'status-only', 'notification default must be status-only')
assert.equal(caps.notifications.hookEnv, 'HARNESS_NOTIFY_CMD', 'notification hook env must be HARNESS_NOTIFY_CMD')
assert.ok(caps.metrics && typeof caps.metrics.file === 'string' && Array.isArray(caps.metrics.fields), 'metrics contract missing')
assert.ok(Array.isArray(caps.modules) && caps.modules.length > 0, 'module inventory missing')
for (const mod of caps.modules) {
  assert.ok(fs.existsSync(path.join(root, mod)), `module inventory points at missing file: ${mod}`)
}
const libFiles = fs.readdirSync(path.join(root, 'lib')).filter((n) => n.endsWith('.js')).map((n) => 'lib/' + n).sort()
assert.deepEqual(libFiles, caps.modules.filter((m) => m.startsWith('lib/')).sort(), 'module inventory must cover lib/*.js')

for (const rel of ['lib', 'capabilities.json']) {
  assert.ok(Array.isArray(pkg.files) && pkg.files.includes(rel), `package files must include ${rel}`)
}
assert.ok(readme.includes(`v${VERSION}`), 'README version must match package version')
for (const name of Object.keys(PROFILES)) {
  assert.ok(readme.includes(name), `README must document profile ${name}`)
}
assert.ok(readme.includes('PROXY_URL'), 'README must document PROXY_URL')
assert.ok(readme.includes('status-only'), 'README must document status-only notifications')
assert.ok(readme.includes(renderCapabilities(caps)), 'README capability block must match capabilities.json; run npm run render-capabilities')

console.log(`CAPABILITY CONTRACT OK version=${VERSION} tools=${tools.length} profiles=${Object.keys(PROFILES).length}`)
