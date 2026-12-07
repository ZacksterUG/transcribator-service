#!/usr/bin/env bash
# Серии прогонов. Каждый прогон: 10 с прогрев + 30 с замер, перед прогоном целевой контейнер перезапускается.
# Перед первым запуском: ./setup.sh
#   ./suite.sh gw [метка]            шлюз: heartbeat@64, get@16/64/256, post@16/64 (результаты results/<метка>-*.json)
#   ./suite.sh ref <имя> [...]        эталонные реализации (go|fastapi|flask|rust|cpp): get@16/64/256
set -euo pipefail
cd "$(dirname "$0")"
MODE=${1:-gw}

run() { # имя, target, сценарий, VUs, перезапускаемый сервис
  echo "=== $1"
  RESTART="$5" ./bench.sh "$1" "$2" "$3" "$4" 30s 2>&1 | grep -E "rps|exit code" || true
}

if [ "$MODE" = gw ]; then
  TAG=${2:-gw}
  URL=http://api-gateway:10000
  run "$TAG-heartbeat-64" "$URL" heartbeat 64 api-gateway
  for v in 16 64 256; do run "$TAG-get-$v" "$URL" get "$v" api-gateway; done
  for v in 16 64; do run "$TAG-post-$v" "$URL" post "$v" api-gateway; done
else
  shift
  for r in "$@"; do
    for v in 16 64 256; do run "ref-$r-get-$v" "http://ref-$r:8080" get "$v" "ref-$r"; done
  done
fi
