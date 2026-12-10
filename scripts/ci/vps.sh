#!/usr/bin/env bash
# Тяжёлые прогоны — на VPS, не на ноутбуке (распоряжение Алана 30.11 и 11.12.2026).
#
#   scripts/ci/vps.sh full   [ref]   полный pytest (SQLite), ~80 мин
#   scripts/ci/vps.sh pg     [ref]   тесты с TEST_POSTGRES_DSN на чистом postgres:16
#   scripts/ci/vps.sh ui     [ref]   стенд + обход всех экранов браузером (ui_sweep.py)
#   scripts/ci/vps.sh all    [ref]   full + pg + ui (в очередь, по одному)
#   scripts/ci/vps.sh status [ref]   итоги; код 0 ok, 1 fail, 2 идёт, 3 нет прогонов
#   scripts/ci/vps.sh clean  [ref]   убрать распакованный код коммита на сервере
#
# Код коммита уходит `git archive` (рабочее дерево не уезжает). Серверная половина —
# scripts/ci/runner.sh, кладётся в /root/frunze-ci/bin/ из ЭТОГО дерева при каждом
# вызове; аргументы ей — только режим и проверенный hex. Итоги: /root/frunze-ci/runs/<run>/
# (state, rc, log.txt; ui — ещё ui/report.md и ui/shots/).
set -euo pipefail

HOST=frunze
ROOT=/root/frunze-ci
here="$(cd "$(dirname "$0")" && pwd)"

mode="${1:-status}"
ref="${2:-HEAD}"
sha="$(git rev-parse --verify --end-of-options "${ref}^{commit}")"
sha="${sha:0:12}"
[[ "$sha" =~ ^[0-9a-f]{12}$ ]] || { echo "плохой ref" >&2; exit 64; }

remote() { ssh -o BatchMode=yes "$HOST" "$ROOT/bin/runner.sh" "$@"; }

install_runner() {
  ssh -o BatchMode=yes "$HOST" "mkdir -p $ROOT/bin $ROOT/runs"
  scp -q "$here/runner.sh" "$HOST:$ROOT/bin/runner.sh.new"
  ssh -o BatchMode=yes "$HOST" "sed -i 's/\r\$//' $ROOT/bin/runner.sh.new && chmod 755 $ROOT/bin/runner.sh.new && mv $ROOT/bin/runner.sh.new $ROOT/bin/runner.sh"
}

ship() {
  # Распаковка во временный каталог и атомарный mv; тот же коммит повторно не шлём.
  if ssh -o BatchMode=yes "$HOST" "test -d $ROOT/t-$sha"; then return; fi
  local tmp="$ROOT/t-$sha.tmp.$$"
  git archive --format=tar "$sha" | ssh -o BatchMode=yes "$HOST" \
    "mkdir -p $tmp && tar -x -C $tmp && { mv -T $tmp $ROOT/t-$sha 2>/dev/null || rm -rf $tmp; }"
}

install_runner
case "$mode" in
  full|pg|ui) ship; remote start "$mode" "$sha" ;;
  all) ship; for m in full pg ui; do remote start "$m" "$sha"; done ;;
  status) remote status "$sha" ;;
  clean) remote clean "$sha" ;;
  *) sed -n 2,16p "$0"; exit 64 ;;
esac
