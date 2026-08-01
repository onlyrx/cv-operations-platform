#!/usr/bin/env sh
set -eu

cd "$(dirname "$0")/.."
remote_url="${1:-}"
if [ ! -d .git ]; then
  git init -b main
fi
if [ -z "$remote_url" ]; then
  printf 'GitHub or Gitee repository URL: '
  read -r remote_url
fi
case "$remote_url" in
  https://*|ssh://*|git@*) ;;
  *) printf '%s\n' 'Remote URL must use HTTPS or SSH.' >&2; exit 1 ;;
esac

npm run check:release
if git remote get-url origin >/dev/null 2>&1; then
  current="$(git remote get-url origin)"
  [ "$current" = "$remote_url" ] || {
    printf 'The existing origin is %s. Update it explicitly before publishing elsewhere.\n' "$current" >&2
    exit 1
  }
else
  git remote add origin "$remote_url"
fi

if [ -n "$(git status --porcelain)" ]; then
  git add --all
  git config user.name >/dev/null 2>&1 || git config user.name 'CV Operations Platform'
  git config user.email >/dev/null 2>&1 || git config user.email 'opensource@cvops.local'
  git commit -m "Publish CV Operations Platform"
fi
git push --set-upstream origin main
