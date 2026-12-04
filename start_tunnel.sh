#!/bin/bash
# Cloudflare Tunnelを起動し、発行されたURLをLINEのWebhookに登録する
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"
source ./env.sh
LOG="${CF_LOG:-$SCRIPT_DIR/../cf.log}"   # 従来どおり line_gate の1つ上に置く
: > "$LOG"
cloudflared tunnel --no-autoupdate --url http://127.0.0.1:5001 > "$LOG" 2>&1 &
CF_PID=$!
CF=""
for i in $(seq 1 60); do
  CF=$(grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' "$LOG" | grep -v '//api\.' | tail -1)
  [ -n "$CF" ] && break
  sleep 2
done
if [ -z "$CF" ]; then
  echo "トンネルのURLを取得できませんでした"
  kill "$CF_PID"
  exit 1
fi
sleep 5
RES=$(curl -s -X PUT -H "Authorization: Bearer $LINE_CHANNEL_ACCESS_TOKEN" -H "Content-Type: application/json" \
  -d "{\"endpoint\":\"$CF/callback\"}" https://api.line.me/v2/bot/channel/webhook/endpoint)
echo "Webhookを登録しました: $CF/callback 応答: $RES"
wait "$CF_PID"
