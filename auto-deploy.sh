#!/usr/bin/env bash
# Deploy new commits of origin/main. awg-dash-deploy.timer runs this on the
# server from a clone that has main checked out.
#
# Every commit is tried once: if deploy.sh rejects it, the previous version
# keeps working until the next commit. To try again: sudo ./deploy.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

main(){
  local tried=.git/awg-dash-last-deploy new
  git fetch -q origin main
  new=$(git rev-parse FETCH_HEAD)
  [ "$new" != "$(cat "$tried" 2>/dev/null)" ] || return 0

  if [ "$(git rev-parse --abbrev-ref HEAD)" != main ]; then
    echo "Ошибка: в $PWD должна быть открыта ветка main" >&2
    return 1
  fi
  git merge -q --ff-only "$new"
  echo "$new" > "$tried"
  echo "Выкладываю $(git log -1 --format='%h %s')"
  ./deploy.sh
}

# The merge may replace this file, so nothing is read from it after main.
main; exit
