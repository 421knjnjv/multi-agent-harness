#!/usr/bin/env bash
# 通用通知钩子示例（Webhook 实现）
#
# 契约：
#   notify-hook.example.sh "标题" "正文"
#   notify-hook.example.sh --b64 <title_b64> <body_b64>
#
# 环境变量：
#   NOTIFY_WEBHOOK_URL    必填；接收 JSON POST 的 webhook URL（例如 https://hooks.example.com/notify）
#   NOTIFY_WEBHOOK_TOKEN  可选；若设置，将作为 Authorization: Bearer <token> 发送
#
# 使用方式：
#   将本脚本复制到受控位置（chmod 700），在环境中设置 NOTIFY_WEBHOOK_URL，
#   然后将 HARNESS_NOTIFY_CMD 或 config.json 中的 notifyCommand 指向该脚本路径。
set -euo pipefail

WEBHOOK_URL="${NOTIFY_WEBHOOK_URL:-}"
if [ -z "$WEBHOOK_URL" ]; then
  echo "NOTIFY_WEBHOOK_URL is not set" >&2
  exit 1
fi

TITLE="multi-harness"
BODY=""
if [ "${1:-}" = "--b64" ]; then
  TITLE="$(printf %s "${2:-}" | base64 -d 2>/dev/null || echo 'multi-harness')"
  BODY="$(printf %s "${3:-}" | base64 -d 2>/dev/null || echo '')"
else
  TITLE="${1:-multi-harness}"
  BODY="${2:-}"
fi

python3 - "$WEBHOOK_URL" "$TITLE" "$BODY" <<'PY'
import json
import os
import sys
import time
import urllib.request

url, title, body = sys.argv[1:4]
token = os.environ.get("NOTIFY_WEBHOOK_TOKEN", "").strip()

payload = json.dumps({"title": title, "body": body}, ensure_ascii=False).encode("utf-8")
headers = {"Content-Type": "application/json"}
if token:
    headers["Authorization"] = f"Bearer {token}"

req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
last_err = None
for attempt in range(3):
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(f"OK status={resp.status}")
            sys.exit(0)
    except Exception as exc:
        last_err = exc
        if attempt < 2:
            time.sleep(2)

print(f"FAIL {type(last_err).__name__}: {str(last_err)[:120]}", file=sys.stderr)
sys.exit(1)
PY
