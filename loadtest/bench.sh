#!/usr/bin/env bash
# Прогон одного сценария нагрузки (стенд должен быть подготовлен: ./setup.sh):
#   ./bench.sh <имя-замера> <target-url> <heartbeat|get|post> <VUs> [длительность, по умолчанию 30s]
# Результат: results/<имя>.json (RPS, перцентили), results/stats-<имя>.tsv (CPU/память контейнеров во время теста).
set -euo pipefail
cd "$(dirname "$0")"
export MSYS_NO_PATHCONV=1   # Git Bash: не превращать /scripts/... в C:/Program Files/Git/...
NAME=$1; TARGET=$2; SCN=$3; VUS=$4; DUR=${5:-30s}
JOB_ID=$(tr -d '\r\n' < results/.job_id.txt)
# RESTART=<compose-сервис> перезапускает контейнер перед прогоном (чистое состояние памяти)
if [ -n "${RESTART:-}" ]; then docker compose restart "$RESTART" > /dev/null; sleep 4; fi

docker compose exec -T db psql -U postgres -d transcription_db -q -c "truncate audit.access_logs" > /dev/null
( while true; do
    docker stats --no-stream --format '{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}' 2>/dev/null >> "results/stats-$NAME.tsv"
    sleep 2
  done ) &
SAMPLER=$!
set +e
docker compose run --rm -T -e TARGET="$TARGET" -e SCENARIO="$SCN" -e VUS="$VUS" -e DURATION="$DUR" \
  -e JOB_ID="$JOB_ID" -e OUT="/results/$NAME.json" k6 run /scripts/scenario.js
RC=$?
set -e
kill "$SAMPLER" 2>/dev/null || true
echo "k6 exit code: $RC (99 = порог по ошибкам не пройден)"
