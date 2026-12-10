#!/usr/bin/env bash
# Серверная половина CI (VPS рядом с продом). Кладётся в /root/frunze-ci/bin/ из
# scripts/ci/ локальным vps.sh; из архива тестируемого коммита НЕ исполняется.
#
#   runner.sh start  <full|pg|ui> <sha>   поставить прогон в очередь (общая, по одному)
#   runner.sh status [sha]                 последние прогоны; код: 0 ok, 1 fail, 2 идёт, 3 нет
#   runner.sh clean  <sha>                 убрать распакованный код (итоги остаются)
#   runner.sh _job   <mode> <sha> <run>    внутреннее: сам прогон
#
# Правила: аргументы — только из белого списка/hex; лимиты зашиты; сеть контейнеров
# none (pg: тесты в сети контейнера базы, у базы сети нет); итоги в $RUNS/<run>/ — вне
# кода коммита; прод-контейнеры (frunze-travel-*) не трогаются ни одной командой.
set -euo pipefail

ROOT=/root/frunze-ci
RUNS=$ROOT/runs
IMAGE=frunze-ci:py312
UI_IMAGE=frunze-ci:ui
LOCK=$ROOT/ci.lock

die() { echo "runner: $*" >&2; exit 64; }
check_sha() { [[ "${1:-}" =~ ^[0-9a-f]{8,40}$ ]] || die "плохой sha"; }
check_mode() { [[ "${1:-}" =~ ^(full|pg|ui)$ ]] || die "плохой режим"; }

job() {
  local mode=$1 sha=$2 run=$3 dir=$ROOT/t-$2 out=$RUNS/$3 rc=0 pgid=""
  cleanup() {
    docker rm -f "ci-$run" >/dev/null 2>&1 || true
    [ -n "$pgid" ] && docker rm -f -v "$pgid" >/dev/null 2>&1 || true
  }
  trap cleanup EXIT
  echo QUEUED > "$out/state"
  exec 9>"$LOCK"; flock 9                     # одна тяжёлая работа за раз на весь сервер
  echo RUNNING > "$out/state"; date -u +%FT%TZ > "$out/started"
  [ -d "$dir" ] || { echo "нет кода $dir" > "$out/log.txt"; rc=3; }
  if [ $rc -eq 0 ]; then
    case $mode in
      full)
        docker run --rm --no-healthcheck --name "ci-$run" --network none --cpus 3 --memory 3g \
          --memory-swap 3g --pids-limit 512 -v "$dir:/app" -w /app -e PYTHONDONTWRITEBYTECODE=1 \
          --entrypoint nice "$IMAGE" -n 10 python -m pytest tests -q -p no:cacheprovider -n 3 \
          > "$out/log.txt" 2>&1 || rc=$?
        ;;
      pg)
        pgid=$(docker run -d --no-healthcheck --name "ci-$run-db" --network none --cpus 1 \
          --memory 512m --memory-swap 512m --tmpfs /var/lib/postgresql/data:size=512m \
          -e POSTGRES_PASSWORD=ci -e POSTGRES_DB=ci postgres:16)
        for _ in $(seq 60); do docker exec "$pgid" pg_isready -U postgres >/dev/null 2>&1 && break; sleep 1; done
        mapfile -t files < <(cd "$dir" && grep -rl --include='*.py' TEST_POSTGRES_DSN tests | sort)
        [ ${#files[@]} -gt 0 ] || { echo "нет PG-тестов" > "$out/log.txt"; rc=5; }
        if [ $rc -eq 0 ]; then
          docker run --rm --no-healthcheck --name "ci-$run" --network "container:$pgid" --cpus 2 \
            --memory 2g --memory-swap 2g --pids-limit 512 -v "$dir:/app" -w /app \
            -e PYTHONDONTWRITEBYTECODE=1 \
            -e TEST_POSTGRES_DSN=postgresql+asyncpg://postgres:ci@127.0.0.1:5432/ci \
            --entrypoint python "$IMAGE" -m pytest "${files[@]}" -q -p no:cacheprovider -rs \
            > "$out/log.txt" 2>&1 || rc=$?
        fi
        ;;
      ui)
        mkdir -p "$out/ui" && chmod 777 "$out/ui"
        docker run --rm --no-healthcheck --name "ci-$run" --network none --cpus 2 --memory 2g \
          --memory-swap 2g --pids-limit 1024 --shm-size 512m -v "$dir:/app:ro" -v "$out/ui:/out" \
          -w /app -e PYTHONDONTWRITEBYTECODE=1 \
          -e STAND_ON=reports_money_enabled,contract_print_enabled \
          --entrypoint bash "$UI_IMAGE" -c '
            python -u scripts/onboarding/stand.py > /out/stand.log 2>&1 &
            for _ in $(seq 120); do
              python -c "import socket; socket.create_connection((\"127.0.0.1\", 8111), 1)" 2>/dev/null && break
              sleep 1
            done
            python scripts/ci/ui_sweep.py --out /out' > "$out/log.txt" 2>&1 || rc=$?
        ;;
    esac
  fi
  echo "EXIT $rc" >> "$out/log.txt"
  echo "$rc" > "$out/rc"; date -u +%FT%TZ > "$out/finished"
  echo DONE > "$out/state"
}

cmd=${1:-status}
case $cmd in
  start)
    check_mode "${2:-}"; check_sha "${3:-}"
    mode=$2; sha=$3; run=$mode-$sha-$(date -u +%Y%m%d%H%M%S)
    [ -d "$ROOT/t-$sha" ] || die "код $sha не отправлен"
    mkdir -p "$RUNS/$run"
    nohup "$0" _job "$mode" "$sha" "$run" > "$RUNS/$run/runner.log" 2>&1 < /dev/null &
    echo "$run"
    ;;
  _job)
    check_mode "${2:-}"; check_sha "${3:-}"
    [[ "${4:-}" =~ ^(full|pg|ui)-[0-9a-f]{8,40}-[0-9]{14}$ ]] || die "плохой run"
    job "$2" "$3" "$4"
    ;;
  status)
    filter=${2:-}; [ -z "$filter" ] || check_sha "$filter"
    fail=0; running=0; ok=0
    for r in $(ls -1t "$RUNS" 2>/dev/null | grep -- "-${filter}" | head -9); do
      st=$(cat "$RUNS/$r/state" 2>/dev/null || echo "?")
      rc=$(cat "$RUNS/$r/rc" 2>/dev/null || echo "-")
      sum=$(grep -E 'passed|failed|UI-обход' "$RUNS/$r/log.txt" 2>/dev/null | tail -1 || true)
      echo "$r  $st  rc=$rc  $sum"
      if [ "$st" != DONE ]; then running=1; elif [ "$rc" = 0 ]; then ok=1; else fail=1; fi
    done
    if [ $fail = 1 ]; then worst=1; elif [ $running = 1 ]; then worst=2; elif [ $ok = 1 ]; then worst=0; else worst=3; fi
    exit $worst
    ;;
  clean)
    check_sha "${2:-}"
    if grep -lsx -e QUEUED -e RUNNING "$RUNS"/*-"$2"-*/state >/dev/null; then die "есть активный прогон $2"; fi
    rm -rf -- "$ROOT/t-$2"; echo "убран код $2; итоги в $RUNS"
    ;;
  *) die "команда: start|status|clean" ;;
esac
