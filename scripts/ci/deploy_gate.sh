#!/usr/bin/env bash
# Локальные итоги серверного CI: разрешение проверяется ДО смены кода и контейнеров.
set -euo pipefail

RUNS=${CI_RUNS_DIR:-/root/frunze-ci/runs}
LOG=${DEPLOY_GATE_LOG:-/root/backups/deploy-gate.log}
TARGET='<ref>'

refuse() {
  echo "!! Деплой запрещён: $*" >&2
  echo "С ноутбука запустите CI и дождитесь успеха обоих прогонов:" >&2
  echo "  scripts/ci/vps.sh full $TARGET" >&2
  echo "  scripts/ci/vps.sh pg $TARGET" >&2
  exit 1
}

[[ $# = 1 && ${1:-} =~ ^[0-9a-fA-F]{7,40}$ ]] || refuse "нужен SHA коммита (7–40 hex)."
resolved=$(git rev-parse --verify "$1^{commit}" 2>/dev/null) || refuse "коммит не найден в git."
TARGET=$resolved
[[ $TARGET =~ ^[0-9a-f]{40}$ ]] || refuse "git не вернул полный SHA коммита."

if [[ ${DEPLOY_SKIP_CI_GATE:-} = 1 ]]; then
  reason=${DEPLOY_SKIP_REASON:-}
  [[ -n $reason ]] || refuse "для обхода CI нужна непустая DEPLOY_SKIP_REASON."
  # Одна запись на обход, даже если причина содержит переносы строк.
  reason=${reason//$'\n'/ }; reason=${reason//$'\r'/ }; reason=${reason//$'\t'/ }
  stamp=$(date -u +%FT%TZ) || refuse "не удалось получить UTC для журнала обхода."
  printf '%s\t%s\t%s\n' "$stamp" "$TARGET" "$reason" >> "$LOG" \
    || refuse "не удалось записать обход CI в $LOG."
  echo "!!! ВНИМАНИЕ: CI-ГЕЙТ ОБОЙДЁН для $TARGET. Причина: $reason" >&2
  exit 0
fi

passed() {
  local mode=$1 sha=$2 run state rc
  for run in "$RUNS/$mode-${sha:0:12}-"*; do
    [[ -f $run/state && -r $run/state && -f $run/rc && -r $run/rc ]] || continue
    state=$(cat "$run/state" 2>/dev/null) || continue
    rc=$(cat "$run/rc" 2>/dev/null) || continue
    [[ $state = DONE && $rc = 0 ]] && return 0
  done
  return 1
}

missing=()
for mode in full pg; do
  passed "$mode" "$TARGET" || missing+=("$mode")
done
if [[ ${#missing[@]} = 0 ]]; then
  echo "== CI-гейт пройден: проверенный коммит $TARGET (full + pg)."
  exit 0
fi

# Проверка встроена сюда: bootstrap запускает этот файл через git show | bash.
# Не исполняем Dockerfile; неподдерживаемые конструкции закрывают shortcut.
docs_not_shipped() {
  local python
  python=$(command -v python3 || command -v python) || {
    echo '!! docs-only: Python недоступен для проверки Dockerfile.' >&2
    return 1
  }
  "$python" - "$1" "$TARGET" <<'PY'
import json
import posixpath
import re
import shlex
import subprocess
import sys


def git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL)


try:
    dockerfile = git("show", sys.argv[2] + ":Dockerfile").decode("utf-8")
    changed = git("diff", "--name-only", "--no-renames", "-z",
                  sys.argv[1], sys.argv[2], "--").decode("utf-8").split("\0")[:-1]
    instructions = []
    pending = ""
    for line in dockerfile.splitlines():
        line = line.strip()
        if line.startswith("#"):
            if re.match(r"#\s*escape\s*=", line, re.I):
                raise ValueError("escape directive is unsupported")
            continue
        if not line:
            continue
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        instructions.append(pending + line)
        pending = ""
    if pending:
        raise ValueError("unfinished continuation")
    sources = []
    has_from = False
    known = set("ADD ARG CMD COPY ENTRYPOINT ENV EXPOSE FROM HEALTHCHECK LABEL "
                "MAINTAINER ONBUILD RUN SHELL STOPSIGNAL USER VOLUME WORKDIR".split())
    for line in instructions:
        parts = line.split(None, 1)
        if len(parts) != 2 or parts[0].upper() not in known:
            raise ValueError("invalid instruction")
        instruction, args = parts[0].upper(), parts[1]
        if "<<" in args or instruction == "ONBUILD":
            raise ValueError("heredoc/ONBUILD is unsupported")
        has_from |= instruction == "FROM"
        if instruction not in ("COPY", "ADD"):
            continue
        from_stage = False
        while args.startswith("--"):
            flag_parts = args.split(None, 1)
            if len(flag_parts) != 2:
                raise ValueError("missing COPY/ADD arguments")
            flag, args = flag_parts
            # Docker flags use --name=value; boolean flags need no value.
            args = args.lstrip()
            name, equals, value = flag.partition("=")
            if name == "--from":
                if not equals or not value:
                    raise ValueError("invalid --from")
                from_stage = True
            elif name in ("--chown", "--chmod", "--checksum", "--exclude"):
                if not equals or not value:
                    raise ValueError("missing flag value")
            elif name not in ("--link", "--parents", "--keep-git-dir"):
                raise ValueError("unsupported COPY/ADD flag")
        operands = json.loads(args) if args.startswith("[") else shlex.split(args)
        if (not isinstance(operands, list) or len(operands) < 2
                or any(not isinstance(x, str) or not x for x in operands)):
            raise ValueError("invalid COPY/ADD operands")
        if from_stage:
            continue
        for source in operands[:-1]:
            # Dynamic paths/globs require Docker expansion; never guess them.
            if any(c in source for c in "$*?[]\\\n\r") or ":" in source:
                raise ValueError("unsupported COPY/ADD source")
            source = posixpath.normpath(source.lstrip("/"))
            if source == ".." or source.startswith("../"):
                raise ValueError("COPY/ADD source outside context")
            sources.append(source)
    if not has_from:
        raise ValueError("missing FROM")
    for path in changed:
        for source in sources:
            if source == "." or path == source or path.startswith(source + "/"):
                print(f"!! docs-only: shipped path {path!r} (COPY/ADD {source!r}) blocks shortcut.",
                      file=sys.stderr)
                sys.exit(1)
except (OSError, subprocess.CalledProcessError, UnicodeError, ValueError) as error:
    print(f"!! docs-only: cannot read/parse target Dockerfile or diff ({error}); shortcut refused.",
          file=sys.stderr)
    sys.exit(1)
PY
}

# Не более 30 предков по первой родительской цепочке, без боковых веток merge.
ancestors=$(git rev-list --first-parent --max-count=30 --skip=1 "$TARGET") \
  || refuse "не удалось прочитать историю git."
for ancestor in $ancestors; do
  passed full "$ancestor" && passed pg "$ancestor" || continue
  # Исключаем документацию; --no-renames сохраняет исходный путь удалённого кода.
  changes=$(git diff --name-only --no-renames "$ancestor" "$TARGET" -- \
    ':(top,glob,exclude)ai/**' ':(top,glob,exclude)docs/**' ':(top,glob,exclude)*.md') \
    || refuse "не удалось сравнить $ancestor с $TARGET."
  if [[ -z $changes ]] && docs_not_shipped "$ancestor"; then
    echo "== CI-гейт пройден: проверенный коммит $ancestor (full + pg); до $TARGET изменена только документация."
    exit 0
  fi
done

refuse "для $TARGET нет успешных DONE/rc=0: ${missing[*]}; подходящего предка с изменениями только документации среди 30 first-parent предков нет."
