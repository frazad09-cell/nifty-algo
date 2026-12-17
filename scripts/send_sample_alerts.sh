#!/usr/bin/env bash
# Send the sample alerts to a running app.
#   BASE_URL=http://127.0.0.1:8000 SECRET=<route-secret> ./scripts/send_sample_alerts.sh
#   BASE_URL=https://<subdomain>.duckdns.org SECRET=<route-secret> ./scripts/send_sample_alerts.sh
set -euo pipefail
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
INDICATOR="${INDICATOR:-nifty_signal}"
: "${SECRET:?set SECRET to the route secret shown in Settings}"
cd "$(dirname "$0")/.."

post() {
  local label="$1" url="$2" file="$3"
  printf '%-16s ' "$label"
  curl -sS -w '  (HTTP %{http_code})\n' -X POST "$url" \
    -H 'Content-Type: application/json' --data-binary "@$file"
}

post "Chartink CE"    "$BASE_URL/webhooks/chartink/$INDICATOR/$SECRET?side=C"   samples/chartink_ce.json
post "Chartink PE"    "$BASE_URL/webhooks/chartink/$INDICATOR/$SECRET?side=P"   samples/chartink_pe.json
post "TradingView CE" "$BASE_URL/webhooks/tradingview/$INDICATOR/$SECRET"       samples/tradingview_ce.json
post "TradingView PE" "$BASE_URL/webhooks/tradingview/$INDICATOR/$SECRET"       samples/tradingview_pe.json
post "Invalid (400)"  "$BASE_URL/webhooks/chartink/$INDICATOR/$SECRET?side=C"   samples/invalid_misaligned_chartink.json
