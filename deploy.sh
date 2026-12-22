#!/usr/bin/env bash
# Install app.py and index.html from this checkout and restart the service.
# If the new version does not work, the previous files are put back.
#
#   sudo ./deploy.sh             test, back up, install, restart, check
#   sudo ./deploy.sh --rollback  put back the files from the latest backup
set -euo pipefail

SRC=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
DIR=${AWG_DASH_DIR:-/opt/awg-dash}
SERVICE=${AWG_DASH_SERVICE:-awg-dash}
URL=${AWG_DASH_URL:-http://127.0.0.1:8099}
WAIT=${AWG_DASH_WAIT:-20}      # seconds to wait for a healthy answer
KEEP=5                         # backups to keep
FILES=(app.py index.html)
BACKUPS=$DIR/backups

die(){ echo "Ошибка: $*" >&2; exit 1; }
list_backups(){
  [ -d "$BACKUPS" ] || return 0
  find "$BACKUPS" -mindepth 1 -maxdepth 1 -type d -name '20[0-9]*-[0-9]*' | sort
}

# Healthy: serves the installed page, collects VPN data, reads the database.
healthy(){
  curl -sf -m 3 "$URL/" | cmp -s - "$DIR/index.html" &&
  curl -sf -m 3 "$URL/api/state" | grep -q '"ok": true' &&
  curl -sf -m 5 -o /dev/null "$URL/api/history/combined?hours=1"
}

restart_and_check(){
  systemctl restart "$SERVICE" || return 1
  local end=$((SECONDS + WAIT))
  until healthy; do
    [ $SECONDS -lt $end ] || return 1
    sleep 1
  done
}

copy(){  # from-dir to-dir; rename makes each replacement atomic
  local f
  for f in "${FILES[@]}"; do
    install -m 644 "$1/$f" "$2/.$f.new" && mv -f "$2/.$f.new" "$2/$f" || return 1
  done
}

# From here on a dropped SSH session or Ctrl+C must not leave a half-done update.
finish_whatever_happens(){ trap '' HUP INT TERM PIPE; }

restore(){
  copy "$1" "$DIR" || die "не удалось вернуть файлы из $1"
  restart_and_check || die "файлы возвращены из $1, но сервис не отвечает: journalctl -u $SERVICE"
}

[ -f "$DIR/app.py" ] || die "$DIR/app.py не найден, сначала выполните установку из README"
[ "$SRC" != "$(cd "$DIR" && pwd -P)" ] || die "запускайте из отдельного клона, а не из $DIR"

case "${1:-}" in
  --rollback)
    last=$(list_backups | tail -1)
    [ -n "$last" ] || die "в $BACKUPS нет копий"
    finish_whatever_happens
    restore "$last"
    echo "Возвращена версия из $last"
    exit ;;
  "") ;;
  *) die "неизвестный параметр: $1" ;;
esac

echo "Тесты..."
(cd "$SRC" && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests) || die "тесты не прошли, ничего не изменено"

if cmp -s "$SRC/app.py" "$DIR/app.py" && cmp -s "$SRC/index.html" "$DIR/index.html"; then
  echo "Уже установлена эта версия, перезапуск не нужен"
  exit
fi

backup=$BACKUPS/$(date +%Y%m%d-%H%M%S)
mkdir -p "$backup"
copy "$DIR" "$backup"
echo "Копия: $backup"

finish_whatever_happens
if copy "$SRC" "$DIR" && restart_and_check; then
  list_backups | head -n -"$KEEP" | while read -r old; do rm -rf -- "$old"; done
  echo "Готово: новая версия работает"
else
  echo "Новая версия не заработала, возвращаю прежнюю" >&2 || true
  restore "$backup"
  die "выкладка отменена, работает прежняя версия"
fi
