#!/usr/bin/env bash
# Deploy the latest origin/main. GitHub Actions runs this over SSH after every
# merge; its key is limited to this command in /root/.ssh/authorized_keys.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
export GIT_TERMINAL_PROMPT=0

main(){
  if [ "$(git rev-parse --abbrev-ref HEAD)" != main ]; then
    echo "Ошибка: в $PWD должна быть открыта ветка main" >&2
    return 1
  fi
  git fetch -q origin main
  git merge -q --ff-only FETCH_HEAD
  echo "Выкладываю $(git log -1 --format='%h %s')"
  ./deploy.sh
}

# The merge may replace this file, so nothing is read from it after main.
main; exit
