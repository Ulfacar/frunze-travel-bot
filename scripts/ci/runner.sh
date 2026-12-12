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

# Состояние прогона — глобальное: финализатор срабатывает и после выхода из job().
RUN=""; OUT=""; PGID=""; RC=""; CHILD=""
finalize() {
  local code=$?
  # Повторный сигнал не обрывает уборку (ревью Codex 11.12): она ограничена по времени,
  # а итог уже определён первым сигналом.
  trap '' TERM INT HUP
  [ -n "$RUN" ] || return 0
  [ -n "$RC" ] || RC=$code; [ "$RC" != 0 ] || [ $code = 0 ] || RC=$code
  stop_child
  rm -rf "$OUT/pgcfg" 2>/dev/null || true      # пароль CI-базы не остаётся при обрыве
  # Итог фиксируется ДО уборки: зависшая уборка не оставит прогон без rc.
  echo "EXIT $RC" >> "$OUT/log.txt"
  echo "$RC" > "$OUT/rc"; date -u +%FT%TZ > "$OUT/finished"
  echo DONE > "$OUT/state"
  timeout -k 30 90 docker rm -f "ci-$RUN" >/dev/null 2>&1 || true
  # База — по заранее известному имени: ID мог не вернуться, а контейнер уже создан.
  # «Нет такого контейнера» (full/ui) — норма; любая другая ошибка — в лог.
  local msg
  if ! msg=$(timeout -k 30 90 docker rm -f -v "ci-$RUN-db" 2>&1) \
     && ! grep -q "No such container" <<<"$msg"; then
    echo "уборка: не удалён контейнер базы ci-$RUN-db: ${msg:0:200}" >> "$OUT/log.txt"
  fi
}
# Прерывание — никогда не успех.
on_signal() { RC=${RC:-}; [ -n "$RC" ] && [ "$RC" != 0 ] || RC=$1; exit "$1"; }
trap 'on_signal 143' TERM; trap 'on_signal 130' INT; trap 'on_signal 129' HUP

# Прогон: потолок времени и размера лога, чтобы зависание не держало очередь,
# а разросшийся лог не съел общий с продом диск.
# Прогон идёт в фоне СВОЕЙ группой процессов (setsid), а скрипт ждёт его через `wait`:
# bash обрабатывает trap только между командами, и сигнал во время 75-минутного
# `docker run` ждал бы его конца (11.12.2026). `wait` сигнал прерывает сразу.
capped() {  # capped <секунды> <команда...>
  local secs=$1; shift
  set +e
  # Сигнал между `&` и `CHILD=$!` только запоминаем: иначе уборка не знала бы, кого
  # гасить. Замок очереди (fd 9) фоновому прогону не передаём.
  local pending=""
  trap 'pending=143' TERM; trap 'pending=130' INT; trap 'pending=129' HUP
  # `timeout --foreground`: без него timeout уходит в СВОЮ группу и гашение группы
  # прогона его не задевает (проверено 11.12). Сама работа — в контейнере, его
  # добивает `docker rm -f` в finalize.
  setsid bash -c 'out=$1; secs=$2; shift 2
    timeout --foreground --kill-after=60 "$secs" "$@" 2>&1 | head -c 104857600 > "$out"
    exit "${PIPESTATUS[0]}"' capped "$OUT/log.txt" "$secs" "$@" 9>&- &
  CHILD=$!
  trap 'on_signal 143' TERM; trap 'on_signal 130' INT; trap 'on_signal 129' HUP
  [ -z "$pending" ] || on_signal "$pending"
  wait "$CHILD"; local rc=$?
  CHILD=""
  set -e
  return "$rc"
}

# Погасить фоновый прогон ЦЕЛИКОМ (группа: timeout, команда, head) и дождаться, пока
# не останется ни одного процесса: 20 с мягко, потом жёстко. Повтор в цикле ловит и
# процессы, родившиеся после первого сигнала. Только после этого пишется EXIT: живой
# `head` иначе мог бы затереть маркер (ревью Codex 11.12). Хвост лога прерванного
# прогона при этом может не дописаться — это допустимо.
stop_child() {
  local c=$CHILD i sig
  [ -n "$c" ] || return 0
  for i in $(seq 30); do
    kill -0 -- "-$c" 2>/dev/null || kill -0 "$c" 2>/dev/null || return 0
    if [ "$i" -le 20 ]; then sig=TERM; else sig=KILL; fi
    kill -s "$sig" -- "-$c" 2>/dev/null || kill -s "$sig" "$c" 2>/dev/null || true
    sleep 1
  done
  echo "уборка: фоновый прогон $c не завершился за 30 с" >> "$OUT/log.txt"
}

