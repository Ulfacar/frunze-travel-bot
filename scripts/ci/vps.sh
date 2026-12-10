#!/usr/bin/env bash
# Тяжёлые прогоны — на VPS, не на ноутбуке (распоряжение Алана 30.11 и 11.12.2026).
#
# Запускается локально (Git Bash). Код уходит на сервер как `git archive` коммита —
# рабочее дерево и неотслеживаемые файлы не уезжают. Каждый прогон — отдельный
# контейнер с лимитами CPU/RAM рядом с продом; прод-контейнеры, prod.env и прод-база
# не трогаются. Сеть контейнера тестов — none (PG-этап: внутренняя сеть без выхода).
#
#   scripts/ci/vps.sh full   [ref]   полный pytest (SQLite), ~80 мин
#   scripts/ci/vps.sh pg     [ref]   тесты с TEST_POSTGRES_DSN на чистом postgres:16
#   scripts/ci/vps.sh ui     [ref]   стенд + обход всех экранов браузером (scripts/ci/ui_sweep.py)
#   scripts/ci/vps.sh status [ref]   что идёт и итог прогонов этого коммита
#   scripts/ci/vps.sh clean  [ref]   убрать каталог и PG-контейнер прогона
#
# Итог: /root/frunze-ci/out/<mode>-<sha>.txt, последняя строка «EXIT <код>».
set -euo pipefail

HOST="${FRUNZE_SSH:-frunze}"
ROOT=/root/frunze-ci
IMAGE="${CI_IMAGE:-frunze-ci:py312}"
CPUS="${CI_CPUS:-3}"
MEM="${CI_MEM:-3g}"

mode="${1:-status}"
ref="${2:-HEAD}"
sha="$(git rev-parse --short=8 "$ref")"
dir="$ROOT/t-$sha"

ship() {
  # Код коммита -> сервер. Повторная отправка того же коммита — no-op.
  if ssh -o BatchMode=yes "$HOST" "test -d $dir"; then return; fi
  git archive --format=tar "$sha" | ssh -o BatchMode=yes "$HOST" \
    "mkdir -p $dir.tmp $ROOT/out && tar -x -C $dir.tmp && mv $dir.tmp $dir"
}

case "$mode" in
  full)
    ship
    ssh -o BatchMode=yes "$HOST" "docker rm -f ci-full-$sha >/dev/null 2>&1 || true
      out=$dir/.ci-full.txt
      nohup sh -c \"docker run --rm --no-healthcheck --name ci-full-$sha --network none --cpus $CPUS --memory $MEM \
        -v $dir:/app -w /app -e PYTHONDONTWRITEBYTECODE=1 --entrypoint nice $IMAGE -n 10 \
        python -m pytest tests -q -p no:cacheprovider -n 3 > \$out 2>&1; echo EXIT \\\$? >> \$out\" >/dev/null 2>&1 &
      echo запущен ci-full-$sha"
    ;;
  pg)
    ship
    net="ci-pg-$sha"
    ssh -o BatchMode=yes "$HOST" "set -e
      docker rm -f ci-pgdb-$sha ci-pg-$sha >/dev/null 2>&1 || true
      docker network inspect $net >/dev/null 2>&1 || docker network create --internal $net >/dev/null
      docker run -d --name ci-pgdb-$sha --network $net --memory 512m \
        -e POSTGRES_PASSWORD=ci -e POSTGRES_DB=ci postgres:16 >/dev/null
      for i in \$(seq 30); do docker exec ci-pgdb-$sha pg_isready -U postgres >/dev/null 2>&1 && break; sleep 1; done
      files=\$(grep -rl TEST_POSTGRES_DSN $dir/tests --include='*.py' | sed 's#$dir/##' | tr '\n' ' ')
      out=$dir/.ci-pg.txt
      nohup sh -c \"docker run --rm --no-healthcheck --name ci-pg-$sha --network container:ci-pgdb-$sha --cpus 2 --memory 2g \
        -v $dir:/app -w /app -e PYTHONDONTWRITEBYTECODE=1 \
        -e TEST_POSTGRES_DSN=postgresql+asyncpg://postgres:ci@127.0.0.1:5432/ci \
        --entrypoint python $IMAGE -m pytest \$files -q -p no:cacheprovider -rs > \$out 2>&1; \
        echo EXIT \\\$? >> \$out; docker rm -f ci-pgdb-$sha >/dev/null 2>&1\" >/dev/null 2>&1 &
      echo запущен ci-pg-$sha: \$files"
    ;;
  ui)
    # (pg: тесты делят сеть с контейнером базы — предохранитель conftest пускает только loopback.)
    # Стенд (SQLite, демо-данные, сеть закрыта) + обход всех экранов браузером.
    # Образ frunze-ci:ui собирается из scripts/ci/Dockerfile.ui (один раз, с сетью).
    ship
    ssh -o BatchMode=yes "$HOST" "docker rm -f ci-ui-$sha >/dev/null 2>&1 || true
      mkdir -p $ROOT/ui-$sha && chmod 777 $ROOT/ui-$sha
      out=$dir/.ci-ui.txt
      nohup sh -c \"docker run --rm --no-healthcheck --name ci-ui-$sha --network none --cpus 2 --memory 2g --shm-size 512m \
        -v $dir:/app:ro -v $ROOT/ui-$sha:/out -w /app -e PYTHONDONTWRITEBYTECODE=1 \
        -e STAND_ON=reports_money_enabled,contract_print_enabled --entrypoint sh frunze-ci:ui -c \
        'python -u scripts/onboarding/stand.py > /out/stand.log 2>&1 & \
         for i in \\\$(seq 90); do python -c \\\"import socket; socket.create_connection((chr(49)+chr(50)+chr(55)+chr(46)+chr(48)+chr(46)+chr(48)+chr(46)+chr(49), 8111), 1)\\\" 2>/dev/null && break; sleep 1; done; \
         python scripts/ci/ui_sweep.py --out /out' > \$out 2>&1; echo EXIT \\\$? >> \$out\" >/dev/null 2>&1 &
      echo запущен ci-ui-$sha, скриншоты: $ROOT/ui-$sha/shots"
    ;;
  status)
    ssh -o BatchMode=yes "$HOST" "docker ps -a --filter name=-$sha --format '{{.Names}}  {{.Status}}'
      for m in full pg ui; do f=$dir/.ci-\$m.txt; [ -f \$f ] || continue
        echo \"--- \$m\"; grep -E '^(FAILED|ERROR) |passed|failed|^EXIT' \$f | tail -25; done"
    ;;
  clean)
    ssh -o BatchMode=yes "$HOST" "for m in full pg ui; do [ -f $dir/.ci-\$m.txt ] && cp $dir/.ci-\$m.txt $ROOT/out/\$m-$sha.txt; done
      docker rm -f ci-full-$sha ci-pg-$sha ci-pgdb-$sha ci-ui-$sha >/dev/null 2>&1 || true
      docker network rm ci-pg-$sha >/dev/null 2>&1 || true
      rm -rf $dir; echo убрано, итоги в $ROOT/out/*-$sha.txt"
    ;;
  *) sed -n 2,15p "$0"; exit 2 ;;
esac
