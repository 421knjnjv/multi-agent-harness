// 远端 shell 单引号转义（兼容原 index.js 行为）。
export function q(value) {
  return "'" + String(value).replace(/'/g, "'\\''") + "'"
}
