// 输出裁剪：保留头尾，中间省略。
export function clip(text, max = 16000) {
  const value = String(text ?? '')
  if (value.length <= max) return value
  const head = Math.floor(max * 0.65)
  const tail = max - head
  return value.slice(0, head) + '\n…（省略 ' + (value.length - max) + ' 字符）…\n' + value.slice(-tail)
}