job() {
  local mode=$1 sha=$2 dir=$ROOT/t-$2
  RUN=$3; OUT=$RUNS/$3
  trap finalize EXIT
  # Одна тяжёлая работа за раз на весь сервер. Короткими попытками, а не одним
  # блокирующим flock: bash обрабатывает trap только между командами.
  exec 9>"$LOCK"; until flock -w 5 9; do :; done
  echo RUNNING > "$OUT/state"; date -u +%FT%TZ > "$OUT/started"
  [ -d "$dir" ] || { echo "нет кода $dir" > "$OUT/log.txt"; RC=3; return; }
  case $mode in
    full)
      capped 9000 docker run --rm --log-driver none --no-healthcheck --name "ci-$RUN" --network none --cpus 3 \
        --memory 3g --memory-swap 3g --pids-limit 512 -v "$dir:/app" -w /app \
        -e PYTHONDONTWRITEBYTECODE=1 -e FRUNZE_CI=1 --entrypoint nice "$IMAGE" -n 10 \
        python -m pytest tests -q -p no:cacheprovider -n 3 && RC=0 || RC=$?
      ;;
    pg)
      # Один изолированный PG16 на loopback контейнера, порт 55971: так его принимают и
      # тесты с TEST_POSTGRES_DSN, и модули *_postgres.py (FRUNZE_LOCAL_PG_CONNECTION —
      # они требуют 127.0.0.1:55971, роль local_rehearsal с CREATEDB, базу postgres).
      local pw; pw=$(openssl rand -hex 32)
      PGID=$(timeout -k 30 120 docker run -d --log-driver none --no-healthcheck --name "ci-$RUN-db" --network none --cpus 1 \
        --memory 1536m --memory-swap 1536m --pids-limit 256 \
        --tmpfs /var/lib/postgresql/data:size=1g \
        -e POSTGRES_PASSWORD="$pw" -e POSTGRES_DB=ci -e POSTGRES_HOST_AUTH_METHOD=scram-sha-256 \
        -e POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 postgres:16 \
        postgres -p 55971 -c listen_addresses=127.0.0.1 -c shared_buffers=128MB -c autovacuum=off)
      local ready=0
      for _ in $(seq 60); do
        timeout -k 5 10 docker exec "$PGID" pg_isready -h 127.0.0.1 -p 55971 -U postgres >/dev/null 2>&1 && { ready=1; break; }; sleep 1
      done
      [ $ready = 1 ] || { echo "postgres не поднялся" > "$OUT/log.txt"; RC=4; return; }
      timeout -k 5 30 docker exec -e PGPASSWORD="$pw" "$PGID" psql -h 127.0.0.1 -p 55971 -U postgres -qc \
        "CREATE ROLE local_rehearsal LOGIN CREATEDB NOSUPERUSER NOCREATEROLE PASSWORD '$pw'" >/dev/null \
        || { echo "роль local_rehearsal не создана" > "$OUT/log.txt"; RC=4; return; }
      mkdir -p "$OUT/pgcfg"
      printf '{"host":"127.0.0.1","port":55971,"user":"local_rehearsal","password":"%s","database":"postgres"}' \
        "$pw" > "$OUT/pgcfg/c.json"
      # Тесты восстановления пишут копии рядом с файлом подключения и в runs/.
      chmod 1777 "$OUT/pgcfg"; chmod 644 "$OUT/pgcfg/c.json"
      # Тесты с TEST_POSTGRES_DSN делят базу ci (миграции вверх/вниз, drop таблиц) —
      # их только последовательно; модули *_postgres.py создают свои базы — в 3 потока.
      local legacy rehearsal
      mapfile -t legacy < <(cd "$dir" && grep -rl --include='*.py' TEST_POSTGRES_DSN tests \
        | grep -v 'postgres[^/]*\.py$' | sort)
      mapfile -t rehearsal < <(cd "$dir" && ls tests/test_*postgres*.py | sort)
      [ ${#legacy[@]} -gt 0 ] && [ ${#rehearsal[@]} -gt 0 ] \
        || { echo "нет PG-тестов" > "$OUT/log.txt"; RC=5; return; }
      capped 7200 docker run --rm --log-driver none --no-healthcheck --name "ci-$RUN" --network "container:$PGID" \
        --cpus 3 --memory 3g --memory-swap 3g --pids-limit 512 -v "$dir:/app" -v "$OUT/pgcfg:/pgcfg" --tmpfs /app/runs:size=512m,mode=1777 -w /app \
        -e PYTHONDONTWRITEBYTECODE=1 -e FRUNZE_CI=1 \
        -e TEST_POSTGRES_DSN="postgresql+asyncpg://postgres:$pw@127.0.0.1:55971/ci" \
        -e FRUNZE_LOCAL_PG_CONNECTION=/pgcfg/c.json \
        --entrypoint nice "$IMAGE" -n 10 bash -c \
          'n=$1; shift; a=("${@:1:n}"); b=("${@:n+1}")
           python -m pytest "${a[@]}" -q -p no:cacheprovider -rfEs; r1=$?
           python -m pytest "${b[@]}" -q -p no:cacheprovider -n 3 -rfEs; r2=$?
           [ $r1 = 0 ] && [ $r2 = 0 ]' pg "${#legacy[@]}" "${legacy[@]}" "${rehearsal[@]}" \
        && RC=0 || RC=$?
      rm -rf "$OUT/pgcfg"
      # Пропуск «база не настроена» = PG не проверен: прогон красный, а не зелёный со skip.
      if [ "$RC" = 0 ] && grep -qE "runtime not configured|POSTGRESQL VALIDATION SKIPPED|Нет TEST_POSTGRES_DSN" "$OUT/log.txt"; then
        echo "PG-тесты пропущены: база не подключилась" >> "$OUT/log.txt"; RC=6
      fi
      ;;
    ui)
      mkdir -p "$OUT/ui" && chmod 777 "$OUT/ui"
      capped 3600 docker run --rm --log-driver none --no-healthcheck --name "ci-$RUN" --network none --cpus 2 \
        --memory 2g --memory-swap 2g --pids-limit 1024 --shm-size 512m \
        -v "$dir:/app:ro" -v "$OUT/ui:/out" -w /app -e PYTHONDONTWRITEBYTECODE=1 -e FRUNZE_CI=1 \
        -e STAND_ON=reports_money_enabled,contract_print_enabled \
        --entrypoint bash "$UI_IMAGE" -c '
          python -u scripts/onboarding/stand.py 2>&1 | head -c 20000000 > /out/stand.log &
          for _ in $(seq 120); do
            python -c "import socket; socket.create_connection((\"127.0.0.1\", 8111), 1)" 2>/dev/null && break
            sleep 1
          done
          python scripts/ci/ui_sweep.py --out /out' && RC=0 || RC=$?
      ;;
  esac
}

