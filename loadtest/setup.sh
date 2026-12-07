#!/usr/bin/env bash
# Подготовка стенда с нуля (Linux, Docker Desktop; на Windows - из Git Bash):
#   1. собирает образ шлюза из ../api_gateway
#   2. поднимает PostgreSQL (миграции Liquibase), Redis, NATS JetStream, MinIO, Keycloak
#   3. создаёт поток NATS и realm/клиента/роль/пользователя Keycloak (setup_keycloak.py)
#   4. заводит тестовую задачу: её id - в results/.job_id.txt, токен - в results/.token.txt
#   5. запускает шлюз и проверяет два запроса
# После этого: ./suite.sh gw   и   ./suite.sh ref go rust cpp fastapi flask
set -euo pipefail
cd "$(dirname "$0")"
export MSYS_NO_PATHCONV=1
ROOT=$(pwd -W 2>/dev/null || pwd)
NET=gobench_default
mkdir -p results

echo "== 1/5 образ шлюза"
docker compose build api-gateway

echo "== 2/5 инфраструктура"
docker compose up -d db migrate
MID=$(docker compose ps -aq migrate)
for i in $(seq 1 120); do
  read -r st rc <<<"$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' "$MID")"
  [ "$st" = "exited" ] && break
  sleep 1
done
[ "$rc" = "0" ] || { docker compose logs migrate; exit 1; }
docker compose up -d redis nats minio keycloak

echo "== 3/5 NATS и Keycloak"
for i in $(seq 1 60); do
  docker run --rm --network $NET natsio/nats-box:latest nats --server nats:4222 stream ls >/dev/null 2>&1 && break
  sleep 1
done
docker run --rm --network $NET natsio/nats-box:latest nats --server nats:4222 stream ls 2>/dev/null | grep -q STREAM_TRANSCRIBER_ASYNC_REQUEST || \
  docker run --rm --network $NET -v "$ROOT/nats-stream.json:/s.json:ro" natsio/nats-box:latest nats --server nats:4222 stream add --config /s.json
docker run --rm --network $NET -v "$ROOT/setup_keycloak.py:/s.py:ro" python:3.12-slim python /s.py > results/.token.txt

echo "== 4/5 тестовая задача"
JOB_ID=$(docker compose exec -T db psql -U postgres -d transcription_db -tA -q -c "insert into jobs.transcription_jobs (user_id, mode, status) values (gen_random_uuid(), 'async', 'pending') returning id;" | tr -d '\r\n')
echo "$JOB_ID" > results/.job_id.txt

echo "== 5/5 шлюз и проверка"
docker compose up -d api-gateway
TOKEN=$(tr -d '\r\n' < results/.token.txt)
for i in $(seq 1 30); do
  code=$(docker run --rm --network $NET curlimages/curl:latest -s -o /dev/null -w '%{http_code}' -m 5 http://api-gateway:10000/api/heartbeat || true)
  [ "$code" = "200" ] && break
  sleep 1
done
echo "heartbeat: $code"
docker run --rm --network $NET curlimages/curl:latest -s -o /dev/null -w "статус задачи: %{http_code}\n" -H "Authorization: Bearer $TOKEN" "http://api-gateway:10000/api/async/job/$JOB_ID"
echo "готово: ./suite.sh gw"
