#!/usr/bin/env bash
# Прогон симуляции на сервере в ОТДЕЛЬНЫХ контейнерах. Прод (frunze-travel-*) не трогает:
# своя сеть frunze-sim, своя база sim-db (postgres:16-alpine, данные в tmpfs), лимиты CPU/RAM.
#
#   ./run_server.sh dry  30      # заглушка LLM, $0
#   ./run_server.sh live 30      # живая модель: нужен /root/frunze-sim/sim.env (OPENROUTER_API_KEY,
#                                #   TOURVISOR_LOGIN, TOURVISOR_PASS), потолок SIM_BUDGET_USD
set -euo pipefail
MODE=${1:-dry}; DAYS=${2:-30}
ROOT=/root/frunze-sim
SRC=${SIM_SRC:-$ROOT/src}   # SIM_SRC — каталог с правкой app/ поверх образа прода
OUT=$ROOT/out-$MODE-$(date -u +%Y%m%d-%H%M)
mkdir -p "$OUT" && chmod a+rwx "$OUT"
cp "$ROOT/prod_flags.txt" "$OUT/prod_flags.txt" || { echo "нет $ROOT/prod_flags.txt — снимок тумблеров прода обязателен"; exit 2; }

cleanup() { docker rm -f sim-app sim-db >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker network inspect frunze-sim >/dev/null 2>&1 || docker network create frunze-sim >/dev/null
docker rm -f sim-db sim-app >/dev/null 2>&1 || true
docker run -d --name sim-db --network frunze-sim --cpus 0.5 --memory 768m \
  --tmpfs /var/lib/postgresql/data:rw,size=1g \
  -e POSTGRES_USER=sim -e POSTGRES_PASSWORD=sim -e POSTGRES_DB=sim postgres:16-alpine >/dev/null
for i in $(seq 1 30); do docker exec sim-db pg_isready -U sim >/dev/null 2>&1 && break; sleep 1; done

# образ пересобирается каждый раз: после деплоя frunze-travel-app:latest уже другой
printf 'FROM frunze-travel-app:latest\nUSER root\nRUN pip install --no-cache-dir time-machine==2.*\n' \
  | docker build -q -t frunze-sim:latest - >/dev/null

ENVF=()
EXTRA=(-e SIM_LLM=stub)
if [ "$MODE" = live ]; then
  [ -f "$ROOT/sim.env" ] || { echo "нет $ROOT/sim.env"; exit 2; }
  ENVF=(--env-file "$ROOT/sim.env")
  EXTRA=(-e SIM_LLM=live -e SIM_BUDGET_USD="${SIM_BUDGET_USD:?задай SIM_BUDGET_USD явно}" -e SIM_LIVE_TOURVISOR="${SIM_LIVE_TOURVISOR:-20}")
fi

docker run --rm --name sim-app --network frunze-sim --cpus 1.5 --memory 2g \
  -v "$SRC":/sim:ro -v "$OUT":/out -w /sim "${ENVF[@]}" "${EXTRA[@]}" \
  -e SIM_DATABASE_URL=postgresql+asyncpg://sim:sim@sim-db:5432/sim \
  -e PYTHONDONTWRITEBYTECODE=1 -e SIM_EXTRA_FLAGS="${SIM_EXTRA_FLAGS:-}" \
  -e SIM_PROD_FLAGS_FILE=/out/prod_flags.txt \
  frunze-sim:latest nice -n 10 python scripts/sim/run_month.py --days "$DAYS" --out /out \
  > "$OUT/stdout.txt" 2> "$OUT/stderr.txt" || echo "EXIT=$?" >> "$OUT/stdout.txt"
echo "$OUT"