cmd=${1:-status}
case $cmd in
  start)
    check_mode "${2:-}"; check_sha "${3:-}"
    mode=$2; sha=$3
    exec 8>"$ROOT/admin.lock"; flock 8        # start и clean не пересекаются
    [ -d "$ROOT/t-$sha" ] || die "код $sha не отправлен"
    mkdir -p "$RUNS"
    run=$mode-$sha-$(date -u +%Y%m%d%H%M%S)-$(od -An -N4 -tx4 /dev/urandom | tr -d ' ')
    mkdir "$RUNS/$run" || die "прогон $run уже есть"
    echo QUEUED > "$RUNS/$run/state"
    # setsid, а не nohup: под nohup HUP/INT игнорируются и trap их не вернёт.
    setsid -f "$0" _job "$mode" "$sha" "$run" > "$RUNS/$run/runner.log" 2>&1 < /dev/null 8>&-
    echo "$run"
    ;;
  _job)
    check_mode "${2:-}"; check_sha "${3:-}"
    [[ "${4:-}" =~ ^(full|pg|ui)-[0-9a-f]{8,40}-[0-9]{14}-[0-9a-f]{8}$ ]] || die "плохой run"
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
    exec 8>"$ROOT/admin.lock"; flock 8
    if grep -lsx -e QUEUED -e RUNNING "$RUNS"/*-"$2"-*/state >/dev/null; then die "есть активный прогон $2"; fi
    rm -rf -- "$ROOT/t-$2"; echo "убран код $2; итоги в $RUNS"
    ;;
  *) die "команда: start|status|clean" ;;
esac
